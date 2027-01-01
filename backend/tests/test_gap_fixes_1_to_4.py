"""Regression tests for the 4 remaining gaps fixed after Stage 5.9:

Gap 1: Shared live full-stack container boot on a single ascen-ver-* network.
Gap 2: Hardened rootless/read-only DB specs & Dockerfiles for PG / MySQL / Mongo.
Gap 3: Cross-process atomic lifecycle locking (FileLifecycleLock + stale/TTL recovery).
Gap 4: spring_datasource_config alignment (tested directly by test_self_healing_contracts.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agent.project_lifecycle import (
    FileLifecycleLock,
    LifecycleConcurrencyError,
    ProjectLifecycleOrchestrator,
    clear_default_lock_dir,
    set_default_lock_dir,
)
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult
from app.sandbox.environment_orchestrator import (
    GeneratedEnvironmentOrchestrator,
    ServiceState,
    build_hardened_db_docker_args,
    build_service_container_docker_args,
)
from app.sandbox.runtime_registry import (
    ALLOWED_CONTAINER_IMAGES,
    HARDENED_DB_IMAGE_SPECS,
    resolve_hardened_db_spec,
)
from app.sandbox.universal_verifier import detect_project_profile


def test_gap1_service_container_args_and_live_shared_network_orchestration(tmp_path: Path) -> None:
    net = "ascen-ver-0123456789abcdef"
    args = build_service_container_docker_args(
        container_name="ascen-be-test",
        network_name=net,
        network_alias="backend",
        image="python:3.12-slim",
        command="python -m uvicorn main:app --host 0.0.0.0 --port 8000",
        workspace_dir=tmp_path,
        service_env={"PORT": "8000", "DATABASE_URL": "postgresql://db:5432/app", "SECRET_KEY": "must_drop"},
    )
    assert "--user" in args and "65534:65534" in args
    assert "--read-only" in args
    assert "--cap-drop" in args and "ALL" in args
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--network" in args and net in args
    assert "--network-alias" in args and "backend" in args
    assert "SECRET_KEY=must_drop" not in args
    assert "PORT=8000" in args
    assert not any("docker.sock" in str(a).lower() for a in args)

    files = {
        "frontend/package.json": json.dumps({
            "name": "g1-fe",
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            "scripts": {"build": "echo ok"},
        }),
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/App.jsx": "import React from 'react'; export default function App(){ return <div/>; }\n",
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/health')\ndef h(): return {'ok': True}\n",
    }
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": True}
    runner.list_local_images.return_value = {"python:3.12-slim", "node:20-alpine"}
    runner.execute_in_sandbox = AsyncMock(return_value=ExecutionResult(
        execution_id="probe", status="passed", isolated=True, exit_code=0, stdout="READY_HTTP=200\n"
    ))
    orch = GeneratedEnvironmentOrchestrator(runner=runner)
    started_containers: list[str] = []

    async def _fake_start(cmd_args, *, timeout_seconds=15):
        name_idx = cmd_args.index("--name") + 1
        started_containers.append(cmd_args[name_idx])
        return True, "cid1234567890", 0

    with patch.object(orch, "_create_internal_network", AsyncMock(return_value=True)), \
         patch.object(orch, "_start_detached_container", side_effect=_fake_start), \
         patch("app.sandbox.environment_orchestrator.resolve_docker_binary", return_value=None):
        res = asyncio.run(orch.orchestrate(
            user_id="u1",
            files=files,
            profile=detect_project_profile(files),
            workspace_dir=tmp_path,
            orchestrate_live=True,
            run_browser_e2e=True,
            api_stage_status="PASSED",
        ))
    assert res["status"] == "PASSED"
    assert res["frontend_backend_connectivity"] == "PASSED"
    assert len(started_containers) == 2
    assert started_containers[0].startswith("ascen-be-")
    assert started_containers[1].startswith("ascen-fe-")
    assert res["browser_e2e_verification"] is not None
    assert res["browser_e2e_verification"]["status"] == "NOT EXECUTED"


def test_gap2_hardened_rootless_db_specs_dockerfiles_and_args() -> None:
    db_dir = BACKEND_ROOT / "app" / "sandbox" / "hardened_db_images"
    for fname in ("Dockerfile.postgres", "Dockerfile.mysql", "Dockerfile.mongo", "README.md"):
        p = db_dir / fname
        assert p.is_file(), f"Missing {p}"
        if fname.startswith("Dockerfile"):
            txt = p.read_text(encoding="utf-8")
            assert "USER 65534:65534" in txt

    for db_id, spec in HARDENED_DB_IMAGE_SPECS.items():
        assert spec.pinned_image not in ALLOWED_CONTAINER_IMAGES
        # Without local pre-built image -> honest unmodified official spec (non-root False)
        std = resolve_hardened_db_spec(db_id, local_images=set())
        assert std is not None and std.supports_hardened_non_root is False
        # With pre-built local hardened image -> supports non-root + read-only
        hdn = resolve_hardened_db_spec(db_id, local_images={spec.pinned_image})
        assert hdn is not None and hdn.supports_hardened_non_root is True
        args = build_hardened_db_docker_args(
            db_type=db_id,
            container_name=f"ascen-db-{db_id}",
            network_name="ascen-ver-abcdef0123456789",
            network_alias=db_id,
            local_images={spec.pinned_image},
        )
        assert "--user" in args and "65534:65534" in args
        assert "--read-only" in args
        assert "--cap-drop" in args and "ALL" in args
        assert "--security-opt" in args and "no-new-privileges" in args
        assert "-p" not in args and "--publish" not in args
        assert any("uid=65534,gid=65534" in str(a) for a in args)

        with pytest.raises(ValueError):
            build_hardened_db_docker_args(
                db_type=db_id,
                container_name="bad",
                network_name="ascen-ver-abcdef0123456789",
                network_alias=db_id,
                local_images=set(),
            )


def test_gap3_cross_process_file_lifecycle_lock(tmp_path: Path) -> None:
    lock = FileLifecycleLock(tmp_path / "locks", ttl_seconds=60.0)
    tok = lock.acquire("lc_worker_1")

    # Separate OS process must be rejected while held
    check_code = (
        f"import sys; sys.path.insert(0, {str(BACKEND_ROOT)!r}); "
        f"from pathlib import Path; "
        f"from app.agent.project_lifecycle import FileLifecycleLock, LifecycleConcurrencyError; "
        f"lk = FileLifecycleLock(Path({str(tmp_path / 'locks')!r})); "
        f"exec('try:\\n lk.acquire(\"lc_worker_1\")\\n sys.exit(2)\\nexcept LifecycleConcurrencyError:\\n sys.exit(0)')"
    )
    proc = subprocess.run([sys.executable, "-c", check_code], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"Expected lock contention exit 0, got {proc.returncode}: {proc.stderr}"

    # Wrong owner token must NOT remove lock
    lock.release("lc_worker_1", "wrong-token")
    assert lock._lock_path("lc_worker_1").exists()

    # Correct owner token releases cleanly
    lock.release("lc_worker_1", tok)
    assert not lock._lock_path("lc_worker_1").exists()

    # Stale dead-PID lock is reclaimed automatically
    stale_path = lock._lock_path("lc_stale")
    stale_path.parent.mkdir(parents=True, exist_ok=True)
    stale_path.write_text(json.dumps({
        "lifecycle_id": "lc_stale", "owner_token": "old", "pid": 99999999, "acquired_at": time.time(),
    }), encoding="utf-8")
    tok2 = lock.acquire("lc_stale")
    lock.release("lc_stale", tok2)

    # Orchestrator integrates seamlessly with default lock dir
    set_default_lock_dir(tmp_path / "default_locks")
    try:
        lc = ProjectLifecycleOrchestrator(lifecycle_id="lc_orch_xproc", goal="test")
        lc.acquire_execution_guard()
        try:
            assert (tmp_path / "default_locks" / "lc_orch_xproc.lifecycle.lock").exists()
        finally:
            lc.release_execution_guard()
        assert not (tmp_path / "default_locks" / "lc_orch_xproc.lifecycle.lock").exists()
    finally:
        clear_default_lock_dir()
