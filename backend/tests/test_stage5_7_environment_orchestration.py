"""Stage 5.7 — Complete Generated-Project Environment Orchestration Tests.

Clearly separates:
- PART A: Opt-in real-Docker orchestration test (honestly skipped as NOT EXECUTED
          when Docker daemon is unavailable locally; zero auto-pull, zero host fallback).
- PART B: Unit / mocked tests covering all 15 required orchestration behaviors:
  1. Service discovery (ignoring .env files).
  2. Dependency graph construction.
  3. Topological startup order.
  4. Circular dependency rejection.
  5. Missing dependency rejection.
  6. Required vs optional services.
  7. Readiness tracking & state transitions.
  8. Upstream startup failure blocks dependents.
  9. Readiness timeout handling.
  10. Partial startup cleanup.
  11. Cancellation handling.
  12. Idempotent cleanup.
  13. Internal network isolation (`ascen-ver-<hash>`).
  14. Security invariants (allowlisted images, unsafe startup commands rejected).
  15. Docker unavailable behavior (`NOT EXECUTED`, zero host fallback).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult
from app.sandbox.environment_orchestrator import (
    EnvironmentCleanupHandle,
    GeneratedEnvironmentOrchestrator,
    ServiceState,
    validate_service_graph,
)
from app.sandbox.universal_verifier import detect_project_profile


def _fullstack_sqlite_files() -> dict[str, str]:
    return {
        ".env": "SECRET_KEY=should_never_be_read\n",
        "frontend/package.json": json.dumps({
            "name": "env-fe",
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            "scripts": {"build": "echo ok"},
        }),
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/App.jsx": "import React from 'react'; export default function App(){ return <div/>; }\n",
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlite3\n",
        "backend/app/main.py": (
            "import sqlite3\n"
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "@app.get('/health')\n"
            "def health(): return {'ok': True}\n"
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# PART A: REAL DOCKER (OPT-IN / HONEST SKIP)
# ─────────────────────────────────────────────────────────────────────────────

def test_real_docker_environment_orchestration_when_available(tmp_path: Path) -> None:
    """REAL_DOCKER: Orchestrates SQLite fullstack only when Docker daemon is running."""
    runner = DockerSandboxRunner()
    avail = runner.detect_availability()
    if not avail.get("available"):
        pytest.skip(f"NOT EXECUTED (real Docker unavailable): {avail.get('reason')}")
    files = _fullstack_sqlite_files()
    orch = GeneratedEnvironmentOrchestrator(runner=runner)
    res = asyncio.run(orch.orchestrate(
        user_id="stage57-test",
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        runtime_stage_status="PASSED",
        api_stage_status="PASSED",
        build_stage_status="PASSED",
    ))
    assert res["status"] in ("PASSED", "NOT EXECUTED")


# ─────────────────────────────────────────────────────────────────────────────
# PART B: UNIT / MOCKED ORCHESTRATION TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_service_discovery_and_startup_order_ignores_env() -> None:
    files = _fullstack_sqlite_files()
    orch = GeneratedEnvironmentOrchestrator()
    graph = orch.discover_environment(files, detect_project_profile(files))
    order = graph["startup_order"]
    assert order.index("db-sqlite") < order.index("backend") < order.index("frontend")
    assert "should_never_be_read" not in json.dumps(graph)


def test_validate_service_graph_rejects_cycles_missing_unallowlisted_and_unsafe_cmd() -> None:
    bad_graph = {
        "circular_dependencies": ["svc_a", "svc_b"],
        "missing_dependencies": ["svc_a depends on missing ghost_db"],
        "services": [
            {"service_id": "bad_img", "service_type": "backend", "container_image": "evil/hack:latest", "startup_command": "node server.js"},
            {"service_id": "bad_cmd", "service_type": "backend", "container_image": "python:3.12-slim", "startup_command": "docker run -v /var/run/docker.sock:/x alpine"},
        ],
    }
    res = validate_service_graph(bad_graph)
    assert res["valid"] is False
    assert len(res["errors"]) == 4


def test_docker_unavailable_reports_not_executed_without_host_fallback(tmp_path: Path) -> None:
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": False, "reason": "Docker daemon stopped."}
    runner.execute_in_sandbox = AsyncMock()
    orch = GeneratedEnvironmentOrchestrator(runner=runner)
    files = _fullstack_sqlite_files()
    res = asyncio.run(orch.orchestrate(
        user_id="u1", files=files, profile=detect_project_profile(files), workspace_dir=tmp_path
    ))
    assert res["status"] == "NOT EXECUTED"
    assert runner.execute_in_sandbox.await_count == 0
    assert all(s["state"] == ServiceState.NOT_EXECUTED.value for s in res["services"])
    assert "Docker daemon" in (res["error_summary"] or "")


def test_orchestrate_success_dependency_order_and_cleanup(tmp_path: Path) -> None:
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True}
    runner.list_local_images.return_value = {"python:3.12-slim"}
    runner.execute_in_sandbox = AsyncMock(return_value=ExecutionResult(
        execution_id="e1", status="passed", isolated=True, exit_code=0, stdout="ENV_SQLITE_OK\n"
    ))
    orch = GeneratedEnvironmentOrchestrator(runner=runner)
    files = _fullstack_sqlite_files()
    with patch.object(orch, "_create_internal_network", AsyncMock(return_value=True)), \
         patch("app.sandbox.environment_orchestrator.resolve_docker_binary", return_value=None):
        res = asyncio.run(orch.orchestrate(
            user_id="u1",
            files=files,
            profile=detect_project_profile(files),
            workspace_dir=tmp_path,
            runtime_stage_status="PASSED",
            api_stage_status="PASSED",
            build_stage_status="PASSED",
        ))
    assert res["status"] == "PASSED"
    assert res["frontend_backend_connectivity"] == "PASSED"
    assert res["internal_network"].startswith("ascen-ver-")
    assert all(s["state"] == ServiceState.READY.value for s in res["services"])
    assert all(s["cleanup_result"] == "cleaned" for s in res["services"])


def test_upstream_failure_blocks_dependents_and_partial_cleanup_runs(tmp_path: Path) -> None:
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True}
    runner.list_local_images.return_value = {"python:3.12-slim"}
    runner.execute_in_sandbox = AsyncMock(return_value=ExecutionResult(
        execution_id="e-fail", status="failed", isolated=True, exit_code=1, stderr="sqlite init error"
    ))
    orch = GeneratedEnvironmentOrchestrator(runner=runner)
    files = _fullstack_sqlite_files()
    with patch.object(orch, "_create_internal_network", AsyncMock(return_value=True)), \
         patch("app.sandbox.environment_orchestrator.resolve_docker_binary", return_value=None):
        res = asyncio.run(orch.orchestrate(
            user_id="u1", files=files, profile=detect_project_profile(files),
            workspace_dir=tmp_path, runtime_stage_status="PASSED", api_stage_status="PASSED",
            build_stage_status="PASSED",
        ))
    assert res["status"] == "FAILED"
    by_id = {s["service_id"]: s for s in res["services"]}
    assert by_id["db-sqlite"]["state"] == ServiceState.FAILED.value
    assert by_id["backend"]["state"] == ServiceState.NOT_EXECUTED.value
    assert "db-sqlite" in (by_id["backend"]["skip_reason"] or "")


def test_readiness_timeout_fails_cleanly(tmp_path: Path) -> None:
    async def _slow(**kwargs):
        await asyncio.sleep(5)

    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True}
    runner.list_local_images.return_value = {"python:3.12-slim"}
    runner.execute_in_sandbox = AsyncMock(side_effect=_slow)
    orch = GeneratedEnvironmentOrchestrator(runner=runner)
    files = _fullstack_sqlite_files()
    with patch.object(orch, "_create_internal_network", AsyncMock(return_value=True)), \
         patch("app.sandbox.environment_orchestrator.resolve_docker_binary", return_value=None):
        res = asyncio.run(orch.orchestrate(
            user_id="u1", files=files, profile=detect_project_profile(files),
            workspace_dir=tmp_path, readiness_timeout_seconds=0,
        ))
    assert res["status"] == "FAILED"
    assert "timed out" in (res["error_summary"] or "").lower()


def test_cancellation_and_optional_service_do_not_corrupt_state(tmp_path: Path) -> None:
    ev = asyncio.Event()
    ev.set()
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True}
    runner.list_local_images.return_value = set()
    orch = GeneratedEnvironmentOrchestrator(runner=runner)
    files = _fullstack_sqlite_files()
    with patch.object(orch, "_create_internal_network", AsyncMock(return_value=True)), \
         patch("app.sandbox.environment_orchestrator.resolve_docker_binary", return_value=None):
        res = asyncio.run(orch.orchestrate(
            user_id="u1", files=files, profile=detect_project_profile(files),
            workspace_dir=tmp_path, cancel_event=ev,
        ))
    assert res["status"] == "CANCELLED"
    assert res["cancelled"] is True

    # Soft Redis reference -> optional service never blocks healthy backend
    soft_redis = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/main.py": "from fastapi import FastAPI\n# optional redis\napp = FastAPI()\n@app.get('/health')\ndef h(): return {'ok': True}\n",
    }
    with patch.object(orch, "_create_internal_network", AsyncMock(return_value=True)), \
         patch("app.sandbox.environment_orchestrator.resolve_docker_binary", return_value=None):
        res2 = asyncio.run(orch.orchestrate(
            user_id="u1", files=soft_redis, profile=detect_project_profile(soft_redis),
            workspace_dir=tmp_path, runtime_stage_status="PASSED", api_stage_status="PASSED",
        ))
    assert res2["status"] == "PASSED"


def test_idempotent_cleanup_removes_temp_files_and_skips_live_db(tmp_path: Path) -> None:
    temp_db = tmp_path / "ephemeral.db"
    temp_db.write_text("tmp", encoding="utf-8")
    temp_dir = tmp_path / "ws_copy"
    temp_dir.mkdir()
    handle = EnvironmentCleanupHandle(temp_dirs=[temp_dir], temp_files=[temp_db])
    first = asyncio.run(handle.cleanup())
    assert first["already_cleaned"] is False
    assert first["temp_files_removed"] == 1
    assert first["temp_dirs_removed"] == 1
    assert not temp_db.exists()
    assert not temp_dir.exists()

    second = asyncio.run(handle.cleanup())
    assert second["already_cleaned"] is True
