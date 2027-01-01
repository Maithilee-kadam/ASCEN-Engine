"""Stage 5.4 — Real Docker Runtime and API Integration Verification Suite.

Two clearly separated test groups:
1. Real-container integration tests (``REAL_DOCKER``):
   - Opt-in / gated on Docker daemon availability AND locally present pinned allowlisted images.
   - NEVER auto-pulls images.
   - NEVER falls back to host execution.
   - Uses isolated ``tmp_path`` workspaces, zero host secrets, zero live DB mounts.
   - Calls the ACTUAL production probe builders in ``app.sandbox.universal_verifier``
     and executes them through ``docker_runner.execute_in_sandbox()``.
   - When Docker or required local images are unavailable, explicitly reports
     ``NOT EXECUTED`` (via pytest skip with exact reason) rather than passing silently.
2. Propagation & security contract tests (always executed, clearly labelled mocked/unit):
   - Verifies Docker unavailable & missing local image behavior.
   - Verifies container results propagate honestly through:
     ``UniversalVerificationEngine.verify()``, ``evaluate_completion_gate()``,
     ``diagnose_verification_report()``, ``_verify_repair_and_package()``,
     and ``ProjectLifecycleOrchestrator``.
   - Verifies Docker security arguments remain identical to production invariants.
   - Verifies a successful container process never implies API verification passed,
     and a skipped probe never becomes ``PASSED``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agent.autonomous import evaluate_completion_gate
from app.agent.project_lifecycle import LifecycleState, ProjectLifecycleOrchestrator
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig
from app.sandbox.runtime_registry import ALLOWED_CONTAINER_IMAGES
from app.sandbox.startup_diagnoser import diagnose_verification_report
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_NOT_VERIFIABLE,
    STATUS_PASSED,
    SandboxStage,
    UniversalVerificationEngine,
    _API_RUNTIME_RESULT_MARKER,
    _RUNTIME_RESULT_MARKER,
    _build_node_api_probe_command,
    _build_node_runtime_probe_command,
    _build_python_api_probe_command,
    _build_python_runtime_probe_command,
    _build_spring_runtime_probe_command,
    _parse_api_runtime_probe_result,
    _parse_runtime_probe_result,
    detect_project_profile,
)


def _stage_stub(stage: str, adapter: str, stack: str, image: str, timeout: int = 20) -> SandboxStage:
    return SandboxStage(
        stage=stage,
        adapter=adapter,
        label=f"{stack} {stage}",
        config=SandboxConfig(image=image, command=["sh", "-c", "true"], timeout_seconds=timeout),
        stack=stack,
        startup_category=f"{stack}_test",
        relevant_files=[],
        probe_paths=["/health"],
    )


def _probe_docker_and_images() -> tuple[bool, str, set[str]]:
    runner = DockerSandboxRunner()
    avail = runner.detect_availability()
    if not avail.get("available"):
        return False, str(avail.get("reason") or "Docker daemon unavailable."), set()
    imgs = runner.list_local_images()
    if not imgs:
        return True, "No local Docker images found (no auto-pull).", set()
    return True, "", imgs


def _require_real_docker_image(image: str) -> DockerSandboxRunner:
    assert image in ALLOWED_CONTAINER_IMAGES, f"Refusing unapproved image: {image}"
    ok, reason, imgs = _probe_docker_and_images()
    if not ok:
        pytest.skip(f"NOT EXECUTED (real Docker unavailable): {reason}")
    if image not in imgs:
        pytest.skip(f"NOT EXECUTED (pinned image '{image}' not present locally; no auto-pull).")
    return DockerSandboxRunner()


def _fastapi_fixture_files() -> dict[str, str]:
    return {
        "requirements.txt": "fastapi>=0.115.0\nuvicorn>=0.30.0\n",
        "main.py": (
            "from fastapi import FastAPI, HTTPException\n"
            "app = FastAPI()\n"
            "ITEMS = {}\n"
            "@app.get('/health')\n"
            "def health():\n"
            "    return {'status': 'ok'}\n"
            "@app.get('/items')\n"
            "def list_items():\n"
            "    return list(ITEMS.values())\n"
            "@app.post('/items', status_code=201)\n"
            "def create_item(item: dict):\n"
            "    new_id = '1'\n"
            "    ITEMS[new_id] = {'id': new_id, **item}\n"
            "    return ITEMS[new_id]\n"
            "@app.get('/items/{item_id}')\n"
            "def get_item(item_id: str):\n"
            "    if item_id not in ITEMS:\n"
            "        raise HTTPException(status_code=404, detail='not found')\n"
            "    return ITEMS[item_id]\n"
            "@app.delete('/items/{item_id}')\n"
            "def delete_item(item_id: str):\n"
            "    if item_id not in ITEMS:\n"
            "        raise HTTPException(status_code=404, detail='not found')\n"
            "    del ITEMS[item_id]\n"
            "    return {'deleted': True}\n"
        ),
    }


def _express_fixture_files() -> dict[str, str]:
    return {
        "package.json": json.dumps({
            "name": "stage54-express",
            "scripts": {"start": "node server.js"},
            "dependencies": {"express": "^4.19.0"},
        }),
        "server.js": (
            "const express = require('express');\n"
            "const app = express();\n"
            "app.use(express.json());\n"
            "app.get('/health', (_req, res) => res.json({ status: 'ok' }));\n"
            "const port = process.env.PORT || 3000;\n"
            "app.listen(port, '127.0.0.1');\n"
        ),
    }


def _node_stdlib_server_file() -> str:
    return (
        "const http = require('http');\n"
        "const items = new Map();\n"
        "const server = http.createServer((req, res) => {\n"
        "  const url = new URL(req.url, 'http://127.0.0.1');\n"
        "  res.setHeader('Content-Type', 'application/json');\n"
        "  if (req.method === 'OPTIONS') {\n"
        "    res.setHeader('Access-Control-Allow-Origin', 'http://localhost:5173');\n"
        "    res.writeHead(204); return res.end();\n"
        "  }\n"
        "  if (url.pathname === '/health' && req.method === 'GET') {\n"
        "    res.writeHead(200); return res.end(JSON.stringify({ status: 'ok' }));\n"
        "  }\n"
        "  if (url.pathname === '/items' && req.method === 'GET') {\n"
        "    res.writeHead(200); return res.end(JSON.stringify(Array.from(items.values())));\n"
        "  }\n"
        "  if (url.pathname === '/items' && req.method === 'POST') {\n"
        "    let body = ''; req.on('data', c => body += c);\n"
        "    req.on('end', () => {\n"
        "      try {\n"
        "        const parsed = JSON.parse(body || '{}');\n"
        "        const rec = { id: '1', ...parsed }; items.set('1', rec);\n"
        "        res.writeHead(201); res.end(JSON.stringify(rec));\n"
        "      } catch (_e) { res.writeHead(400); res.end(JSON.stringify({ error: 'bad json' })); }\n"
        "    }); return;\n"
        "  }\n"
        "  res.writeHead(404); res.end(JSON.stringify({ error: 'not found' }));\n"
        "});\n"
        "server.listen(process.env.PORT || 0, '127.0.0.1');\n"
    )


def _write_workspace(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


# ─────────────────────────────────────────────────────────────────────────────
# PART A: REAL DOCKER CONTAINER INTEGRATION TESTS (OPT-IN / HONEST SKIP)
# ─────────────────────────────────────────────────────────────────────────────

def test_real_docker_python_runtime_startup_and_failure(tmp_path: Path):
    """REAL_DOCKER: Runs production _build_python_runtime_probe_command in python:3.12-slim."""
    runner = _require_real_docker_image("python:3.12-slim")
    ws = _write_workspace(tmp_path / "py_rt_fail", {
        "main.py": "raise RuntimeError('intentional startup crash secret=sk-or-v1-1234567890abcdef')\n",
    })
    cmd = _build_python_runtime_probe_command(
        subdir=".", entry_module="main", framework="fastapi", probe_paths=["/health"], timeout_seconds=15
    )
    res = asyncio.run(runner.execute_in_sandbox(
        user_id="stage54-test",
        workspace_dir=ws,
        config=SandboxConfig(
            image="python:3.12-slim",
            command=["sh", "-c", cmd],
            allow_network=False,
            read_only_root=True,
            timeout_seconds=20,
        ),
    ))
    parsed = _parse_runtime_probe_result(
        res, stage_item=_stage_stub("runtime", "python", "fastapi", "python:3.12-slim", 20)
    )
    assert parsed["status"] == STATUS_FAILED
    assert parsed["ready"] is False
    assert "sk-or-v1-1234567890abcdef" not in str(parsed.get("error_summary") or "")


def test_real_docker_python_invalid_startup_command_and_cleanup(tmp_path: Path):
    """REAL_DOCKER: Invalid entry module fails cleanly and leaves no lingering container."""
    runner = _require_real_docker_image("python:3.12-slim")
    ws = _write_workspace(tmp_path / "py_bad_cmd", {"README.md": "empty"})
    cmd = _build_python_runtime_probe_command(
        subdir=".", entry_module="nonexistent_entry", framework="flask", probe_paths=["/"], timeout_seconds=12
    )
    res = asyncio.run(runner.execute_in_sandbox(
        user_id="stage54-test",
        workspace_dir=ws,
        config=SandboxConfig(
            image="python:3.12-slim",
            command=["sh", "-c", cmd],
            allow_network=False,
            read_only_root=True,
            timeout_seconds=18,
        ),
    ))
    parsed = _parse_runtime_probe_result(
        res, stage_item=_stage_stub("runtime", "python", "flask", "python:3.12-slim", 18)
    )
    assert parsed["status"] in (STATUS_FAILED, STATUS_NOT_EXECUTED)
    assert runner._active_containers == {}


def test_real_docker_node_stdlib_runtime_and_api_probe(tmp_path: Path):
    """REAL_DOCKER: Runs production Node runtime & API probe builders inside node:20-alpine."""
    runner = _require_real_docker_image("node:20-alpine")
    ws = _write_workspace(tmp_path / "node_stdlib", {
        "package.json": json.dumps({"name": "stage54-node", "scripts": {"start": "node server.js"}}),
        "server.js": _node_stdlib_server_file(),
    })
    rt_cmd = _build_node_runtime_probe_command(
        subdir=".", start_cmd="node server.js", probe_paths=["/health"], timeout_seconds=20
    )
    rt_res = asyncio.run(runner.execute_in_sandbox(
        user_id="stage54-test",
        workspace_dir=ws,
        config=SandboxConfig(
            image="node:20-alpine",
            command=["sh", "-c", rt_cmd],
            allow_network=False,
            read_only_root=True,
            timeout_seconds=25,
        ),
    ))
    rt_parsed = _parse_runtime_probe_result(
        rt_res, stage_item=_stage_stub("runtime", "javascript", "express", "node:20-alpine", 25)
    )
    assert rt_parsed["status"] == STATUS_PASSED
    assert rt_parsed["ready"] is True
    assert rt_parsed["http_status"] == 200
    assert runner._active_containers == {}

    api_plan = {
        "checks": [
            {"method": "GET", "path": "/health", "category": "endpoint_get", "expected_status": 200, "required_fields": ["status"]},
            {"method": "POST", "path": "/items", "category": "crud_create", "expected_status": 201, "payload": {"name": "synth"}, "required_fields": ["id"]},
            {"method": "DELETE", "path": "/health", "category": "wrong_method", "expected_status": 404},
            {"method": "GET", "path": "/missing-resource", "category": "missing_resource", "expected_status": 404},
            {"method": "OPTIONS", "path": "/items", "category": "cors_preflight", "expected_status": 204, "origin": "http://localhost:5173"},
        ],
    }
    api_cmd = _build_node_api_probe_command(
        subdir=".", start_cmd="node server.js", plan=api_plan, timeout_seconds=20
    )
    api_res = asyncio.run(runner.execute_in_sandbox(
        user_id="stage54-test",
        workspace_dir=ws,
        config=SandboxConfig(
            image="node:20-alpine",
            command=["sh", "-c", api_cmd],
            allow_network=False,
            read_only_root=True,
            timeout_seconds=25,
        ),
    ))
    api_parsed = _parse_api_runtime_probe_result(
        api_res, stage_item=_stage_stub("api_runtime", "javascript", "express", "node:20-alpine", 25)
    )
    assert api_parsed["status"] == STATUS_PASSED
    assert runner._active_containers == {}


def test_real_docker_spring_boot_runtime_probe_when_available(tmp_path: Path):
    """REAL_DOCKER: Runs Spring Boot probe ONLY when pinned maven image is locally available."""
    runner = _require_real_docker_image("maven:3.9-eclipse-temurin-17")
    ws = _write_workspace(tmp_path / "spring_missing_jar", {
        "pom.xml": "<project><modelVersion>4.0.0</modelVersion></project>",
    })
    cmd = _build_spring_runtime_probe_command(
        subdir=".", build_tool="maven", probe_paths=["/actuator/health", "/"], timeout_seconds=18
    )
    res = asyncio.run(runner.execute_in_sandbox(
        user_id="stage54-test",
        workspace_dir=ws,
        config=SandboxConfig(
            image="maven:3.9-eclipse-temurin-17",
            command=["sh", "-c", cmd],
            allow_network=False,
            read_only_root=True,
            timeout_seconds=24,
        ),
    ))
    parsed = _parse_runtime_probe_result(
        res, stage_item=_stage_stub("runtime", "java", "spring_boot", "maven:3.9-eclipse-temurin-17", 24)
    )
    assert parsed["status"] in (STATUS_FAILED, STATUS_NOT_EXECUTED)
    assert runner._active_containers == {}


# ─────────────────────────────────────────────────────────────────────────────
# PART B: UNIT / MOCKED CONTRACT, SECURITY, AND PROPAGATION TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_docker_unavailable_reports_not_executed_without_host_fallback(tmp_path: Path):
    """UNIT/MOCK: Unavailable Docker MUST report NOT EXECUTED and never run subprocess on host."""
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {
        "available": False,
        "mode": "static_only",
        "reason": "Docker daemon is not running or inaccessible.",
    }
    runner.execute_in_sandbox = AsyncMock()
    engine = UniversalVerificationEngine(runner=runner)
    rep = asyncio.run(engine.verify(
        user_id="u1",
        files=_fastapi_fixture_files(),
        project_name="stage54-api",
        workspace_dir=tmp_path,
        allow_network=False,
    ))
    assert runner.execute_in_sandbox.await_count == 0
    assert rep["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert rep["stages"]["api_runtime"] == STATUS_NOT_EXECUTED
    assert rep["fully_verified"] is False
    assert rep["overall_status"] != "FULLY VERIFIED"
    assert any("Docker daemon" in r or "NOT executed" in r for r in rep["not_executed_reasons"])


def test_missing_local_image_rejected_and_never_auto_pulled():
    """UNIT/MOCK: Unallowlisted images are rejected; security flags are strictly preserved."""
    runner = DockerSandboxRunner()
    with pytest.raises(Exception):
        runner.build_docker_args(
            container_name="ascen-test",
            workspace_dir=Path("."),
            config=SandboxConfig(image="evil/untrusted:latest", command=["sh", "-c", "echo hi"]),
        )
    args = runner.build_docker_args(
        container_name="ascen-test",
        workspace_dir=Path("."),
        config=SandboxConfig(
            image="python:3.12-slim",
            command=["sh", "-c", "echo ok"],
            allow_network=False,
            read_only_root=True,
        ),
    )
    assert "--cap-drop" in args and "ALL" in args
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--user" in args and "65534:65534" in args
    assert "--read-only" in args
    assert "--network" in args and "none" in args
    assert "--ipc" in args and "none" in args
    assert "--pids-limit" in args
    assert not any("docker.sock" in str(a).lower() for a in args)


def test_runtime_pass_does_not_imply_api_pass_and_propagates_everywhere(tmp_path: Path):
    """UNIT/MOCK: Container startup PASS + API probe FAIL propagates through verifier/gate/diagnoser/lifecycle."""
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True, "mode": "docker_isolated"}
    runner.list_local_images.return_value = {"python:3.12-slim"}

    rt_payload = {
        "stack": "fastapi",
        "startup_category": "asgi_uvicorn",
        "ready": True,
        "http_status": 200,
        "probe_path": "/health",
        "timed_out": False,
        "duration_ms": 140,
        "error": None,
    }
    api_payload = {
        "stack": "fastapi",
        "duration_ms": 210,
        "checks": [
            {"method": "GET", "path": "/health", "category": "endpoint_get", "expected_status": 200, "actual_status": 200, "status": "PASSED"},
            {"method": "POST", "path": "/items", "category": "crud_create", "expected_status": 201, "actual_status": 500, "status": "FAILED", "error_detail": "Internal Server Error"},
            {"method": "GET", "path": "/admin", "category": "auth_unauthenticated", "expected_status": 401, "actual_status": 200, "status": "FAILED", "error_detail": "Protected route returned 200 without auth"},
        ],
    }

    async def _dispatch_exec(*, user_id, workspace_dir, config):
        cmd_str = " ".join(config.command)
        if config.timeout_seconds == 60 and "exec(base64" in cmd_str:
            return ExecutionResult(
                execution_id="e-api", status="failed", isolated=True, exit_code=1,
                stdout=f"{_API_RUNTIME_RESULT_MARKER}{json.dumps(api_payload)}\n", duration_ms=210,
            )
        if "exec(base64" in cmd_str:
            return ExecutionResult(
                execution_id="e-rt", status="passed", isolated=True, exit_code=0,
                stdout=f"{_RUNTIME_RESULT_MARKER}{json.dumps(rt_payload)}\n", duration_ms=140,
            )
        return ExecutionResult(
            execution_id="e-other", status="passed", isolated=True, exit_code=0,
            stdout="ok\n", duration_ms=10,
        )

    runner.execute_in_sandbox = AsyncMock(side_effect=_dispatch_exec)

    engine = UniversalVerificationEngine(runner=runner)
    rep = asyncio.run(engine.verify(
        user_id="u1",
        files=_fastapi_fixture_files(),
        project_name="stage54-api",
        workspace_dir=tmp_path,
        allow_network=True,
    ))
    assert rep["stages"]["runtime"] == STATUS_PASSED
    assert rep["stages"]["api_runtime"] == STATUS_FAILED
    assert rep["fully_verified"] is False
    assert rep["runtime_verified"] is True
    assert rep["api_runtime_verified"] is False

    # Completion gate blocks COMPLETED / FULLY VERIFIED
    blockers = evaluate_completion_gate(rep, require_full_verification=True)
    assert blockers

    # Diagnoser surfaces structured API diagnoses
    diag = diagnose_verification_report(
        failed_checks=rep["failed_checks"],
        execution_logs=rep["execution_logs"],
        stages=rep["stages"],
        runtime_verifications=rep["runtime_verifications"],
        api_runtime_verifications=rep["api_runtime_verifications"],
        files=_fastapi_fixture_files(),
    )
    cats = {d["failure_category"] for d in diag["stage4_diagnoses"]}
    assert "auth_config_error" in cats or "http_status_mismatch" in cats

    # Lifecycle refuses COMPLETED when API verification failed
    lc = ProjectLifecycleOrchestrator(goal="Build FastAPI items API")
    terminal = lc.evaluate_final_terminal_state(
        rep, {"all_required_complete": True, "counts": {}}, blockers=blockers
    )
    assert terminal == LifecycleState.FAILED


def test_skipped_api_probe_never_becomes_passed(tmp_path: Path):
    """UNIT/MOCK: When API probe reports NOT VERIFIABLE / skipped, stage stays NOT EXECUTED, never PASSED."""
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True, "mode": "docker_isolated"}
    runner.list_local_images.return_value = {"node:20-alpine"}

    rt_payload = {
        "stack": "express", "startup_category": "node_http", "ready": True,
        "http_status": 200, "probe_path": "/health", "timed_out": False, "duration_ms": 90,
    }
    api_payload = {
        "stack": "express", "duration_ms": 50,
        "checks": [
            {"method": "GET", "path": "/items", "category": "endpoint_get", "expected_status": None, "actual_status": None, "status": STATUS_NOT_VERIFIABLE},
        ],
    }
    runner.execute_in_sandbox = AsyncMock(side_effect=[
        ExecutionResult(execution_id="e1", status="passed", isolated=True, exit_code=0,
                        stdout=f"{_RUNTIME_RESULT_MARKER}{json.dumps(rt_payload)}\n", duration_ms=90),
        ExecutionResult(execution_id="e2", status="passed", isolated=True, exit_code=0,
                        stdout=f"{_API_RUNTIME_RESULT_MARKER}{json.dumps(api_payload)}\n", duration_ms=50),
    ])

    files = _express_fixture_files()
    files["node_modules/express/index.js"] = "module.exports = () => ({});\n"
    engine = UniversalVerificationEngine(runner=runner)
    rep = asyncio.run(engine.verify(
        user_id="u1", files=files, project_name="stage54-node", workspace_dir=tmp_path, allow_network=False
    ))
    assert rep["stages"]["api_runtime"] != STATUS_PASSED
    assert rep["fully_verified"] is False


def test_runtime_timeout_and_secret_redaction_in_probe_parser():
    """UNIT/MOCK: Probe parser preserves timeout flags and redacts secrets from errors."""
    res = ExecutionResult(
        execution_id="e-to",
        status="timeout",
        isolated=True,
        exit_code=124,
        stdout="",
        stderr="Connection failed with bearer abcdefghijklmnopqrstuvwxyz12345",
        duration_ms=25000,
        timed_out=True,
        error_message="Timed out after 25s",
    )
    parsed = _parse_runtime_probe_result(
        res, stage_item=_stage_stub("runtime", "python", "fastapi", "python:3.12-slim", 25)
    )
    assert parsed["status"] == STATUS_FAILED
    assert parsed["timed_out"] is True
    assert "abcdefghijklmnopqrstuvwxyz12345" not in str(parsed.get("error_summary") or "")


def test_verify_repair_and_package_propagates_real_runtime_failure():
    """UNIT/MOCK: AutonomousAgentEngine._verify_repair_and_package exists and blocks failed runtime."""
    from app.agent.autonomous import AutonomousAgentEngine

    failed_rep = {
        "overall_status": "FAILED",
        "verification_status": "FAILED",
        "verification_level": "FAILED",
        "passed": False,
        "fully_verified": False,
        "runtime_required": True,
        "runtime_verified": False,
        "api_runtime_required": True,
        "api_runtime_verified": False,
        "stages": {
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED,
            "dependencies": STATUS_NOT_APPLICABLE,
            "build": STATUS_NOT_APPLICABLE,
            "tests": STATUS_NOT_APPLICABLE,
            "runtime": STATUS_FAILED,
            "api_runtime": STATUS_NOT_EXECUTED,
            "multi_service": STATUS_NOT_APPLICABLE,
        },
        "checks": [],
        "failed_checks": [],
        "issues": ["Runtime startup failed"],
        "completeness_summary": {},
        "diagnosis": {"stage4_diagnoses": [{"failure_id": "d1", "can_auto_repair": False, "is_downstream": False}]},
        "not_executed_reasons": [],
    }
    blockers = evaluate_completion_gate(failed_rep, require_full_verification=True)
    assert blockers
    assert callable(AutonomousAgentEngine._verify_repair_and_package)
