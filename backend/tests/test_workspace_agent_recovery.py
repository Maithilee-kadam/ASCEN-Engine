import asyncio
import io
import logging
import os
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.coding_loop import (
    CodingAgentLoop,
    _deserialize_messages,
    _serialize_messages,
)
from app.api import workspace as ws_api
from app.core.logging import SecretRedactingFormatter, SecretRedactionFilter, redact_secrets
from app.database.models import Task, User
from app.integrations.base import ChatMessage, ProviderChatResponse, ToolCall, ToolResult
from app.services.workspace_service import workspace_service
from tests.conftest import register_and_login


def _upload_demo_ws(client, headers, name="RecoveryWS"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/app.py", "def add(a, b):\n    return a + b\n")
        zf.writestr("demo/README.md", "# Demo\n")
    buf.seek(0)
    resp = client.post(
        "/api/v1/workspaces/upload-zip",
        headers=headers,
        data={"name": name},
        files={"file": ("demo.zip", buf, "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_read_all_files_skips_excluded_dirs_and_inaccessible_reparse_points(client, db_session, monkeypatch):
    headers, _ = register_and_login(client, "reparse@example.com", "Reparse User")
    ws_data = _upload_demo_ws(client, headers, name="ReparseWS")
    user = db_session.query(User).filter(User.email == "reparse@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])

    files_dir = workspace_service.get_files_dir(ws.user_id, ws.id)
    # Create excluded dirs (like Docker node_modules and Maven target)
    nm_bin = files_dir / "frontend" / "node_modules" / ".bin"
    nm_bin.mkdir(parents=True, exist_ok=True)
    bad_file = nm_bin / "autoprefixer"
    bad_file.write_text("stub", encoding="utf-8")

    target_dir = files_dir / "backend" / "target"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "App.class").write_text("bin", encoding="utf-8")

    # Create an inaccessible file outside node_modules simulating WinError 1920 LX symlink
    lx_link = files_dir / "broken_lx_link"
    lx_link.write_text("link", encoding="utf-8")

    real_lstat = os.lstat

    def fake_lstat(path, *args, **kwargs):
        if Path(path) == lx_link:
            err = OSError(22, "The file cannot be accessed by the system")
            err.winerror = 1920
            raise err
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)

    all_files = workspace_service.read_all_files(ws)
    assert "app.py" in all_files
    assert "README.md" in all_files
    assert not any("node_modules" in p for p in all_files)
    assert not any(p.startswith("backend/target") for p in all_files)
    assert "broken_lx_link" not in all_files

    det_files, _ = workspace_service.read_files_for_detection(ws)
    assert "app.py" in det_files
    assert "broken_lx_link" not in det_files


def test_secret_redaction_filter_redacts_tracebacks():
    redactor = SecretRedactionFilter()
    formatter = SecretRedactingFormatter()
    secret_key = "AIzaSyFakeSecretKeyValue1234567890"
    bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature123"
    host_path = r"C:\Users\Alice\AppData\Local\Temp\secret_ws\files\app.py"
    try:
        raise RuntimeError(
            f"Failed calling key={secret_key} auth={bearer} "
            f"GEMINI_PASSWORD=supersecretpw path={host_path}"
        )
    except RuntimeError:
        import sys

        original_exc_info = sys.exc_info()
        record = logging.LogRecord(
            name="ascen_engine",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Agent boom",
            args=(),
            exc_info=original_exc_info,
        )
        assert redactor.filter(record) is True
        assert record.exc_info == original_exc_info
        assert record.exc_text is None

        formatted = formatter.format(record)
        assert "Traceback (most recent call last):" in formatted
        assert "RuntimeError: Failed calling" in formatted
        assert secret_key not in formatted
        assert "signature123" not in formatted
        assert "supersecretpw" not in formatted
        assert r"C:\Users\Alice" not in formatted
        assert "[REDACTED_KEY]" in formatted
        assert "[REDACTED]" in formatted
        assert "<USER_HOME>" in formatted


def test_checkpoint_message_serialization_preserves_gemini_thought_signatures_and_redacts_secrets():
    sig = "CiQBAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4f"
    raw_parts = [
        {"thought": True, "text": "Inspecting project"},
        {
            "functionCall": {"name": "read_file", "args": {"path": "app.py", "token": "sk-proj-secretvalue1234567890"}},
            "thoughtSignature": sig,
        },
    ]
    msgs = [
        ChatMessage(role="system", content="System prompt"),
        ChatMessage(role="user", content="Analyze with key=AIzaFakeKey12345678901234567"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="read_file",
                    arguments={"path": "app.py", "note": "sk-secret123456789012345"},
                    thought_signature=sig,
                    raw_provider="gemini",
                    raw_model_id="gemini-3.1-flash-lite",
                )
            ],
            provider_metadata={
                "provider": "gemini",
                "model_id": "gemini-3.1-flash-lite",
                "raw_parts": raw_parts,
                "thought_signatures": [sig],
            },
        ),
        ChatMessage(
            role="tool",
            content="",
            tool_results=[
                ToolResult(
                    call_id="call_1",
                    name="read_file",
                    content={"ok": True, "content": "def add(a, b): return a + b"},
                )
            ],
        ),
        # Trailing unmatched assistant tool_call should be dropped on restore
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="call_orphan", name="list_files", arguments={})],
        ),
    ]

    ser = _serialize_messages(msgs)
    dumped = str(ser)
    assert "AIzaFakeKey12345678901234567" not in dumped
    assert "sk-secret123456789012345" not in dumped
    assert "sk-proj-secretvalue1234567890" not in dumped
    assert sig in dumped

    restored = _deserialize_messages(ser)
    assert len(restored) == 4  # orphan trailing tool_call removed
    assert restored[2].tool_calls[0].thought_signature == sig
    assert restored[2].tool_calls[0].raw_provider == "gemini"
    assert restored[2].tool_calls[0].raw_model_id == "gemini-3.1-flash-lite"
    assert restored[2].provider_metadata["raw_parts"][1]["thoughtSignature"] == sig
    assert restored[3].tool_results[0].name == "read_file"

    # Malformed checkpoint data gracefully returns []
    assert _deserialize_messages("corrupt") == []
    assert _deserialize_messages([{"role": "invalid"}]) == []
    assert _deserialize_messages([{"role": "system", "content": "only one"}]) == []


def test_interrupted_execution_logs_redacted_traceback_and_emits_safe_error(client, db_session, monkeypatch, caplog):
    headers, _ = register_and_login(client, "errlog@example.com", "ErrLog User")
    ws_data = _upload_demo_ws(client, headers, name="ErrLogWS")
    user = db_session.query(User).filter(User.email == "errlog@example.com").first()

    task = Task(
        user_id=user.id,
        title="Agent: ErrLogWS",
        description="Analyze project",
        task_type="code",
        status="pending",
        context_json={
            "workspace_id": ws_data["id"],
            "chat_id": ws_data["active_chat_id"],
            "mode": "iterative_coding_loop",
        },
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    secret_val = "sk-live-supersecret1234567890"
    emitted: list[tuple[str, dict]] = []

    async def fake_broadcast(uid, event, payload):
        emitted.append((event, payload))

    async def boom_run(*args, **kwargs):
        err = OSError(22, f"The file cannot be accessed by the system ({secret_val})")
        err.winerror = 1920
        raise err

    ws_api._ACTIVE_WORKSPACE_RUNS[ws_data["id"]] = task.id
    with patch("app.api.workspace.coding_agent_loop.run", side_effect=boom_run), \
         patch("app.api.workspace.task_event_bus.broadcast", side_effect=fake_broadcast), \
         patch("app.api.workspace.SessionLocal", return_value=db_session), \
         patch.object(db_session, "close", lambda: None), \
         caplog.at_level(logging.ERROR, logger="ascen_engine"):
        asyncio.run(
            ws_api._run_workspace_agent_bg(
                workspace_id=ws_data["id"],
                user_id=user.id,
                task_id=task.id,
                instruction="Analyze project",
                active_file=None,
                attached_paths=[],
                chat_id=ws_data["active_chat_id"],
            )
        )

    assert ws_data["id"] not in ws_api._ACTIVE_WORKSPACE_RUNS
    db_session.refresh(task)
    assert task.status == "failed"
    assert "OSError" in task.error_message
    assert "WinError 1920" in task.error_message
    assert secret_val not in task.error_message

    assert any(
        "Traceback" in f"{rec.message}\n{rec.exc_text or ''}"
        and "OSError" in f"{rec.message}\n{rec.exc_text or ''}"
        for rec in caplog.records
    )
    assert all(secret_val not in f"{rec.message}\n{rec.exc_text or ''}" for rec in caplog.records)

    err_events = [p for ev, p in emitted if ev == "agent_error"]
    assert len(err_events) == 1
    assert err_events[0]["message"] == task.error_message
    assert err_events[0]["resumable"] is False
    assert err_events[0]["chat_id"] == ws_data["active_chat_id"]


def test_checkpoint_recovery_resumes_same_task_with_thought_signatures(client, db_session):
    headers, _ = register_and_login(client, "chk_rec@example.com", "Checkpoint User")
    ws_data = _upload_demo_ws(client, headers, name="CheckpointWS")
    user = db_session.query(User).filter(User.email == "chk_rec@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])

    sig = "TEST_THOUGHT_SIG_XYZ123"
    seen_calls: list[dict] = []

    class FakeTracker:
        def get_task_token_totals(self, db, *, user_id, task_id):
            return {"tokens_in": 20, "tokens_out": 20, "tokens_thinking": 0, "tokens_cached": 0, "total_tokens": 40, "turn_count": 1}

        def get_user_daily_tokens(self, db, *, user_id):
            return 40

    class InterruptThenResumeRouter:
        def __init__(self):
            self.tracker = FakeTracker()
            self.attempt = 0

        async def route_with_tools(self, db, **kwargs):
            self.attempt += 1
            seen_calls.append({
                "attempt": self.attempt,
                "messages": list(kwargs.get("messages") or []),
                "preferred_provider": kwargs.get("preferred_provider"),
                "preferred_model_id": kwargs.get("preferred_model_id"),
            })
            if self.attempt == 1:
                return ProviderChatResponse(
                    content="",
                    provider="gemini",
                    model_id="gemini-3.1-flash-lite",
                    tokens_in=10,
                    tokens_out=10,
                    tool_calls=[
                        ToolCall(
                            id="tc1",
                            name="read_file",
                            arguments={"path": "app.py"},
                            thought_signature=sig,
                            raw_provider="gemini",
                            raw_model_id="gemini-3.1-flash-lite",
                        )
                    ],
                    provider_metadata={
                        "provider": "gemini",
                        "model_id": "gemini-3.1-flash-lite",
                        "raw_parts": [
                            {"functionCall": {"name": "read_file", "args": {"path": "app.py"}}, "thoughtSignature": sig}
                        ],
                        "thought_signatures": [sig],
                    },
                )
            if self.attempt == 2:
                raise RuntimeError("Transient boom mid-run")
            return ProviderChatResponse(
                content="Project contains add(a, b) in app.py.",
                provider="gemini",
                model_id="gemini-3.1-flash-lite",
                tokens_in=15,
                tokens_out=15,
            )

    loop = CodingAgentLoop(router=InterruptThenResumeRouter())
    with patch("app.agent.coding_loop.task_event_bus.broadcast", new=AsyncMock()):
        with pytest.raises(RuntimeError, match="Transient boom mid-run"):
            asyncio.run(
                loop.run(
                    db_session,
                    ws=ws,
                    user_id=user.id,
                    instruction="Analyze the project without editing.",
                    chat_id=ws.active_chat_id,
                )
            )

    tasks = db_session.query(Task).filter(Task.user_id == user.id).all()
    assert len(tasks) == 1
    task = tasks[0]
    cp = task.checkpoint_json or {}
    assert cp.get("turns_used") == 1
    assert cp.get("active_provider") == "gemini"
    assert cp.get("active_model_id") == "gemini-3.1-flash-lite"
    assert len(cp.get("serialized_messages") or []) == 4

    user_msgs_before = [m for m in (ws.conversation_history_json or []) if m.get("role") == "user"]
    assert len(user_msgs_before) == 1

    # Resume existing task (simulating failed recovery retry)
    task.status = "failed"
    db_session.commit()

    with patch("app.agent.coding_loop.task_event_bus.broadcast", new=AsyncMock()):
        res = asyncio.run(
            loop.run(
                db_session,
                ws=ws,
                user_id=user.id,
                instruction="Analyze the project without editing.",
                existing_task=task,
                chat_id=ws.active_chat_id,
            )
        )

    assert res["status"] == "completed"
    assert res["task_id"] == task.id
    # No duplicate task or duplicate user message created
    assert db_session.query(Task).filter(Task.user_id == user.id).count() == 1
    db_session.refresh(ws)
    user_msgs_after = [m for m in (ws.conversation_history_json or []) if m.get("role") == "user"]
    assert len(user_msgs_after) == 1

    # Resume call received exact restored Gemini tool-call history + thought signature
    resumed_call = seen_calls[-1]
    assert resumed_call["preferred_provider"] == "gemini"
    assert resumed_call["preferred_model_id"] == "gemini-3.1-flash-lite"
    resumed_msgs = resumed_call["messages"]
    assert any(
        m.role == "assistant" and m.tool_calls and m.tool_calls[0].thought_signature == sig
        for m in resumed_msgs
    )
    assert any(m.role == "tool" and m.tool_results and m.tool_results[0].name == "read_file" for m in resumed_msgs)


def test_repeated_resume_and_invalid_status_guards(client, db_session, monkeypatch):
    headers, _ = register_and_login(client, "rep_res@example.com", "Repeat User")
    ws_data = _upload_demo_ws(client, headers, name="RepeatWS")
    ws_id = ws_data["id"]

    async def noop_bg(**_kwargs):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(ws_api, "_run_workspace_agent_bg", noop_bg)
    ws_api._ACTIVE_WORKSPACE_RUNS.clear()
    try:
        r_run = client.post(
            f"/api/v1/workspaces/{ws_id}/agent/run",
            headers=headers,
            json={"instruction": "Analyze project"},
        )
        assert r_run.status_code == 202
        task_id = r_run.json()["task_id"]

        # Duplicate run while active is rejected (409) and creates no duplicate task
        r_dup = client.post(
            f"/api/v1/workspaces/{ws_id}/agent/run",
            headers=headers,
            json={"instruction": "Analyze project"},
        )
        assert r_dup.status_code == 409
        user = db_session.query(User).filter(User.email == "rep_res@example.com").first()
        assert db_session.query(Task).filter(Task.user_id == user.id).count() == 1

        # Simulate failure -> first Resume succeeds, repeated Resume while active returns 409
        task = db_session.query(Task).filter(Task.id == task_id).first()
        task.status = "failed"
        db_session.commit()
        ws_api._ACTIVE_WORKSPACE_RUNS.pop(ws_id, None)

        r1 = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume", headers=headers)
        assert r1.status_code == 202
        assert r1.json()["task_id"] == task_id

        r2 = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume", headers=headers)
        assert r2.status_code == 409

        # Failed recovery -> Resume again continues same task
        ws_api._ACTIVE_WORKSPACE_RUNS.pop(ws_id, None)
        task.status = "failed"
        db_session.commit()
        r3 = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume", headers=headers)
        assert r3.status_code == 202
        assert r3.json()["task_id"] == task_id
        assert db_session.query(Task).filter(Task.user_id == user.id).count() == 1

        # Completed task cannot be resumed (409)
        ws_api._ACTIVE_WORKSPACE_RUNS.pop(ws_id, None)
        task.status = "completed"
        db_session.commit()
        r_done = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume", headers=headers)
        assert r_done.status_code == 409

        # Non-iterative-coding-loop task cannot be resumed (400)
        other_task = Task(
            user_id=user.id,
            title="Other task",
            description="x",
            task_type="general",
            status="failed",
            context_json={"workspace_id": ws_id, "mode": "other"},
        )
        db_session.add(other_task)
        db_session.commit()
        r_other = client.post(f"/api/v1/workspaces/{ws_id}/agent/{other_task.id}/resume", headers=headers)
        assert r_other.status_code == 400
    finally:
        ws_api._ACTIVE_WORKSPACE_RUNS.clear()


def test_gemini_converts_unsigned_foreign_tool_history_to_text():
    from app.integrations.gemini import GeminiProvider

    msgs = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="Analyze project"),
        ChatMessage(
            role="assistant",
            content="Checking files.",
            tool_calls=[
                ToolCall(
                    id="or_1",
                    name="read_file",
                    arguments={"path": "app.py"},
                    thought_signature=None,
                    raw_provider="openrouter",
                    raw_model_id="openrouter/free",
                )
            ],
            provider_metadata={"provider": "openrouter", "model_id": "openrouter/free"},
        ),
        ChatMessage(
            role="tool",
            content="",
            tool_results=[ToolResult(call_id="or_1", name="read_file", content={"ok": True, "content": "print(1)"})],
        ),
    ]
    _, contents = GeminiProvider()._build_tool_contents(msgs, model_id="gemini-3.1-flash-lite")
    assert all("functionCall" not in p and "functionResponse" not in p for c in contents for p in c["parts"])
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    assert "Prior tool call: read_file" in contents[1]["parts"][0]["text"]
    assert "Prior tool result read_file" in contents[2]["parts"][0]["text"]


def test_workspace_tool_schemas_have_items_on_all_arrays():
    from app.agent.workspace_tools import WORKSPACE_TOOL_DEFINITIONS

    def _check(schema: dict, path: str) -> None:
        if schema.get("type") == "array":
            assert isinstance(schema.get("items"), dict), f"Missing 'items' at {path}"
            _check(schema["items"], f"{path}.items")
        for prop_name, prop_schema in (schema.get("properties") or {}).items():
            if isinstance(prop_schema, dict):
                _check(prop_schema, f"{path}.{prop_name}")

    for td in WORKSPACE_TOOL_DEFINITIONS:
        _check(td.parameters, td.name)


def test_failed_provider_attempts_do_not_burn_turns_and_max_turns_fails_honestly(client, db_session):
    from app.core.exceptions import AllProvidersFailedError, AscenException

    headers, _ = register_and_login(client, "turns@example.com", "Turns User")
    ws_data = _upload_demo_ws(client, headers, name="TurnsWS")
    user = db_session.query(User).filter(User.email == "turns@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])

    class AlwaysFailRouter:
        async def route_with_tools(self, *args, **kwargs):
            raise AllProvidersFailedError(internal_detail="boom")

    loop = CodingAgentLoop(router=AlwaysFailRouter())
    with patch("app.agent.coding_loop.task_event_bus.broadcast", new=AsyncMock()):
        with pytest.raises(AllProvidersFailedError):
            asyncio.run(
                loop.run(
                    db_session,
                    ws=ws,
                    user_id=user.id,
                    instruction="Analyze project",
                    chat_id=ws.active_chat_id,
                    max_turns_override=2,
                )
            )
    task = db_session.query(Task).filter(Task.user_id == user.id).first()
    assert task.status == "failed"
    assert (task.checkpoint_json or {}).get("turns_used") == 0

    # If a task is already at max_turns with no summary/edits, resuming fails honestly instead of completing
    cp = dict(task.checkpoint_json or {})
    cp["turns_used"] = 2
    task.checkpoint_json = cp
    db_session.commit()

    with patch("app.agent.coding_loop.task_event_bus.broadcast", new=AsyncMock()):
        with pytest.raises(AscenException) as exc_info:
            asyncio.run(
                loop.run(
                    db_session,
                    ws=ws,
                    user_id=user.id,
                    instruction="Analyze project",
                    existing_task=task,
                    chat_id=ws.active_chat_id,
                    max_turns_override=2,
                )
            )
    assert exc_info.value.error_code == "max_turns_exceeded"
    db_session.refresh(task)
    assert task.status == "failed"


def test_last_resumable_task_id_clears_after_newer_completed_task(client, db_session):
    from datetime import datetime, timedelta, timezone

    headers, _ = register_and_login(client, "resumable_clear@example.com", "Resumable User")
    ws_data = _upload_demo_ws(client, headers, name="ResumableClearWS")
    user = db_session.query(User).filter(User.email == "resumable_clear@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])
    now = datetime.now(timezone.utc)
    older_failed = Task(
        user_id=user.id,
        title="Older failed",
        description="old",
        task_type="code",
        status="failed",
        context_json={"workspace_id": ws.id, "mode": "iterative_coding_loop"},
        checkpoint_json={"turns_used": 1},
        updated_at=now - timedelta(minutes=10),
    )
    newer_completed = Task(
        user_id=user.id,
        title="Newer completed",
        description="new",
        task_type="code",
        status="completed",
        context_json={"workspace_id": ws.id, "mode": "iterative_coding_loop"},
        updated_at=now,
    )
    db_session.add_all([older_failed, newer_completed])
    db_session.commit()

    usage = client.get(f"/api/v1/workspaces/{ws.id}/agent/usage", headers=headers)
    assert usage.status_code == 200, usage.text
    assert usage.json()["last_resumable_task_id"] is None
