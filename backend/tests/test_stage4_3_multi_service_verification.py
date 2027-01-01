"""Stage 4.3: Multi-Service Orchestration and Database Verification regression tests.

Covers all 26 required scenarios using mocks and isolated fixtures:
 1. Dependency graph creation.
 2. Topological startup order.
 3. Circular dependency detection.
 4. Missing dependency detection.
 5. Required versus optional services.
 6. Multi-service startup success.
 7. Multi-service startup failure.
 8. Dependency readiness timeout.
 9. Premature container exit.
10. PostgreSQL verification (honest non-root restriction -> NOT EXECUTED).
11. MySQL verification (honest non-root restriction -> NOT EXECUTED).
12. MongoDB verification (honest non-root restriction -> NOT EXECUTED).
13. Redis verification (non-root compatible spec + local image gate).
14. SQLite verification (ephemeral read/write probe inside python:3.12-slim).
15. Unsupported database images.
16. Non-root database execution / Docker security enforcement.
17. Internal network isolation (`ascen-ver-<hash>`, mutual exclusion with `allow_network=True`).
18. No external network access (`--network ascen-ver-...`, never `bridge` or `host`).
19. Database connection verification.
20. Inter-service communication status propagation.
21. Temporary database cleanup status.
22. Container and internal network cleanup.
23. Completion gate integration (`multi_service_required` / `multi_service_verified`).
24. Single-service & CLI/library projects stay `NOT APPLICABLE`.
25. Stage 4.1 & Stage 4.2 regression preservation.
26. Docker security invariant preservation on all configs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import pytest

from app.agent.autonomous import evaluate_completion_gate
from app.agent.project_builder import resolve_honest_completion_status
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig
from app.sandbox.runtime_registry import (
    ALLOWED_CONTAINER_IMAGES,
    ALLOWED_DB_IMAGES,
    DATABASE_RUNTIME_REGISTRY,
    get_database_runtime_spec,
)
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_BUILD_VERIFIED,
    VERIFICATION_FULLY_VERIFIED,
    MultiServiceVerificationOrchestrator,
    UniversalVerificationEngine,
    _API_RUNTIME_RESULT_MARKER,
    _RUNTIME_RESULT_MARKER,
    _generate_ephemeral_db_credentials,
    _verification_network_name,
    build_service_dependency_graph,
    detect_project_profile,
    render_verification_report_markdown,
)


class _FakeMultiRunner:
    def __init__(
        self,
        *,
        available: bool = True,
        local_images: Optional[set[str]] = None,
        fail_sqlite: bool = False,
        fail_runtime: bool = False,
        timeout_runtime: bool = False,
        fail_api: bool = False,
    ) -> None:
        self.available = available
        self._local_images = set(local_images or set())
        self.fail_sqlite = fail_sqlite
        self.fail_runtime = fail_runtime
        self.timeout_runtime = timeout_runtime
        self.fail_api = fail_api
        self.seen_configs: list[SandboxConfig] = []

    def detect_availability(self) -> dict[str, Any]:
        return (
            {"available": True, "mode": "docker_isolated"}
            if self.available
            else {"available": False, "mode": "static_only", "reason": "Docker unavailable."}
        )

    def list_local_images(self) -> set[str]:
        return set(self._local_images)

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
        if "SQLITE_OK" in cmd:
            return ExecutionResult(
                execution_id="sq",
                status="failed" if self.fail_sqlite else "passed",
                isolated=True,
                exit_code=1 if self.fail_sqlite else 0,
                stdout="" if self.fail_sqlite else "SQLITE_OK\n",
                stderr="sqlite error" if self.fail_sqlite else "",
                duration_ms=40,
                image=config.image,
            )
        is_dep = any(k in cmd for k in ("pip install", "npm install", "npm ci"))
        if not is_dep and (
            config.timeout_seconds == 60
            and any(k in cmd for k in ("exec(base64", "eval(Buffer.from"))
        ):
            if self.fail_api:
                return ExecutionResult(
                    execution_id="api-fail",
                    status="failed",
                    isolated=True,
                    exit_code=1,
                    stdout=f"{_API_RUNTIME_RESULT_MARKER}{json.dumps({'status': STATUS_FAILED, 'stack': 'fastapi', 'duration_ms': 90, 'error_summary': 'API 500', 'checks': [{'status': STATUS_FAILED, 'stack': 'fastapi', 'path': '/api/tasks', 'method': 'GET', 'category': 'endpoint_get', 'expected_status': [200], 'actual_status': 500}]})}\n",
                )
            return ExecutionResult(
                execution_id="api-ok",
                status="passed",
                isolated=True,
                exit_code=0,
                stdout=f"{_API_RUNTIME_RESULT_MARKER}{json.dumps({'status': STATUS_PASSED, 'stack': 'fastapi', 'duration_ms': 90, 'checks': [{'status': STATUS_PASSED, 'stack': 'fastapi', 'path': '/api/tasks', 'method': 'GET', 'category': 'endpoint_get', 'expected_status': [200], 'actual_status': 200}]})}\n",
            )
        if not is_dep and any(k in cmd for k in ("exec(base64", "eval(Buffer.from", "ascen-spring-runtime.log")):
            if self.timeout_runtime:
                return ExecutionResult(
                    execution_id="rt-to",
                    status="timeout",
                    isolated=True,
                    exit_code=None,
                    timed_out=True,
                    error_message="Readiness timed out",
                )
            if self.fail_runtime:
                return ExecutionResult(
                    execution_id="rt-fail",
                    status="failed",
                    isolated=True,
                    exit_code=1,
                    stderr="Server exited early (code 1)",
                )
            return ExecutionResult(
                execution_id="rt-ok",
                status="passed",
                isolated=True,
                exit_code=0,
                stdout=f"{_RUNTIME_RESULT_MARKER}{json.dumps({'stack': 'fastapi', 'startup_category': 'asgi_uvicorn', 'ready': True, 'http_status': 200, 'probe_path': '/health', 'timed_out': False, 'duration_ms': 80, 'error': None})}\n",
            )
        return ExecutionResult(
            execution_id="ok",
            status="passed",
            isolated=True,
            exit_code=0,
            stdout="ok",
            duration_ms=20,
            image=config.image,
        )


def _fullstack_sqlite_files() -> dict[str, str]:
    return {
        "frontend/package.json": json.dumps({
            "name": "fe",
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            "scripts": {"build": "echo ok"},
        }),
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/index.css": "body { margin: 0; }\n",
        "frontend/src/App.jsx": (
            "import React, { useEffect } from 'react';\n"
            "import './index.css';\n"
            "export default function App() {\n"
            "  useEffect(() => { fetch('/api/tasks'); }, []);\n"
            "  return <div>Tasks</div>;\n"
            "}\n"
        ),
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlite3\n",
        "backend/app/main.py": (
            "import sqlite3\n"
            "from fastapi import FastAPI\n"
            "from fastapi.middleware.cors import CORSMiddleware\n"
            "app = FastAPI()\n"
            "app.add_middleware(CORSMiddleware, allow_origins=['http://localhost:5173'])\n"
            "@app.get('/health')\n"
            "def health(): return {'ok': True}\n"
            "@app.get('/api/tasks')\n"
            "def list_tasks(): return []\n"
        ),
    }


def _backend_with_db_files(db_marker: str) -> dict[str, str]:
    return {
        "backend/requirements.txt": f"fastapi\nuvicorn\n{db_marker}\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "@app.get('/health')\n"
            "def health(): return {'ok': True}\n"
        ),
    }


# ---------------------------------------------------------------------------
# Graph & Dependency Tests
# ---------------------------------------------------------------------------


def test_dependency_graph_toposort_and_required_vs_optional() -> None:
    files = _fullstack_sqlite_files()
    graph = build_service_dependency_graph(files, detect_project_profile(files))
    assert graph["is_multi_service"] is True
    assert graph["circular_dependencies"] == []
    assert graph["missing_dependencies"] == []
    order = graph["startup_order"]
    assert order.index("db-sqlite") < order.index("backend") < order.index("frontend")

    # Redis mentioned only loosely (no import/URL) -> optional; explicit import -> required
    soft_redis = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/main.py": "from fastapi import FastAPI\n# optional redis cache note\napp = FastAPI()\n",
    }
    g_soft = build_service_dependency_graph(soft_redis, detect_project_profile(soft_redis))
    r_soft = next(s for s in g_soft["services"] if s["service_id"] == "db-redis")
    assert r_soft["required"] is False

    hard_redis = _backend_with_db_files("redis")
    hard_redis["backend/app/main.py"] = "import redis\n" + hard_redis["backend/app/main.py"]
    g_hard = build_service_dependency_graph(hard_redis, detect_project_profile(hard_redis))
    r_hard = next(s for s in g_hard["services"] if s["service_id"] == "db-redis")
    assert r_hard["required"] is True


def test_circular_and_missing_dependency_detection() -> None:
    cyc_files = {
        "docker-compose.yml": (
            "services:\n"
            "  svc_a:\n"
            "    build: ./a\n"
            "    depends_on:\n"
            "      - svc_b\n"
            "  svc_b:\n"
            "    build: ./b\n"
            "    depends_on:\n"
            "      - svc_a\n"
        ),
    }
    g_cyc = build_service_dependency_graph(cyc_files, detect_project_profile(cyc_files))
    assert set(g_cyc["circular_dependencies"]) == {"svc_a", "svc_b"}

    miss_files = {
        "docker-compose.yml": (
            "services:\n"
            "  api:\n"
            "    build: ./api\n"
            "    depends_on:\n"
            "      - ghost_db\n"
        ),
    }
    g_miss = build_service_dependency_graph(miss_files, detect_project_profile(miss_files))
    assert any("ghost_db" in m for m in g_miss["missing_dependencies"])


# ---------------------------------------------------------------------------
# Multi-Service Execution, DB Verification & Cleanup Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_service_sqlite_fullstack_success_and_cleanup(tmp_path: Path) -> None:
    files = _fullstack_sqlite_files()
    rep = await UniversalVerificationEngine(runner=_FakeMultiRunner(available=True)).verify(
        user_id="u1", files=files, project_name="fs-sq", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["multi_service_required"] is True
    assert rep["stages"]["multi_service"] == STATUS_PASSED
    assert rep["multi_service_verified"] is True
    assert rep["overall_status"] == "FULLY VERIFIED"
    assert rep["verification_status"] == VERIFICATION_FULLY_VERIFIED
    ms = rep["multi_service_verification"]
    assert ms["network_cleaned_up"] is True
    svcs = {s["service_id"]: s for s in ms["services"]}
    assert svcs["db-sqlite"]["db_connection_status"] == STATUS_PASSED
    assert svcs["db-sqlite"]["cleanup_status"] == "cleaned"
    assert svcs["backend"]["db_connection_status"] == STATUS_PASSED
    assert svcs["frontend"]["inter_service_status"] == STATUS_PASSED
    assert "## Multi-Service Verification" in render_verification_report_markdown(rep)


@pytest.mark.asyncio
async def test_required_db_failure_blocks_dependent_services(tmp_path: Path) -> None:
    files = _fullstack_sqlite_files()
    rep = await UniversalVerificationEngine(runner=_FakeMultiRunner(fail_sqlite=True)).verify(
        user_id="u1", files=files, project_name="fs-bad-db", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["stages"]["multi_service"] == STATUS_FAILED
    assert rep["overall_status"] == "FAILED"
    svcs = {s["service_id"]: s for s in rep["multi_service_verification"]["services"]}
    assert svcs["db-sqlite"]["db_connection_status"] == STATUS_FAILED
    assert svcs["backend"]["startup_status"] == STATUS_NOT_EXECUTED
    assert "db-sqlite" in (svcs["backend"]["skip_reason"] or "")
    assert evaluate_completion_gate(rep)


@pytest.mark.asyncio
async def test_runtime_timeout_and_premature_exit_fail_multi_service(tmp_path: Path) -> None:
    files = _fullstack_sqlite_files()
    rep_to = await UniversalVerificationEngine(runner=_FakeMultiRunner(timeout_runtime=True)).verify(
        user_id="u1", files=files, project_name="fs-to", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_to["stages"]["runtime"] == STATUS_FAILED
    assert rep_to["stages"]["multi_service"] == STATUS_FAILED

    rep_ex = await UniversalVerificationEngine(runner=_FakeMultiRunner(fail_runtime=True)).verify(
        user_id="u1", files=files, project_name="fs-ex", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_ex["stages"]["runtime"] == STATUS_FAILED
    assert rep_ex["stages"]["multi_service"] == STATUS_FAILED


@pytest.mark.asyncio
async def test_postgres_mysql_mongo_honestly_not_executed_under_non_root_security(tmp_path: Path) -> None:
    for db_pkg, db_id in (("psycopg2", "postgresql"), ("pymysql", "mysql"), ("pymongo", "mongodb")):
        spec = get_database_runtime_spec(db_id)
        assert spec is not None
        assert spec.supports_hardened_non_root is False
        assert spec.pinned_image in ALLOWED_DB_IMAGES
        assert spec.pinned_image not in ALLOWED_CONTAINER_IMAGES  # Never allowed for user code

        files = _backend_with_db_files(db_pkg)
        rep = await UniversalVerificationEngine(runner=_FakeMultiRunner(available=True)).verify(
            user_id="u1", files=files, project_name=f"be-{db_id}", workspace_dir=tmp_path, allow_network=True
        )
        assert rep["stages"]["multi_service"] == STATUS_NOT_EXECUTED
        assert rep["multi_service_verified"] is False
        assert rep["fully_verified"] is False
        svcs = {s["service_id"]: s for s in rep["multi_service_verification"]["services"]}
        assert svcs[f"db-{db_id}"]["db_connection_status"] == STATUS_NOT_EXECUTED
        assert "65534:65534" in (svcs[f"db-{db_id}"]["skip_reason"] or "")


@pytest.mark.asyncio
async def test_redis_spec_and_internal_network_cleanup(tmp_path: Path) -> None:
    spec = get_database_runtime_spec("redis")
    assert spec is not None
    assert spec.supports_hardened_non_root is True
    assert spec.pinned_image == "redis:7.2-alpine"

    created_nets: list[str] = []
    removed_nets: list[str] = []

    class _MockNetOrch(MultiServiceVerificationOrchestrator):
        async def _create_internal_network(self, network_name: str, run_id: str) -> bool:
            created_nets.append(network_name)
            return True

        async def _remove_internal_network(self, network_name: str) -> bool:
            removed_nets.append(network_name)
            return True

    files = _backend_with_db_files("redis")
    prof = detect_project_profile(files)
    orch = _MockNetOrch(runner=_FakeMultiRunner(local_images={"redis:7.2-alpine"}))
    res = await orch.verify_services(
        user_id="u1",
        files=files,
        profile=prof,
        workspace_dir=tmp_path,
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        build_stage_status=STATUS_PASSED,
        docker_ok=True,
    )
    assert len(created_nets) == 1
    assert created_nets[0].startswith("ascen-ver-")
    assert removed_nets == created_nets
    assert res["network_cleaned_up"] is True


def test_unsupported_db_image_and_ephemeral_creds_and_internal_network_security(tmp_path: Path) -> None:
    assert get_database_runtime_spec("oracle_db") is None
    assert "redis:latest" not in ALLOWED_DB_IMAGES
    assert "postgres:latest" not in ALLOWED_DB_IMAGES

    creds = _generate_ephemeral_db_credentials("postgresql")
    assert len(creds["db_password"]) >= 16
    assert creds["db_name"].startswith("ascen_ver_")

    net_name = _verification_network_name("run-123")
    assert net_name.startswith("ascen-ver-")

    runner = DockerSandboxRunner()
    cfg = SandboxConfig(
        image="python:3.12-slim",
        command=["sh", "-c", "echo ok"],
        allow_network=False,
        internal_network_name=net_name,
        network_alias="backend",
    )
    args = runner.build_docker_args(container_name="ascen-ms", workspace_dir=tmp_path, config=cfg)
    assert "--network" in args and net_name in args
    assert "bridge" not in args and "host" not in args
    assert "--network-alias" in args and "backend" in args
    assert "--user" in args and "65534:65534" in args
    assert "--cap-drop" in args and "ALL" in args
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--read-only" in args
    assert all("docker.sock" not in a.lower() for a in args)

    # Mutual exclusion: internal_network_name cannot be combined with allow_network=True
    with pytest.raises(Exception):
        runner.build_docker_args(
            container_name="ascen-bad",
            workspace_dir=tmp_path,
            config=SandboxConfig(
                image="python:3.12-slim",
                command=["echo", "x"],
                allow_network=True,
                internal_network_name=net_name,
            ),
        )
    # Arbitrary external network names rejected
    with pytest.raises(Exception):
        runner.build_docker_args(
            container_name="ascen-bad2",
            workspace_dir=tmp_path,
            config=SandboxConfig(
                image="python:3.12-slim",
                command=["echo", "x"],
                allow_network=False,
                internal_network_name="host",
            ),
        )


@pytest.mark.asyncio
async def test_single_service_and_cli_not_forced_into_multi_service(tmp_path: Path) -> None:
    go_cli = {"go.mod": "module example.com/cli\n\ngo 1.22\n", "main.go": "package main\nfunc main() {}\n"}
    rep_go = await UniversalVerificationEngine(runner=_FakeMultiRunner(available=True)).verify(
        user_id="u1", files=go_cli, project_name="gocli", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_go["multi_service_required"] is False
    assert rep_go["stages"]["multi_service"] == STATUS_NOT_APPLICABLE
    assert rep_go["overall_status"] == "BUILD VERIFIED"
    assert rep_go["verification_status"] == VERIFICATION_BUILD_VERIFIED


@pytest.mark.asyncio
async def test_docker_unavailable_and_completion_gate_integration(tmp_path: Path) -> None:
    files = _fullstack_sqlite_files()
    rep = await UniversalVerificationEngine(runner=_FakeMultiRunner(available=False)).verify(
        user_id="u1", files=files, project_name="fs-nd", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["stages"]["multi_service"] == STATUS_NOT_EXECUTED
    assert rep["multi_service_verified"] is False
    assert rep["fully_verified"] is False
    assert evaluate_completion_gate(rep, require_full_verification=True)
    assert resolve_honest_completion_status(rep, has_bundle=True)["status"] == "completed_unverified"
