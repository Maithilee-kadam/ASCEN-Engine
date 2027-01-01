import asyncio
import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.api.workspace import _ACTIVE_WORKSPACE_RUNS, _run_workspace_agent_bg
from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.database.models import CodeWorkspace, Task
from app.sandbox.execution_interpreter import collect_output_files, snapshot_workspace_files
from app.services.workspace_service import (
    is_symlink_or_reparse_point,
    sanitize_log_path,
    workspace_service,
)
from tests.conftest import register_and_login


def _make_fake_stat(mode: int, attrs: int = 0, size: int = 10, mtime_ns: int = 1):
    return SimpleNamespace(
        st_mode=mode,
        st_file_attributes=attrs,
        st_size=size,
        st_mtime_ns=mtime_ns,
    )


def _create_ws(client, headers: dict, name: str = "RegressionWS") -> dict:
    resp = client.post(
        "/api/v1/workspaces/upload-folder",
        files=[
            ("files", ("app.py", b"print('hello')\n", "text/x-python")),
            ("files", ("README.md", b"# Demo\n", "text/markdown")),
        ],
        data={"paths": '["app.py","README.md"]', "name": name},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_read_all_files_skips_excluded_dirs_reparse_points_secrets_and_binaries(
    client, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    headers, _ = register_and_login(client, "oserr_ws@example.com", "OS Err")
    ws_data = _create_ws(client, headers, name="school-mgmt-reg")
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_data["id"]).first()
    files_dir = workspace_service.get_files_dir(ws.user_id, ws.id)

    # Simulate Docker-created artifacts inside bind-mounted workspace
    bin_dir = files_dir / "frontend" / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lx_link = bin_dir / "autoprefixer"
    lx_link.write_text("target", encoding="utf-8")

    target_dir = files_dir / "backend" / "target" / "classes"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "App.class").write_bytes(b"\xca\xfe\xba\xbe\x00\x00")

    # Simulate container-generated .env and binary file outside excluded dirs
    (files_dir / ".env").write_text("API_KEY=sk-secretvalue1234567890\n", encoding="utf-8")
    (files_dir / "blob.dat").write_bytes(b"abc\x00def")

    # Simulate a Windows IO_REPARSE_TAG_LX_SYMLINK file at root level too
    root_lx = files_dir / "lx_symlink.py"
    root_lx.write_text("placeholder", encoding="utf-8")

    # Simulate an unreadable file that raises OSError on lstat
    unreadable = files_dir / "locked.py"
    unreadable.write_text("secret", encoding="utf-8")

    real_lstat = os.lstat
    real_stat = os.stat
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

    def fake_lstat(path, *args, **kwargs):
        p = Path(path)
        if p == lx_link or p == root_lx:
            return _make_fake_stat(stat.S_IFREG | 0o666, attrs=reparse_flag)
        if p == unreadable:
            err = OSError(22, "The file cannot be accessed by the system", str(p))
            err.winerror = 1920
            raise err
        return real_lstat(path, *args, **kwargs)

    def guard_stat(path, *args, **kwargs):
        p = Path(path)
        if p == lx_link or p == root_lx:
            raise AssertionError(f"os.stat(follow_symlinks=True) must never be called on reparse point: {p}")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)
    monkeypatch.setattr(os, "stat", guard_stat)

    files = workspace_service.read_all_files(ws)
    assert set(files.keys()) == {"app.py", "README.md"}
    assert "print('hello')" in files["app.py"]


def test_read_all_files_skips_reparse_directory_without_descending(
    client, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    headers, _ = register_and_login(client, "oserr_dir@example.com", "OS Dir")
    ws_data = _create_ws(client, headers)
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_data["id"]).first()
    files_dir = workspace_service.get_files_dir(ws.user_id, ws.id)

    link_dir = files_dir / "linked_subdir"
    link_dir.mkdir(parents=True, exist_ok=True)
    (link_dir / "inside.py").write_text("should_not_be_read = True\n", encoding="utf-8")

    real_lstat = os.lstat
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

    def fake_lstat(path, *args, **kwargs):
        if Path(path) == link_dir:
            return _make_fake_stat(stat.S_IFDIR | 0o755, attrs=reparse_flag)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)

    files = workspace_service.read_all_files(ws)
    assert "linked_subdir/inside.py" not in files
    assert "app.py" in files


def test_read_single_file_range_and_tool_guard_block_reparse_points(
    client, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    headers, _ = register_and_login(client, "oserr_single@example.com", "OS Single")
    ws_data = _create_ws(client, headers)
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_data["id"]).first()
    files_dir = workspace_service.get_files_dir(ws.user_id, ws.id)
    target = files_dir / "app.py"

    real_lstat = os.lstat
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

    def fake_lstat(path, *args, **kwargs):
        if Path(path) == target:
            return _make_fake_stat(stat.S_IFREG | 0o666, attrs=reparse_flag)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)

    assert is_symlink_or_reparse_point(target) is True

    with pytest.raises(ValidationError):
        workspace_service.read_single_file(ws, "app.py")

    with pytest.raises(Exception):
        workspace_service.read_file_range(ws, "app.py")

    tool_exec = WorkspaceToolExecutor(
        ws,
        WorkspaceOverlay(base_files={}),
        user_id=ws.user_id,
        db=db_session,
        ws_service=workspace_service,
    )
    with pytest.raises(ValidationError):
        tool_exec._validate_safe_path("app.py")


def test_sanitize_log_path_strips_storage_root(tmp_path):
    root = tmp_path / "storage" / "user1" / "workspaces" / "ws1" / "files"
    nested = root / "frontend" / "node_modules" / ".bin" / "autoprefixer"
    assert sanitize_log_path(nested, root) == "frontend/node_modules/.bin/autoprefixer"
    assert sanitize_log_path(tmp_path / "outside" / "secret.txt", root) == "secret.txt"
    assert sanitize_log_path(None, root) == "<none>"


def test_execution_interpreter_skips_windows_reparse_points(tmp_path, monkeypatch):
    exec_dir = tmp_path / "exec"
    exec_dir.mkdir()
    good = exec_dir / "out.txt"
    good.write_text("ok", encoding="utf-8")
    bad = exec_dir / "lx_link"
    bad.write_text("placeholder", encoding="utf-8")

    real_lstat = os.lstat
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

    def fake_lstat(path, *args, **kwargs):
        if Path(path) == bad:
            return _make_fake_stat(stat.S_IFREG | 0o666, attrs=reparse_flag)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)

    snap = snapshot_workspace_files(exec_dir)
    assert "out.txt" in snap
    assert "lx_link" not in snap

    arts = collect_output_files(exec_dir, {})
    assert [a["name"] for a in arts] == ["out.txt"]


def test_run_workspace_agent_bg_logs_traceback_persists_chat_error_and_emits_event(
    client, db_session, tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    headers, _ = register_and_login(client, "oserr_bg@example.com", "OS BG")
    ws_data = _create_ws(client, headers)
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_data["id"]).first()
    files_dir = workspace_service.get_files_dir(ws.user_id, ws.id)

    task = Task(
        user_id=ws.user_id,
        title="Agent test",
        description="Analyze project",
        task_type="code",
        status="pending",
        context_json={"workspace_id": ws.id, "chat_id": ws.active_chat_id, "mode": "iterative_coding_loop"},
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    fake_path = str(files_dir / "frontend" / "node_modules" / ".bin" / "autoprefixer")
    os_err = OSError(22, "The file cannot be accessed by the system", fake_path)
    os_err.winerror = 1920

    emitted = []

    async def fake_broadcast(user_id, event, payload):
        emitted.append((user_id, event, payload))

    _ACTIVE_WORKSPACE_RUNS[ws.id] = task.id
    with (
        patch("app.api.workspace.coding_agent_loop.run", new=AsyncMock(side_effect=os_err)),
        patch("app.api.workspace.task_event_bus.broadcast", side_effect=fake_broadcast),
        patch("app.api.workspace.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
        caplog.at_level(logging.ERROR, logger="ascen_engine"),
    ):
        asyncio.run(
            _run_workspace_agent_bg(
                workspace_id=ws.id,
                user_id=ws.user_id,
                task_id=task.id,
                instruction="Analyze this project",
                active_file=None,
                attached_paths=[],
                chat_id=ws.active_chat_id,
                resume=False,
            )
        )

    assert ws.id not in _ACTIVE_WORKSPACE_RUNS

    # Verify logger.exception captured traceback + diagnostic context without raw host root
    err_records = [r for r in caplog.records if "Unexpected workspace agent error" in r.getMessage()]
    assert len(err_records) == 1
    msg = err_records[0].getMessage()
    assert f"ws={ws.id[:8]}" in msg
    assert f"task={task.id[:8]}" in msg
    assert "op=coding_agent_loop" in msg
    assert "path=frontend/node_modules/.bin/autoprefixer" in msg
    assert "WinError 1920" in msg
    assert "Traceback (most recent call last):" in (err_records[0].exc_text or "")
    assert "OSError: [WinError 1920]" in (err_records[0].exc_text or "")

    # Verify Task row failed with safe message
    db_session.refresh(task)
    assert task.status == "failed"
    assert "WinError 1920" in (task.error_message or "")
    assert str(tmp_path) not in (task.error_message or "")

    # Verify chat history has persisted assistant error entry
    db_session.refresh(ws)
    last_msg = ws.conversation_history_json[-1]
    assert last_msg["role"] == "assistant"
    assert last_msg["status"] == "error"
    assert last_msg["task_id"] == task.id

    # Verify agent_error event emitted with chat_id and resumable=False (no checkpoint)
    agent_errors = [e for e in emitted if e[1] == "agent_error"]
    assert len(agent_errors) == 1
    payload = agent_errors[0][2]
    assert payload["workspace_id"] == ws.id
    assert payload["task_id"] == task.id
    assert payload["chat_id"] == ws.active_chat_id
    assert payload["resumable"] is False

    # Re-running the same failing task must not duplicate the chat error message
    hist_len_after_first = len(ws.conversation_history_json)
    with (
        patch("app.api.workspace.coding_agent_loop.run", new=AsyncMock(side_effect=os_err)),
        patch("app.api.workspace.task_event_bus.broadcast", side_effect=fake_broadcast),
        patch("app.api.workspace.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
    ):
        asyncio.run(
            _run_workspace_agent_bg(
                workspace_id=ws.id,
                user_id=ws.user_id,
                task_id=task.id,
                instruction="Analyze this project",
                active_file=None,
                attached_paths=[],
                chat_id=ws.active_chat_id,
                resume=True,
            )
        )
    db_session.refresh(ws)
    assert len(ws.conversation_history_json) == hist_len_after_first
