import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest

from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.core.exceptions import ValidationError
from app.database.models import CodeWorkspace, TerminalExecution, User
from app.sandbox.docker_runner import (
    RUNTIME_PROFILES,
    DockerSandboxRunner,
    ExecutionResult,
    SandboxConfig,
    resolve_runtime_profile,
    validate_sandbox_command,
)
from app.services.terminal_service import TerminalExecutionService
from app.services.workspace_service import workspace_service
from tests.conftest import register_and_login


def _create_sample_workspace(client, headers: dict, name: str = "TermDemo") -> dict:
    files = [
        ("files", ("app.py", b"print('hello')\n", "text/plain")),
        ("files", ("README.md", b"# TermDemo\n", "text/markdown")),
    ]
    data = {"paths": '["app.py","README.md"]', "name": name}
    resp = client.post("/api/v1/workspaces/upload-folder", files=files, data=data, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_runtime_profiles_and_resolution():
    for expected in ("python", "node", "javascript", "java", "go", "rust"):
        assert expected in RUNTIME_PROFILES
        key, profile = resolve_runtime_profile(expected)
        assert key == expected
        assert profile["image"]
        assert profile["shell"] == ["sh", "-c"]

    with pytest.raises(ValidationError):
        resolve_runtime_profile("cobol")


@pytest.mark.parametrize(
    "bad_cmd",
    [
        "",
        "   ",
        "echo hi\x00world",
        "cat /var/run/docker.sock",
        "docker run --privileged alpine sh",
        "docker run --cap-add SYS_ADMIN alpine sh",
        "docker run --network=host alpine sh",
        "docker run -v /:/host alpine sh",
        "rm -rf /",
        "sudo ls",
        ":(){ :|:& };:",
    ],
)
def test_validate_sandbox_command_blocks_unsafe_commands(bad_cmd: str):
    with pytest.raises(ValidationError):
        validate_sandbox_command(bad_cmd)


def test_build_docker_args_security_hardening(tmp_path: Path):
    runner = DockerSandboxRunner()
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    cfg = SandboxConfig(
        image="python:3.12-slim",
        command=["sh", "-c", "pytest -q"],
        cpu_limit="1.0",
        memory_limit="512m",
        pids_limit=64,
        timeout_seconds=60,
        allow_network=False,
        read_only_root=True,
        workdir="/workspace",
        writable_mount=True,
    )
    args = runner.build_docker_args(container_name="ascen-test", workspace_dir=ws_dir, config=cfg)
    joined = " ".join(args)
    assert "--rm" in args
    assert "--network" in args and args[args.index("--network") + 1] == "none"
    assert "--cap-drop" in args and args[args.index("--cap-drop") + 1] == "ALL"
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--user" in args and args[args.index("--user") + 1] == "65534:65534"
    assert "--read-only" in args
    assert "--pids-limit" in args and args[args.index("--pids-limit") + 1] == "64"
    assert "--memory" in args and args[args.index("--memory") + 1] == "512m"
    assert "--cpus" in args and args[args.index("--cpus") + 1] == "1.0"
    assert "docker.sock" not in joined.lower()


def test_terminal_runtimes_and_approval_gate(client, monkeypatch):
    headers, _ = register_and_login(client, "term1@example.com", "Term One")
    ws = _create_sample_workspace(client, headers)

    rt_resp = client.get(f"/api/v1/workspaces/{ws['id']}/terminal/runtimes", headers=headers)
    assert rt_resp.status_code == 200, rt_resp.text
    rt_data = rt_resp.json()
    assert "docker" in rt_data
    assert any(r["id"] == "python" for r in rt_data["runtimes"])

    # Without approval, NEVER execute even if Docker were available
    run_resp = client.post(
        f"/api/v1/workspaces/{ws['id']}/terminal/run",
        json={"command": "python app.py", "runtime": "python", "approved": False},
        headers=headers,
    )
    assert run_resp.status_code == 200, run_resp.text
    body = run_resp.json()
    assert body["status"] == "awaiting_approval"
    assert body["isolated"] is False
    assert body.get("command_hash")


def _create_pending_approval(client, headers: dict, ws_id: str, command: str, runtime: str = "python", allow_network: bool = False) -> dict:
    resp = client.post(
        f"/api/v1/workspaces/{ws_id}/terminal/run",
        json={"command": command, "runtime": runtime, "allow_network": allow_network, "approved": False},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "awaiting_approval"
    assert body["isolated"] is False
    assert body.get("id")
    assert body.get("command_hash")
    assert body.get("expires_at")
    return body


def test_terminal_docker_unavailable_never_executes_on_host(client, tmp_path: Path):
    headers, _ = register_and_login(client, "term2@example.com", "Term Two")
    ws = _create_sample_workspace(client, headers)
    marker = tmp_path / "should_not_exist.txt"
    cmd = f"python -c \"open('{marker.as_posix()}','w').write('pwned')\""
    pending = _create_pending_approval(client, headers, ws["id"], cmd)

    from app.services.terminal_service import terminal_service

    with patch.object(
        terminal_service.runner,
        "detect_availability",
        return_value={"available": False, "mode": "static_only", "reason": "Docker CLI not installed."},
    ):
        resp = client.post(
            f"/api/v1/workspaces/{ws['id']}/terminal/run",
            json={
                "command": cmd,
                "runtime": "python",
                "approved": True,
                "approval_execution_id": pending["id"],
                "command_hash": pending["command_hash"],
            },
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "sandbox_unavailable"
    assert data["isolated"] is False
    assert not marker.exists()
    assert "NOT executed on the host" in (data.get("limitation") or "")


def test_terminal_mocked_docker_run_redacts_secrets_and_persists_history(client, monkeypatch):
    headers, _ = register_and_login(client, "term3@example.com", "Term Three")
    ws = _create_sample_workspace(client, headers)
    pending = _create_pending_approval(client, headers, ws["id"], "pytest -q")

    from app.services.terminal_service import terminal_service

    fake_result = ExecutionResult(
        execution_id="exec-fake",
        status="passed",
        isolated=True,
        exit_code=0,
        stdout="ok token=AIzaSy1234567890ABCDEFGHIJKLMN\n",
        stderr="warn sk-or-v1-abcdefghijklmnopqrstuvwxyz123456\n",
        duration_ms=42,
        image="python:3.12-slim",
        network_enabled=False,
    )
    mock_exec = AsyncMock(return_value=fake_result)
    with patch.object(terminal_service.runner, "execute_in_sandbox", mock_exec):
        resp = client.post(
            f"/api/v1/workspaces/{ws['id']}/terminal/run",
            json={
                "command": "pytest -q",
                "runtime": "python",
                "approved": True,
                "approval_execution_id": pending["id"],
                "command_hash": pending["command_hash"],
            },
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["status"] == "passed"
    assert out["isolated"] is True
    assert out["exit_code"] == 0
    assert "AIzaSy" not in out["stdout"]
    assert "sk-or-v1-" not in out["stderr"]
    assert "[REDACTED]" in out["stdout"]
    assert "[REDACTED]" in out["stderr"]
    mock_exec.assert_awaited_once()

    # Replaying the same already-used approval MUST fail
    replay = client.post(
        f"/api/v1/workspaces/{ws['id']}/terminal/run",
        json={
            "command": "pytest -q",
            "runtime": "python",
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": pending["command_hash"],
        },
        headers=headers,
    )
    assert replay.status_code == 400

    hist_resp = client.get(f"/api/v1/workspaces/{ws['id']}/terminal/history", headers=headers)
    assert hist_resp.status_code == 200, hist_resp.text
    executions = hist_resp.json()["executions"]
    assert len(executions) >= 1
    assert executions[0]["id"] == out["id"]


def test_terminal_server_verified_approval_rejects_tampering_expiry_and_cross_scope(client, db_session):
    from datetime import datetime, timedelta, timezone

    alice_headers, _ = register_and_login(client, "srv_alice@example.com", "Srv Alice")
    bob_headers, _ = register_and_login(client, "srv_bob@example.com", "Srv Bob")
    ws_a1 = _create_sample_workspace(client, alice_headers, name="AliceWS1")
    ws_a2 = _create_sample_workspace(client, alice_headers, name="AliceWS2")

    # 1. Client-supplied approved=True without pending approval_execution_id / hash is REJECTED
    bare = client.post(
        f"/api/v1/workspaces/{ws_a1['id']}/terminal/run",
        json={"command": "pytest -q", "runtime": "python", "approved": True},
        headers=alice_headers,
    )
    assert bare.status_code == 400

    # Create a real pending approval on ws_a1 for Alice
    pending = _create_pending_approval(client, alice_headers, ws_a1["id"], "pytest -q", runtime="python")

    # 2. Modified command rejected
    bad_cmd = client.post(
        f"/api/v1/workspaces/{ws_a1['id']}/terminal/run",
        json={
            "command": "python -c 'print(123)'",
            "runtime": "python",
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": pending["command_hash"],
        },
        headers=alice_headers,
    )
    assert bad_cmd.status_code == 400

    # 3. Modified runtime rejected
    bad_rt = client.post(
        f"/api/v1/workspaces/{ws_a1['id']}/terminal/run",
        json={
            "command": "pytest -q",
            "runtime": "node",
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": pending["command_hash"],
        },
        headers=alice_headers,
    )
    assert bad_rt.status_code == 400

    # 4. Modified allow_network rejected
    bad_net = client.post(
        f"/api/v1/workspaces/{ws_a1['id']}/terminal/run",
        json={
            "command": "pytest -q",
            "runtime": "python",
            "allow_network": True,
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": pending["command_hash"],
        },
        headers=alice_headers,
    )
    assert bad_net.status_code == 400

    # 5. Tampered command_hash rejected
    bad_hash = client.post(
        f"/api/v1/workspaces/{ws_a1['id']}/terminal/run",
        json={
            "command": "pytest -q",
            "runtime": "python",
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": "deadbeef" * 3,
        },
        headers=alice_headers,
    )
    assert bad_hash.status_code == 400

    # 6. Cross-workspace approval attempt rejected
    wrong_ws = client.post(
        f"/api/v1/workspaces/{ws_a2['id']}/terminal/run",
        json={
            "command": "pytest -q",
            "runtime": "python",
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": pending["command_hash"],
        },
        headers=alice_headers,
    )
    assert wrong_ws.status_code == 404

    # 7. Cross-user approval attempt rejected (Bob cannot approve Alice's pending execution)
    wrong_user = client.post(
        f"/api/v1/workspaces/{ws_a1['id']}/terminal/run",
        json={
            "command": "pytest -q",
            "runtime": "python",
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": pending["command_hash"],
        },
        headers=bob_headers,
    )
    assert wrong_user.status_code == 404

    # 8. Expired pending execution rejected and marked cancelled
    row = db_session.query(TerminalExecution).filter(TerminalExecution.id == pending["id"]).first()
    row.created_at = datetime.now(timezone.utc) - timedelta(seconds=360)
    db_session.commit()
    expired = client.post(
        f"/api/v1/workspaces/{ws_a1['id']}/terminal/run",
        json={
            "command": "pytest -q",
            "runtime": "python",
            "approved": True,
            "approval_execution_id": pending["id"],
            "command_hash": pending["command_hash"],
        },
        headers=alice_headers,
    )
    assert expired.status_code == 400
    db_session.refresh(row)
    assert row.status == "cancelled"


def test_terminal_cancel_and_cross_user_isolation(client, db_session):
    alice_headers, _ = register_and_login(client, "alice_term@example.com", "Alice")
    bob_headers, _ = register_and_login(client, "bob_term@example.com", "Bob")
    ws = _create_sample_workspace(client, alice_headers, name="AliceWS")

    alice = db_session.query(User).filter(User.email == "alice_term@example.com").first()
    row = TerminalExecution(
        workspace_id=ws["id"],
        user_id=alice.id,
        runtime="python",
        image="python:3.12-slim",
        command="sleep 30",
        status="running",
        isolated=True,
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)

    # Bob cannot read runtimes, history, run, or cancel Alice's workspace
    assert client.get(f"/api/v1/workspaces/{ws['id']}/terminal/runtimes", headers=bob_headers).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws['id']}/terminal/history", headers=bob_headers).status_code == 404
    assert client.post(
        f"/api/v1/workspaces/{ws['id']}/terminal/run",
        json={"command": "ls", "runtime": "python", "approved": True},
        headers=bob_headers,
    ).status_code == 404
    assert client.post(
        f"/api/v1/workspaces/{ws['id']}/terminal/{row.id}/cancel",
        headers=bob_headers,
    ).status_code == 404

    from app.services.terminal_service import terminal_service

    with patch.object(terminal_service.runner, "cancel_execution", AsyncMock(return_value=True)):
        cancel_resp = client.post(
            f"/api/v1/workspaces/{ws['id']}/terminal/{row.id}/cancel",
            headers=alice_headers,
        )
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json()["status"] == "cancelled"


def test_agent_run_command_tool_always_requires_approval(client, db_session):
    headers, _ = register_and_login(client, "agent_term@example.com", "Agent Term")
    ws_data = _create_sample_workspace(client, headers, name="AgentTermWS")
    user = db_session.query(User).filter(User.email == "agent_term@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])

    overlay = WorkspaceOverlay(base_files=workspace_service.read_all_files(ws))
    tool_exec = WorkspaceToolExecutor(ws, overlay, user_id=user.id)
    res = asyncio.run(tool_exec.execute("run_command", {"command": "pytest -q", "runtime": "python"}))
    assert res["ok"] is True
    assert res["executed"] is False
    assert res["requires_approval"] is True
    assert res["status"] == "awaiting_approval"
    assert res["command_hash"]

    # Unsafe command rejected even before asking approval
    bad = asyncio.run(tool_exec.execute("run_command", {"command": "rm -rf /", "runtime": "python"}))
    assert bad["ok"] is False
