import asyncio
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.database.models import WorkspaceServiceInstance
from app.sandbox.service_manager import WorkspaceServiceManager, _db_owner_id


class _FakeRunner:
    def __init__(self):
        self.removed_containers: list[str] = []

    async def detect_availability_async(self):
        return {"available": True}

    async def _force_remove_container(self, cname: str) -> bool:
        self.removed_containers.append(cname)
        return True


def test_reconcile_protects_inflight_and_other_db_containers(db_session, monkeypatch):
    owner_db = _db_owner_id(db_session)
    now = datetime.now(timezone.utc)

    # In-flight starting service (no container_name committed yet, e.g. during ascen-prep-*)
    inflight_row = WorkspaceServiceInstance(
        id="svc-inflight-1111",
        workspace_id="ws-1",
        user_id="u-1",
        service_name="backend",
        subdir="backend",
        runtime="python",
        image="python:3.12-slim",
        command="pip install -r requirements.txt && uvicorn app.main:app",
        command_hash="h1",
        status="starting",
        health_status="unknown",
        container_name=None,
        network_name="ascen-ext-inflight",
        approved_at=now - timedelta(seconds=10),
    )
    db_session.add(inflight_row)
    db_session.commit()

    runner = _FakeRunner()
    mgr = WorkspaceServiceManager(runner=runner)
    removed_networks: list[str] = []

    async def _fake_rm_net(net_name: str) -> bool:
        removed_networks.append(net_name)
        return True

    monkeypatch.setattr(mgr, "_remove_network_if_unused", _fake_rm_net)
    monkeypatch.setattr("app.sandbox.service_manager.resolve_docker_binary", lambda: "docker")

    def _fake_subproc_run(args, **kwargs):
        if "ps" in args:
            stdout = "\n".join([
                f"ascen-prep-svc-inflight-aaa|svc-inflight-1111|{owner_db}",
                "ascen-svc-otherdb-bbb|svc-other-2222|otherdbhash1234",
                f"ascen-svc-orphan-ccc|svc-orphan-3333|{owner_db}",
            ]).encode("utf-8")
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr=b"")
        if "network" in args:
            stdout = "\n".join([
                f"ascen-ext-inflight|{owner_db}",
                "ascen-ext-otherdb|otherdbhash1234",
                f"ascen-ext-orphan|{owner_db}",
            ]).encode("utf-8")
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr=b"")
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr("app.sandbox.service_manager.subprocess.run", _fake_subproc_run)

    res = asyncio.run(mgr.reconcile_on_startup(db_session))
    db_session.refresh(inflight_row)

    # In-flight row must stay starting and its prep container/network untouched
    assert inflight_row.status == "starting"
    assert "ascen-prep-svc-inflight-aaa" not in runner.removed_containers
    assert "ascen-ext-inflight" not in removed_networks

    # Container/network owned by a different DB must never be reaped
    assert "ascen-svc-otherdb-bbb" not in runner.removed_containers
    assert "ascen-ext-otherdb" not in removed_networks

    # Genuine orphan owned by THIS DB is cleaned up
    assert runner.removed_containers == ["ascen-svc-orphan-ccc"]
    assert removed_networks == ["ascen-ext-orphan"]
    assert res["orphaned_containers"] == 1
    assert res["orphaned_networks"] == 1


def test_readiness_retries_transient_inspect_miss(monkeypatch):
    mgr = WorkspaceServiceManager(runner=_FakeRunner())
    monkeypatch.setattr("app.sandbox.service_manager.resolve_docker_binary", lambda: "docker")

    calls = {"n": 0}

    class _FakeProc:
        def __init__(self, rc):
            self.returncode = rc
            self.stdout = None
            self.stderr = None

    async def _fake_exec(*args, **kwargs):
        calls["n"] += 1
        return _FakeProc(rc=1 if calls["n"] < 3 else 0)

    async def _fake_rpb(proc, **kwargs):
        if proc.returncode != 0:
            return b"", b""
        return b"running|0|false\n", b""

    monkeypatch.setattr("app.sandbox.service_manager.asyncio.create_subprocess_exec", _fake_exec)
    monkeypatch.setattr("app.sandbox.service_manager.run_process_bounded", _fake_rpb)

    ready, health_st, err_code, err_msg, _logs = asyncio.run(
        mgr._wait_for_service_readiness_with_logs(
            container_name="ascen-svc-transient",
            host_port=None,
            timeout_seconds=5.0,
        )
    )
    assert ready is True
    assert health_st == "healthy"
    assert err_code is None
    assert calls["n"] == 3


def test_service_docker_args_includes_owner_db_label(tmp_path):
    mgr = WorkspaceServiceManager(runner=_FakeRunner())
    args = mgr._build_service_docker_args(
        container_name="ascen-svc-test",
        workspace_id="ws-1",
        user_id="u-1",
        service_id="s-1",
        service_name="api",
        workspace_dir=tmp_path,
        subdir=".",
        image="node:20-alpine",
        profile={"shell": ["sh", "-c"], "cache_env": {}, "tmpfs_size": "128m"},
        command="node index.js",
        allow_inter_service_network=False,
        allow_outbound_network=False,
        allow_loopback_preview=False,
        network_name=None,
        host_port=None,
        container_port=None,
        cpu_limit="1.0",
        memory_limit="512m",
        pids_limit=64,
        tmpfs_size="128m",
        owner_db="deadbeef12345678",
    )
    assert "ascen.owner_db=deadbeef12345678" in args
