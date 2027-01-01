"""Stage 4.2: Live API Runtime Verification regression test suite.

Covers all 21 required scenarios using isolated mocks and fixtures (zero host execution,
zero live database access, zero Docker daemon changes):
 1. FastAPI endpoint verification.
 2. Flask endpoint verification.
 3. Express endpoint verification.
 4. Spring Boot endpoint verification.
 5. CRUD success scenarios (POST -> GET -> PUT/PATCH -> DELETE -> verify 404).
 6. CRUD failure scenarios.
 7. Invalid payload handling (400/422).
 8. Missing-resource handling (404).
 9. Incorrect HTTP methods (405).
10. JSON response structure / expected field validation.
11. Authentication detection (401/403 on protected route).
12. CORS verification when frontend origin is known.
13. Unsupported endpoint behavior (no invented endpoints).
14. Unsafe destructive-operation prevention (external DB & ascen_engine.db).
15. Missing offline dependencies.
16. Docker unavailable.
17. No host execution fallback.
18. Completion gate requiring api_runtime for FULLY_VERIFIED.
19. CLI/library projects not requiring HTTP API verification.
20. Stage 4.1 runtime_required / BUILD_VERIFIED distinction preserved.
21. Docker security invariant preservation on every api_runtime SandboxConfig.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import pytest

from app.agent.autonomous import evaluate_completion_gate
from app.agent.project_builder import resolve_honest_completion_status
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig
from app.sandbox.runtime_registry import ALLOWED_CONTAINER_IMAGES
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_NOT_VERIFIABLE,
    STATUS_PASSED,
    VERIFICATION_BUILD_VERIFIED,
    VERIFICATION_FAILED,
    VERIFICATION_FULLY_VERIFIED,
    VERIFICATION_PARTIALLY_VERIFIED,
    UniversalVerificationEngine,
    _API_RUNTIME_RESULT_MARKER,
    _RUNTIME_RESULT_MARKER,
    _discover_api_endpoints,
    _discover_api_verification_plan,
    _is_safe_isolated_test_db,
    detect_project_profile,
    render_verification_report_markdown,
)


def _rt_marker(stack: str = "fastapi", cat: str = "asgi_uvicorn") -> str:
    return f"{_RUNTIME_RESULT_MARKER}{json.dumps({'stack': stack, 'startup_category': cat, 'ready': True, 'http_status': 200, 'probe_path': '/health', 'timed_out': False, 'duration_ms': 120, 'error': None})}\n"


def _api_marker(payload: dict[str, Any]) -> str:
    return f"{_API_RUNTIME_RESULT_MARKER}{json.dumps(payload)}\n"


class _FakeApiRunner:
    def __init__(
        self,
        *,
        available: bool = True,
        api_result: Optional[ExecutionResult] = None,
        runtime_result: Optional[ExecutionResult] = None,
    ) -> None:
        self.available = available
        self.api_result = api_result
        self.runtime_result = runtime_result
        self.seen_configs: list[SandboxConfig] = []

    def detect_availability(self) -> dict[str, Any]:
        return (
            {"available": True, "mode": "docker_isolated"}
            if self.available
            else {"available": False, "mode": "static_only", "reason": "Docker unavailable."}
        )

    async def execute_in_sandbox(
        self,
        *,
        user_id: str,
        workspace_dir: Path,
        config: SandboxConfig,
        execution_id: Optional[str] = None,
    ) -> ExecutionResult:
        self.seen_configs.append(config)
        cmd = " ".join(config.command)
        is_dep_cmd = any(k in cmd for k in ("pip install", "npm install", "npm ci"))
        is_api = (
            not is_dep_cmd
            and (
                "__ASCEN_API_RUNTIME_RESULT__" in cmd
                or "ascen-spring-api.log" in cmd
                or (config.timeout_seconds == 60 and any(k in cmd for k in ("exec(base64", "eval(Buffer.from")))
            )
        )
        if is_api:
            if self.api_result is not None:
                return self.api_result
            return ExecutionResult(
                execution_id="api-ok",
                status="passed",
                isolated=True,
                exit_code=0,
                stdout=_api_marker({
                    "status": STATUS_PASSED,
                    "stack": "fastapi",
                    "duration_ms": 250,
                    "error_summary": None,
                    "checks": [{
                        "status": STATUS_PASSED,
                        "stack": "fastapi",
                        "path": "/api/tasks",
                        "method": "GET",
                        "category": "endpoint_get",
                        "expected_status": [200],
                        "actual_status": 200,
                        "content_type": "application/json",
                        "contract_valid": True,
                        "response_summary": "[]",
                        "duration_ms": 25,
                        "skip_reason": None,
                        "error_detail": None,
                    }],
                }),
                duration_ms=260,
                image=config.image,
            )
        if any(k in cmd for k in ("exec(base64", "eval(Buffer.from", "ascen-spring-runtime.log")):
            if self.runtime_result is not None:
                return self.runtime_result
            return ExecutionResult(
                execution_id="rt-ok",
                status="passed",
                isolated=True,
                exit_code=0,
                stdout=_rt_marker(),
                duration_ms=150,
                image=config.image,
            )
        return ExecutionResult(
            execution_id="stage-ok",
            status="passed",
            isolated=True,
            exit_code=0,
            stdout="ok",
            duration_ms=50,
            image=config.image,
        )


def _fastapi_crud_files(*, extra_db: str = "sqlite:///:memory:") -> dict[str, str]:
    return {
        "backend/requirements.txt": "fastapi\nuvicorn\npydantic\n",
        "backend/schemas.py": (
            "from pydantic import BaseModel\n"
            "class Task(BaseModel):\n"
            "    id: int = 1\n"
            "    title: str\n"
            "    done: bool = False\n"
        ),
        "backend/app/main.py": (
            f"DATABASE_URL = '{extra_db}'\n"
            "from fastapi import FastAPI, Depends\n"
            "from fastapi.middleware.cors import CORSMiddleware\n"
            "app = FastAPI()\n"
            "app.add_middleware(CORSMiddleware, allow_origins=['http://localhost:5173'])\n"
            "@app.get('/health')\n"
            "def health(): return {'ok': True}\n"
            "@app.get('/api/tasks')\n"
            "def list_tasks(): return []\n"
            "@app.post('/api/tasks', status_code=201)\n"
            "def create_task(item: dict): return item\n"
            "@app.get('/api/tasks/{task_id}')\n"
            "def get_task(task_id: int): return {'id': task_id}\n"
            "@app.put('/api/tasks/{task_id}')\n"
            "def update_task(task_id: int, item: dict): return item\n"
            "@app.delete('/api/tasks/{task_id}', status_code=204)\n"
            "def delete_task(task_id: int): return None\n"
            "@app.get('/api/me')\n"
            "def me(user=Depends(lambda: None)): return user\n"
        ),
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"}}',
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/index.css": "body { margin: 0; }\n",
        "frontend/src/App.jsx": "import React, { useEffect } from 'react'; import './index.css'; export default function App() { useEffect(() => { fetch('/api/tasks'); }, []); return <h1>Hi</h1>; }\n",
    }


def _flask_files() -> dict[str, str]:
    return {
        "requirements.txt": "flask\nflask-cors\n",
        "app.py": (
            "from flask import Flask, jsonify\n"
            "from flask_cors import CORS\n"
            "app = Flask(__name__)\n"
            "CORS(app)\n"
            "@app.route('/api/items', methods=['GET', 'POST'])\n"
            "def items(): return jsonify([])\n"
            "@app.route('/api/items/<int:item_id>', methods=['GET', 'DELETE'])\n"
            "def item_detail(item_id): return jsonify({'id': item_id})\n"
        ),
    }


def _express_files() -> dict[str, str]:
    return {
        "package.json": json.dumps({
            "name": "ex-api",
            "dependencies": {"express": "^4.18.0", "cors": "^2.8.5"},
            "scripts": {"start": "node server.js"},
        }),
        "models/Task.js": (
            "const tasks = [];\n"
            "module.exports = tasks;\n"
        ),
        "server.js": (
            "const express = require('express');\n"
            "const cors = require('cors');\n"
            "const app = express();\n"
            "app.use(cors({ origin: 'http://localhost:5173' }));\n"
            "app.use('/api/tasks', require('./routes/tasks'));\n"
            "app.listen(process.env.PORT || 3000);\n"
        ),
        "routes/tasks.js": (
            "const express = require('express');\n"
            "const router = express.Router();\n"
            "const items = [];\n"
            "router.get('/', (req, res) => res.json(items));\n"
            "router.post('/', (req, res) => res.status(201).json(req.body));\n"
            "router.get('/:id', (req, res) => res.json({}));\n"
            "router.delete('/:id', (req, res) => res.status(204).end());\n"
            "module.exports = router;\n"
        ),
    }


def _spring_files() -> dict[str, str]:
    return {
        "backend/pom.xml": (
            "<project><dependencies>"
            "<dependency><artifactId>spring-boot-starter-web</artifactId></dependency>"
            "</dependencies></project>"
        ),
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:h2:mem:testdb\n",
        "backend/src/main/java/com/acme/model/Task.java": (
            "package com.acme.model;\n"
            "import jakarta.persistence.Entity;\n"
            "import jakarta.persistence.Id;\n"
            "@Entity\n"
            "public class Task {\n"
            "  @Id private Long id;\n"
            "  private String title;\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/controller/TaskController.java": (
            "package com.acme.controller;\n"
            "import org.springframework.web.bind.annotation.*;\n"
            "@RestController\n"
            "@CrossOrigin\n"
            "@RequestMapping(\"/api/tasks\")\n"
            "public class TaskController {\n"
            "  @GetMapping public String list() { return \"[]\"; }\n"
            "  @PostMapping public String create() { return \"{}\"; }\n"
            "  @GetMapping(\"/{id}\") public String get() { return \"{}\"; }\n"
            "  @DeleteMapping(\"/{id}\") public void del() {}\n"
            "}\n"
        ),
    }


# ---------------------------------------------------------------------------
# Discovery & Safety Tests
# ---------------------------------------------------------------------------


def test_endpoint_discovery_across_all_four_stacks() -> None:
    fa_eps = _discover_api_endpoints(_fastapi_crud_files(), "fastapi")
    assert {("GET", "/health"), ("GET", "/api/tasks"), ("POST", "/api/tasks"), ("PUT", "/api/tasks/{task_id}"), ("DELETE", "/api/tasks/{task_id}")}.issubset(
        {(e["method"], e["path"]) for e in fa_eps}
    )
    post_fa = next(e for e in fa_eps if e["method"] == "POST" and e["path"] == "/api/tasks")
    assert post_fa["expected_statuses"] == [201]
    del_fa = next(e for e in fa_eps if e["method"] == "DELETE")
    assert del_fa["expected_statuses"] == [204]

    fl_eps = _discover_api_endpoints(_flask_files(), "flask")
    assert {("GET", "/api/items"), ("POST", "/api/items"), ("GET", "/api/items/<int:item_id>"), ("DELETE", "/api/items/<int:item_id>")}.issubset(
        {(e["method"], e["path"]) for e in fl_eps}
    )

    ex_eps = _discover_api_endpoints(_express_files(), "express")
    assert {("GET", "/api/tasks"), ("POST", "/api/tasks"), ("GET", "/api/tasks/:id"), ("DELETE", "/api/tasks/:id")}.issubset(
        {(e["method"], e["path"]) for e in ex_eps}
    )

    sb_eps = _discover_api_endpoints(_spring_files(), "spring-boot")
    assert {("GET", "/api/tasks"), ("POST", "/api/tasks"), ("GET", "/api/tasks/{id}"), ("DELETE", "/api/tasks/{id}")}.issubset(
        {(e["method"], e["path"]) for e in sb_eps}
    )


def test_plan_generates_crud_invalid_payload_missing_resource_wrong_method_cors_and_no_invented_routes() -> None:
    files = _fastapi_crud_files()
    profile = detect_project_profile(files)
    plan = _discover_api_verification_plan(files, "fastapi", profile)
    kinds = {c["kind"] for c in plan["checks"]}
    assert {
        "endpoint_get",
        "invalid_payload",
        "crud_create",
        "crud_read",
        "crud_update",
        "crud_delete",
        "crud_verify_deleted",
        "missing_resource",
        "wrong_method",
        "cors_preflight",
    }.issubset(kinds)
    # Never invent nonexistent routes
    assert all(c["path"] != "/api/invented" for c in plan["checks"])


def test_unsafe_database_skips_destructive_crud_operations() -> None:
    # 1. External PostgreSQL without in-memory fallback
    pg_files = _fastapi_crud_files(extra_db="postgresql://prod-db.internal/app")
    pg_prof = detect_project_profile(pg_files)
    safe, reason = _is_safe_isolated_test_db(pg_files, pg_prof)
    assert safe is False
    assert reason
    plan = _discover_api_verification_plan(pg_files, "fastapi", pg_prof)
    assert plan["safe_for_crud"] is False
    assert all(c["kind"] not in ("crud_create", "crud_update", "crud_delete") for c in plan["checks"])
    assert any(s["status"] == STATUS_NOT_EXECUTED and s["skip_reason"] for s in plan["skipped_checks"])

    # 2. References ASCEN internal DB path backend/data/ascen_engine.db
    ascen_db_files = _fastapi_crud_files(extra_db="sqlite:///backend/data/ascen_engine.db")
    safe2, reason2 = _is_safe_isolated_test_db(ascen_db_files, detect_project_profile(ascen_db_files))
    assert safe2 is False
    assert "internal" in (reason2 or "").lower()


def test_auth_detection_creates_unauthenticated_check() -> None:
    files = {
        "requirements.txt": "fastapi\nuvicorn\n",
        "app/main.py": (
            "from fastapi import FastAPI, Depends\n"
            "from fastapi.security import OAuth2PasswordBearer\n"
            "oauth2 = OAuth2PasswordBearer(tokenUrl='login')\n"
            "app = FastAPI()\n"
            "@app.get('/api/profile')\n"
            "def profile(token: str = Depends(oauth2)):\n"
            "    return {'ok': True}\n"
        ),
    }
    plan = _discover_api_verification_plan(files, "fastapi", detect_project_profile(files))
    assert any(c["kind"] == "auth_unauthenticated" and c["expected_statuses"] == [401, 403] for c in plan["checks"])


# ---------------------------------------------------------------------------
# End-to-End Stage Execution & Completion Gate Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_runtime_crud_success_and_full_verification(tmp_path: Path) -> None:
    crud_ok = ExecutionResult(
        execution_id="api-crud-ok",
        status="passed",
        isolated=True,
        exit_code=0,
        stdout=_api_marker({
            "status": STATUS_PASSED,
            "stack": "fastapi",
            "duration_ms": 420,
            "error_summary": None,
            "checks": [
                {"status": STATUS_PASSED, "stack": "fastapi", "path": "/api/tasks", "method": "POST", "category": "crud_create", "expected_status": [201], "actual_status": 201, "content_type": "application/json", "contract_valid": True, "response_summary": '{"id": 1, "title": "ascen-t1"}', "duration_ms": 30},
                {"status": STATUS_PASSED, "stack": "fastapi", "path": "/api/tasks/1", "method": "GET", "category": "crud_read", "expected_status": [200], "actual_status": 200, "content_type": "application/json", "contract_valid": True, "response_summary": '{"id": 1, "token": "[REDACTED]"}', "duration_ms": 15},
                {"status": STATUS_PASSED, "stack": "fastapi", "path": "/api/tasks/1", "method": "PUT", "category": "crud_update", "expected_status": [200], "actual_status": 200, "content_type": "application/json", "contract_valid": True, "response_summary": '{"id": 1, "title": "upd"}', "duration_ms": 20},
                {"status": STATUS_PASSED, "stack": "fastapi", "path": "/api/tasks/1", "method": "DELETE", "category": "crud_delete", "expected_status": [204], "actual_status": 204, "content_type": None, "contract_valid": True, "response_summary": None, "duration_ms": 10},
                {"status": STATUS_PASSED, "stack": "fastapi", "path": "/api/tasks/1", "method": "GET", "category": "crud_verify_deleted", "expected_status": [404, 410], "actual_status": 404, "content_type": "application/json", "contract_valid": True, "response_summary": '{"detail": "not found"}', "duration_ms": 8},
            ],
        }),
    )
    rep = await UniversalVerificationEngine(runner=_FakeApiRunner(api_result=crud_ok)).verify(
        user_id="u1", files=_fastapi_crud_files(), project_name="fa-crud", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["stages"]["api_runtime"] == STATUS_PASSED
    assert rep["api_runtime_verified"] is True
    assert rep["api_runtime_required"] is True
    assert rep["overall_status"] == "FULLY VERIFIED"
    assert rep["verification_status"] == VERIFICATION_FULLY_VERIFIED
    assert rep["fully_verified"] is True
    assert rep["api_runtime_verification"]["passed_count"] == 5
    assert "## API Runtime Verification" in render_verification_report_markdown(rep)


@pytest.mark.asyncio
async def test_api_runtime_crud_failure_and_secret_redaction(tmp_path: Path) -> None:
    crud_fail = ExecutionResult(
        execution_id="api-crud-fail",
        status="failed",
        isolated=True,
        exit_code=1,
        stdout=_api_marker({
            "status": STATUS_FAILED,
            "stack": "express",
            "duration_ms": 300,
            "error_summary": "CRUD failed with bearer sk-or-v1-secretkey987654321",
            "checks": [
                {"status": STATUS_FAILED, "stack": "express", "path": "/api/tasks", "method": "POST", "category": "crud_create", "expected_status": [200, 201], "actual_status": 500, "content_type": "application/json", "contract_valid": False, "response_summary": '{"error": "sk-or-v1-secretkey987654321"}', "duration_ms": 40, "error_detail": "Expected HTTP [200,201], got 500"},
            ],
        }),
    )
    rep = await UniversalVerificationEngine(runner=_FakeApiRunner(api_result=crud_fail)).verify(
        user_id="u1", files=_express_files(), project_name="ex-fail", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["stages"]["api_runtime"] == STATUS_FAILED
    assert rep["api_runtime_verified"] is False
    assert rep["overall_status"] == "FAILED"
    assert rep["verification_status"] == VERIFICATION_FAILED
    assert "sk-or-v1-secretkey987654321" not in json.dumps(rep["api_runtime_verification"])
    assert evaluate_completion_gate(rep)


@pytest.mark.asyncio
async def test_runtime_passed_without_api_runtime_never_claims_fully_verified(tmp_path: Path) -> None:
    # Missing API marker -> honestly NOT VERIFIABLE -> stage NOT EXECUTED -> PARTIALLY_VERIFIED
    no_marker = ExecutionResult(execution_id="no-m", status="passed", isolated=True, exit_code=0, stdout="ok")
    rep = await UniversalVerificationEngine(runner=_FakeApiRunner(api_result=no_marker)).verify(
        user_id="u1", files=_flask_files(), project_name="fl-nv", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["stages"]["runtime"] == STATUS_PASSED
    assert rep["runtime_verified"] is True
    assert rep["api_runtime_verification"]["status"] == STATUS_NOT_VERIFIABLE
    assert rep["api_runtime_verified"] is False
    assert rep["fully_verified"] is False
    assert rep["overall_status"] == "PARTIALLY VERIFIED"
    assert rep["verification_status"] == VERIFICATION_PARTIALLY_VERIFIED
    assert evaluate_completion_gate(rep, require_full_verification=True)
    assert resolve_honest_completion_status(rep, has_bundle=True)["status"] == "completed_unverified"


@pytest.mark.asyncio
async def test_docker_unavailable_and_offline_deps_skip_api_runtime_honestly(tmp_path: Path) -> None:
    nd_runner = _FakeApiRunner(available=False)
    rep_nd = await UniversalVerificationEngine(runner=nd_runner).verify(
        user_id="u1", files=_fastapi_crud_files(), project_name="fa-nd", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_nd["stages"]["api_runtime"] == STATUS_NOT_EXECUTED
    assert rep_nd["api_runtime_verified"] is False
    assert rep_nd["fully_verified"] is False
    assert nd_runner.seen_configs == []

    off_runner = _FakeApiRunner(available=True)
    rep_off = await UniversalVerificationEngine(runner=off_runner).verify(
        user_id="u1", files=_express_files(), project_name="ex-off", workspace_dir=tmp_path, allow_network=False
    )
    assert rep_off["stages"]["api_runtime"] == STATUS_NOT_EXECUTED
    assert rep_off["api_runtime_verified"] is False
    assert rep_off["fully_verified"] is False


@pytest.mark.asyncio
async def test_cli_project_does_not_require_api_runtime(tmp_path: Path) -> None:
    go_cli = {"go.mod": "module example.com/cli\n\ngo 1.22\n", "main.go": "package main\nfunc main() {}\n"}
    rep = await UniversalVerificationEngine(runner=_FakeApiRunner(available=True)).verify(
        user_id="u1", files=go_cli, project_name="gocli", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["api_runtime_required"] is False
    assert rep["stages"]["api_runtime"] == STATUS_NOT_APPLICABLE
    assert rep["runtime_required"] is False
    assert rep["overall_status"] == "BUILD VERIFIED"
    assert rep["verification_status"] == VERIFICATION_BUILD_VERIFIED


@pytest.mark.asyncio
async def test_security_invariants_preserved_on_all_api_runtime_configs(tmp_path: Path) -> None:
    real_runner = DockerSandboxRunner()
    for name, files in (
        ("fastapi", _fastapi_crud_files()),
        ("flask", _flask_files()),
        ("express", _express_files()),
        ("spring", _spring_files()),
    ):
        fake = _FakeApiRunner(available=True)
        await UniversalVerificationEngine(runner=fake).verify(
            user_id="u1", files=files, project_name=name, workspace_dir=tmp_path, allow_network=True
        )
        api_cfgs = [
            c for c in fake.seen_configs
            if (
                "ascen-spring-api.log" in " ".join(c.command)
                or (c.timeout_seconds == 60 and any(k in " ".join(c.command) for k in ("exec(base64", "eval(Buffer.from")))
            )
        ]
        assert api_cfgs, f"expected api_runtime config for {name}"
        for cfg in api_cfgs:
            assert cfg.image in ALLOWED_CONTAINER_IMAGES
            assert cfg.allow_network is False
            assert cfg.read_only_root is True
            args = real_runner.build_docker_args(container_name="ascen-api-test", workspace_dir=tmp_path, config=cfg)
            assert "--cap-drop" in args and "ALL" in args
            assert "--security-opt" in args and "no-new-privileges" in args
            assert "--user" in args and "65534:65534" in args
            assert "--network" in args and "none" in args
            assert "--read-only" in args
            assert all("docker.sock" not in a.lower() for a in args)
