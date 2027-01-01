"""Stage 5.5 — Secure Database and Redis Verification Architecture Test Suite.

Clearly separates:
- PART A: Real isolated SQLite stdlib verification (no live DB, no generated code on host)
          & real Docker Redis/SQLite integration tests (honestly skipped as NOT EXECUTED
          when Docker daemon or pinned images are unavailable locally).
- PART B: Unit / mocked architecture tests covering:
  - SQLite full CRUD + transaction rollback + cleanup probe structure
  - Redis RESP2 command harness (PING/SET/GET/DEL), unavailable, startup failure, timeout
  - PostgreSQL / MySQL / MongoDB honest NOT EXECUTED technical blockers
  - Invalid credentials & ephemeral secret non-leakage
  - Internal networking isolation & Docker security invariants
  - Distinct DB verification levels (container vs connectivity vs app-level operation)
  - Honest completion-gate & lifecycle status propagation
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agent.autonomous import evaluate_completion_gate
from app.agent.project_lifecycle import LifecycleState, ProjectLifecycleOrchestrator
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig
from app.sandbox.runtime_registry import (
    ALLOWED_CONTAINER_IMAGES,
    ALLOWED_DB_IMAGES,
    DATABASE_RUNTIME_REGISTRY,
    get_database_runtime_spec,
)
from app.sandbox.universal_verifier import (
    DB_LEVEL_APP_OP_VERIFIED,
    DB_LEVEL_CONNECTIVITY_VERIFIED,
    DB_LEVEL_CONTAINER_VERIFIED,
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    MultiServiceVerificationOrchestrator,
    UniversalVerificationEngine,
    _API_RUNTIME_RESULT_MARKER,
    _RUNTIME_RESULT_MARKER,
    _build_redis_client_probe_command,
    _build_redis_service_docker_args,
    _generate_ephemeral_db_credentials,
    _verification_network_name,
    detect_project_profile,
)


def _require_real_docker_images(required_images: set[str]) -> DockerSandboxRunner:
    runner = DockerSandboxRunner()
    avail = runner.detect_availability()
    if not avail.get("available"):
        pytest.skip(f"NOT EXECUTED (real Docker unavailable): {avail.get('reason')}")
    imgs = runner.list_local_images() or set()
    missing = sorted(required_images - imgs)
    if missing:
        pytest.skip(f"NOT EXECUTED (pinned image(s) missing locally; no auto-pull): {', '.join(missing)}")
    return runner


def _sqlite_fullstack_files() -> dict[str, str]:
    return {
        "frontend/package.json": json.dumps({
            "name": "fe-sq",
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            "scripts": {"build": "echo ok"},
        }),
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/App.jsx": "import React from 'react'; export default function App(){ fetch('/api/tasks'); return <div/>; }\n",
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlite3\n",
        "backend/app/main.py": (
            "import sqlite3\n"
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "@app.get('/health')\n"
            "def health(): return {'ok': True}\n"
            "@app.get('/api/tasks')\n"
            "def list_tasks(): return []\n"
        ),
    }


def _redis_backend_files() -> dict[str, str]:
    return {
        "backend/requirements.txt": "fastapi\nuvicorn\nredis\n",
        "backend/app/main.py": (
            "import redis\n"
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "@app.get('/health')\n"
            "def health(): return {'ok': True}\n"
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# PART A: REAL ISOLATED SQLITE & REAL DOCKER DB TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_real_sqlite_full_crud_rollback_and_cleanup(tmp_path: Path) -> None:
    """REAL_DB (isolated temp SQLite): Verifies create, table, CRUD, transaction rollback, cleanup."""
    db_file = tmp_path / "isolated_stage55_test.db"
    assert "ascen_engine.db" not in str(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)")
        conn.execute("INSERT INTO items (name) VALUES (?)", ("alpha",))
        conn.commit()
        assert conn.execute("SELECT name FROM items WHERE id=1").fetchone() == ("alpha",)

        conn.execute("UPDATE items SET name=? WHERE id=1", ("beta",))
        conn.commit()
        assert conn.execute("SELECT name FROM items WHERE id=1").fetchone() == ("beta",)

        # Explicit transaction rollback must NOT persist uncommitted row
        conn.execute("INSERT INTO items (name) VALUES (?)", ("should_rollback",))
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone() == (1,)

        conn.execute("DELETE FROM items WHERE id=1")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone() == (0,)
    finally:
        conn.close()
        if db_file.exists():
            db_file.unlink()
    assert not db_file.exists()


def test_real_docker_redis_harness_when_available(tmp_path: Path) -> None:
    """REAL_DOCKER_DB: Runs hardened non-root Redis + RESP2 probe over internal network."""
    runner = _require_real_docker_images({"redis:7.2-alpine", "python:3.12-slim"})
    orch = MultiServiceVerificationOrchestrator(runner=runner)
    files = _redis_backend_files()
    rep = asyncio.run(orch.verify_services(
        user_id="stage55-test",
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        build_stage_status=STATUS_NOT_APPLICABLE,
        docker_ok=True,
    ))
    assert rep["network_cleaned_up"] is True
    svcs = {s["service_id"]: s for s in rep["services"]}
    assert svcs["db-redis"]["db_connection_status"] == STATUS_PASSED
    assert svcs["db-redis"]["db_verification_level"] == DB_LEVEL_CONNECTIVITY_VERIFIED
    assert svcs["db-redis"]["cleanup_status"] == "cleaned"


# ─────────────────────────────────────────────────────────────────────────────
# PART B: UNIT / MOCKED SECURITY, HARNESS & STATUS PROPAGATION TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_db_verification_levels_are_distinct() -> None:
    assert len({
        DB_LEVEL_CONTAINER_VERIFIED,
        DB_LEVEL_CONNECTIVITY_VERIFIED,
        DB_LEVEL_APP_OP_VERIFIED,
    }) == 3


def test_redis_docker_args_enforce_all_hardened_security_invariants() -> None:
    net = _verification_network_name("stage55-run")
    args = _build_redis_service_docker_args(
        container_name="ascen-redis-test",
        network_name=net,
        network_alias="redis-svc",
    )
    assert "redis:7.2-alpine" in args
    assert "redis:7.2-alpine" in ALLOWED_DB_IMAGES
    assert "redis:7.2-alpine" not in ALLOWED_CONTAINER_IMAGES
    assert "--user" in args and "65534:65534" in args
    assert "--read-only" in args
    assert "--cap-drop" in args and "ALL" in args
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--ipc" in args and "none" in args
    assert "--pids-limit" in args
    assert "--network" in args and net in args
    assert "--network-alias" in args and "redis-svc" in args
    assert "-p" not in args and "--publish" not in args
    assert not any("docker.sock" in str(a).lower() for a in args)

    # Reject non-isolated network names
    with pytest.raises(ValueError):
        _build_redis_service_docker_args(
            container_name="c", network_name="bridge", network_alias="redis"
        )
    with pytest.raises(ValueError):
        _build_redis_service_docker_args(
            container_name="c", network_name="host", network_alias="redis"
        )


def test_redis_client_probe_contains_ping_set_get_del() -> None:
    import base64
    cmd = _build_redis_client_probe_command(host="redis-svc", port=6379, timeout_seconds=10)
    b64_part = cmd.split("b64decode('")[1].split("')")[0]
    src = base64.b64decode(b64_part).decode("utf-8")
    for op in ('"PING"', '"SET"', '"GET"', '"DEL"', "REDIS_OK"):
        assert op in src


def test_sqlite_probe_command_covers_crud_rollback_and_cleanup(tmp_path: Path) -> None:
    seen_cmds: list[str] = []

    class _CapRunner:
        def detect_availability(self):
            return {"available": True, "mode": "docker_isolated"}

        def list_local_images(self):
            return {"python:3.12-slim"}

        async def execute_in_sandbox(self, *, user_id, workspace_dir, config):
            seen_cmds.append(" ".join(config.command))
            assert config.allow_network is False
            assert config.read_only_root is True
            return ExecutionResult(
                execution_id="sq1", status="passed", isolated=True, exit_code=0,
                stdout="SQLITE_OK\nSQLITE_FULL_CRUD_ROLLBACK_OK\n", duration_ms=35,
            )

    files = _sqlite_fullstack_files()
    orch = MultiServiceVerificationOrchestrator(runner=_CapRunner())
    rep = asyncio.run(orch.verify_services(
        user_id="u1",
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        build_stage_status=STATUS_PASSED,
        docker_ok=True,
    ))
    assert seen_cmds
    sq_cmd = seen_cmds[0]
    for token in ("CREATE TABLE", "INSERT INTO", "SELECT", "UPDATE", "rollback()", "DELETE FROM", "os.unlink", "SQLITE_OK"):
        assert token in sq_cmd
    assert "ascen_engine.db" not in sq_cmd
    # Ensure the embedded Python probe actually compiles and executes cleanly (catches SyntaxError regressions)
    assert 'python -c "' in sq_cmd and sq_cmd.endswith('"')
    probe_src = sq_cmd.split('python -c "', 1)[1][:-1]
    compile(probe_src, "<sqlite_probe>", "exec")
    ns: dict = {}
    exec(probe_src.replace("dir='/tmp'", f"dir={str(tmp_path)!r}"), ns)
    assert not list(tmp_path.glob("ascen_sq_*.db")), "SQLite probe must clean up its temp DB"
    svcs = {s["service_id"]: s for s in rep["services"]}
    assert svcs["db-sqlite"]["db_verification_level"] == DB_LEVEL_CONNECTIVITY_VERIFIED
    assert svcs["backend"]["db_verification_level"] == DB_LEVEL_APP_OP_VERIFIED


def test_sqlite_probe_error_summary_prefers_stderr(tmp_path: Path) -> None:
    class _FailRunner:
        def detect_availability(self):
            return {"available": True, "mode": "docker_isolated"}

        def list_local_images(self):
            return {"python:3.12-slim"}

        async def execute_in_sandbox(self, *, user_id, workspace_dir, config):
            return ExecutionResult(
                execution_id="sq_fail",
                status="failed",
                isolated=True,
                exit_code=1,
                stdout="",
                stderr="SyntaxError: invalid syntax\n",
                error_message="Verification command exited with non-zero status.",
                duration_ms=20,
            )

    files = _sqlite_fullstack_files()
    orch = MultiServiceVerificationOrchestrator(runner=_FailRunner())
    rep = asyncio.run(orch.verify_services(
        user_id="u1",
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        build_stage_status=STATUS_PASSED,
        docker_ok=True,
    ))
    svcs = {s["service_id"]: s for s in rep["services"]}
    assert svcs["db-sqlite"]["startup_status"] == STATUS_FAILED
    assert "SyntaxError: invalid syntax" in (svcs["db-sqlite"]["error_summary"] or "")


def test_backend_does_not_claim_app_op_verified_when_api_failed(tmp_path: Path) -> None:
    class _SqOkRunner:
        def list_local_images(self):
            return {"python:3.12-slim"}

        async def execute_in_sandbox(self, **kwargs):
            return ExecutionResult(
                execution_id="sq1", status="passed", isolated=True, exit_code=0,
                stdout="SQLITE_OK\n", duration_ms=25,
            )

    files = _sqlite_fullstack_files()
    orch = MultiServiceVerificationOrchestrator(runner=_SqOkRunner())
    rep = asyncio.run(orch.verify_services(
        user_id="u1",
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_FAILED,
        build_stage_status=STATUS_PASSED,
        docker_ok=True,
    ))
    svcs = {s["service_id"]: s for s in rep["services"]}
    assert svcs["db-sqlite"]["db_verification_level"] == DB_LEVEL_CONNECTIVITY_VERIFIED
    assert svcs["backend"]["db_verification_level"] == DB_LEVEL_CONNECTIVITY_VERIFIED
    assert svcs["backend"]["db_verification_level"] != DB_LEVEL_APP_OP_VERIFIED


def test_redis_unavailable_and_startup_failure_and_timeout(tmp_path: Path) -> None:
    files = _redis_backend_files()
    prof = detect_project_profile(files)

    # 1. Missing local image -> honest NOT EXECUTED
    runner_no_img = MagicMock(spec=DockerSandboxRunner)
    runner_no_img.list_local_images.return_value = set()
    orch1 = MultiServiceVerificationOrchestrator(runner=runner_no_img)
    r1 = asyncio.run(orch1.verify_services(
        user_id="u1", files=files, profile=prof, workspace_dir=tmp_path,
        runtime_stage_status=STATUS_PASSED, api_stage_status=STATUS_PASSED,
        build_stage_status=STATUS_NOT_APPLICABLE, docker_ok=True,
    ))
    assert r1["status"] == STATUS_NOT_EXECUTED
    sv1 = next(s for s in r1["services"] if s["runtime_type"] == "redis")
    assert sv1["db_verification_level"] is None

    # 2. Container started, probe timed out -> FAILED with level DATABASE_CONTAINER_VERIFIED (NOT connectivity!)
    runner_to = MagicMock(spec=DockerSandboxRunner)
    runner_to.list_local_images.return_value = {"redis:7.2-alpine", "python:3.12-slim"}
    orch2 = MultiServiceVerificationOrchestrator(runner=runner_to)
    with patch.object(orch2, "_create_internal_network", AsyncMock(return_value=True)), \
         patch.object(orch2, "_remove_internal_network", AsyncMock(return_value=True)), \
         patch.object(orch2, "_run_redis_container_harness", AsyncMock(return_value={
             "ok": False,
             "container_started": True,
             "db_verification_level": DB_LEVEL_CONTAINER_VERIFIED,
             "exit_code": 124,
             "duration_ms": 25000,
             "error_summary": "Redis probe timed out",
             "cleanup_status": "cleaned",
         })):
        r2 = asyncio.run(orch2.verify_services(
            user_id="u1", files=files, profile=prof, workspace_dir=tmp_path,
            runtime_stage_status=STATUS_PASSED, api_stage_status=STATUS_PASSED,
            build_stage_status=STATUS_NOT_APPLICABLE, docker_ok=True,
        ))
    assert r2["status"] == STATUS_FAILED
    assert r2["network_cleaned_up"] is True
    sv2 = next(s for s in r2["services"] if s["runtime_type"] == "redis")
    assert sv2["db_verification_level"] == DB_LEVEL_CONTAINER_VERIFIED
    assert sv2["db_verification_level"] != DB_LEVEL_CONNECTIVITY_VERIFIED

    # 3. Container started, probe PASSED -> PASSED with DATABASE_CONNECTIVITY_VERIFIED
    with patch.object(orch2, "_create_internal_network", AsyncMock(return_value=True)), \
         patch.object(orch2, "_remove_internal_network", AsyncMock(return_value=True)), \
         patch.object(orch2, "_run_redis_container_harness", AsyncMock(return_value={
             "ok": True,
             "container_started": True,
             "db_verification_level": DB_LEVEL_CONNECTIVITY_VERIFIED,
             "exit_code": 0,
             "duration_ms": 410,
             "error_summary": None,
             "cleanup_status": "cleaned",
         })):
        r3 = asyncio.run(orch2.verify_services(
            user_id="u1", files=files, profile=prof, workspace_dir=tmp_path,
            runtime_stage_status=STATUS_PASSED, api_stage_status=STATUS_PASSED,
            build_stage_status=STATUS_NOT_APPLICABLE, docker_ok=True,
        ))
    assert r3["status"] == STATUS_PASSED
    sv3 = next(s for s in r3["services"] if s["runtime_type"] == "redis")
    assert sv3["db_verification_level"] == DB_LEVEL_CONNECTIVITY_VERIFIED
    be3 = next(s for s in r3["services"] if s["service_type"] == "backend")
    assert be3["db_verification_level"] == DB_LEVEL_APP_OP_VERIFIED


@pytest.mark.parametrize("db_id,req_line", [
    ("postgresql", "psycopg2-binary"),
    ("mysql", "pymysql"),
    ("mongodb", "pymongo"),
])
def test_non_root_incompatible_databases_stay_not_executed_with_blocker(tmp_path: Path, db_id: str, req_line: str) -> None:
    spec = get_database_runtime_spec(db_id)
    assert spec is not None
    assert spec.supports_hardened_non_root is False
    assert "65534:65534" in spec.limitation_reason
    assert "--read-only" in spec.limitation_reason

    files = {
        "backend/requirements.txt": f"fastapi\nuvicorn\n{req_line}\n",
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/health')\ndef h(): return {'ok': True}\n",
    }
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True, "mode": "docker_isolated"}
    runner.list_local_images.return_value = {spec.pinned_image, "python:3.12-slim"}
    runner.execute_in_sandbox = AsyncMock(return_value=ExecutionResult(
        execution_id="e1", status="passed", isolated=True, exit_code=0,
        stdout=f"{_RUNTIME_RESULT_MARKER}{json.dumps({'ready': True, 'http_status': 200})}\n",
    ))

    orch = MultiServiceVerificationOrchestrator(runner=runner)
    rep = asyncio.run(orch.verify_services(
        user_id="u1", files=files, profile=detect_project_profile(files),
        workspace_dir=tmp_path, runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED, build_stage_status=STATUS_NOT_APPLICABLE,
        docker_ok=True,
    ))
    assert rep["status"] == STATUS_NOT_EXECUTED
    db_svc = next(s for s in rep["services"] if s["runtime_type"] == db_id)
    assert db_svc["db_connection_status"] == STATUS_NOT_EXECUTED
    assert db_svc["db_verification_level"] is None
    assert "65534:65534" in (db_svc["skip_reason"] or "")


def test_required_db_not_executed_blocks_fully_verified_and_ephemeral_creds_unique():
    c1 = _generate_ephemeral_db_credentials("postgresql")
    c2 = _generate_ephemeral_db_credentials("postgresql")
    assert c1["db_password"] != c2["db_password"]
    assert c1["db_name"] != c2["db_name"]

    unverified_rep = {
        "overall_status": "PARTIALLY VERIFIED",
        "verification_status": "PARTIALLY_VERIFIED",
        "passed": True,
        "fully_verified": False,
        "runtime_required": True,
        "runtime_verified": True,
        "api_runtime_required": True,
        "api_runtime_verified": True,
        "multi_service_required": True,
        "multi_service_verified": False,
        "stages": {
            "generated": STATUS_PASSED, "static": STATUS_PASSED,
            "runtime": STATUS_PASSED, "api_runtime": STATUS_PASSED,
            "multi_service": STATUS_NOT_EXECUTED,
        },
        "checks": [],
        "issues": [],
        "completeness_summary": {},
    }
    blockers = evaluate_completion_gate(unverified_rep, require_full_verification=True)
    assert blockers
    lc = ProjectLifecycleOrchestrator(goal="Build FastAPI + Postgres app")
    assert lc.evaluate_final_terminal_state(
        unverified_rep, {"all_required_complete": True, "counts": {}}, blockers=blockers
    ) != LifecycleState.COMPLETED
