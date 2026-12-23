from app.agent.coding_loop import _compact_tool_summary
from app.database.models import Task, User
from tests.conftest import register_and_login


def _create_ws(client, headers: dict, name: str = "IdeUpgradeWS") -> dict:
    files = [
        ("files", ("app.py", b"def login_user(name):\n    return f'hi {name}'\n", "text/x-python")),
        ("files", ("notes.md", b"# Project Notes\nSECRET_KEY=AIzaSy1234567890ABCDEFGHIJKLMN\n", "text/markdown")),
    ]
    data = {"paths": '["app.py","notes.md"]', "name": name}
    resp = client.post("/api/v1/workspaces/upload-folder", files=files, data=data, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_global_code_search_glob_redaction_and_isolation(client):
    alice_headers, _ = register_and_login(client, "ide_alice@example.com", "Alice")
    bob_headers, _ = register_and_login(client, "ide_bob@example.com", "Bob")
    ws = _create_ws(client, alice_headers)

    res = client.get(f"/api/v1/workspaces/{ws['id']}/search?q=login_user", headers=alice_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["count"] == 1
    assert body["matches"][0]["path"] == "app.py"
    assert body["matches"][0]["line"] == 1

    # Glob filter narrows results
    empty = client.get(f"/api/v1/workspaces/{ws['id']}/search?q=login_user&glob=*.md", headers=alice_headers)
    assert empty.status_code == 200 and empty.json()["count"] == 0

    # Secret redaction enforced in search snippets
    sec = client.get(f"/api/v1/workspaces/{ws['id']}/search?q=SECRET_KEY", headers=alice_headers)
    assert sec.status_code == 200
    assert "AIzaSy" not in sec.text

    # Cross-user isolation
    assert client.get(f"/api/v1/workspaces/{ws['id']}/search?q=login_user", headers=bob_headers).status_code == 404


def test_upload_additional_files_blocks_silent_overwrite_and_unsafe_paths(client):
    alice_headers, _ = register_and_login(client, "ide_up@example.com", "Alice Up")
    bob_headers, _ = register_and_login(client, "ide_up_bob@example.com", "Bob Up")
    ws = _create_ws(client, alice_headers)

    # Attempt adding new valid file + existing file (no overwrite) + .env + path traversal
    up = client.post(
        f"/api/v1/workspaces/{ws['id']}/files/upload",
        files=[
            ("files", ("utils.py", b"def helper():\n    return 99\n", "text/x-python")),
            ("files", ("app.py", b"OVERWRITTEN\n", "text/x-python")),
            ("files", (".env", b"API_KEY=secret\n", "text/plain")),
            ("files", ("escape.py", b"bad\n", "text/x-python")),
        ],
        data={"paths": '["utils.py","app.py",".env","../escape.py"]', "overwrite": "false"},
        headers=alice_headers,
    )
    assert up.status_code == 200, up.text
    out = up.json()
    assert out["added"] == ["utils.py"]
    skipped_paths = {s["path"] for s in out["skipped"]}
    assert "app.py" in skipped_paths
    assert ".env" in skipped_paths
    assert "../escape.py" in skipped_paths

    # Existing app.py was NOT silently overwritten
    app_f = client.get(f"/api/v1/workspaces/{ws['id']}/file?path=app.py", headers=alice_headers).json()
    assert "OVERWRITTEN" not in app_f["content"]
    assert "login_user" in app_f["content"]

    # Newly added utils.py is immediately indexed and searchable
    srch = client.get(f"/api/v1/workspaces/{ws['id']}/search?q=helper", headers=alice_headers)
    assert srch.status_code == 200 and srch.json()["count"] == 1

    # Cross-user isolation
    assert client.post(
        f"/api/v1/workspaces/{ws['id']}/files/upload",
        files=[("files", ("x.py", b"x=1", "text/x-python"))],
        data={"paths": '["x.py"]'},
        headers=bob_headers,
    ).status_code == 404


def test_manual_save_expected_hash_prevents_silent_overwrite(client):
    headers, _ = register_and_login(client, "ide_hash@example.com", "Hash User")
    ws = _create_ws(client, headers)

    f1 = client.get(f"/api/v1/workspaces/{ws['id']}/file?path=app.py", headers=headers).json()
    old_hash = f1["file_hash"]
    assert old_hash

    # Save with matching hash succeeds and updates hash
    ok = client.put(
        f"/api/v1/workspaces/{ws['id']}/file",
        json={"path": "app.py", "content": "def login_user(name):\n    return name\n", "expected_hash": old_hash},
        headers=headers,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["file_hash"] != old_hash

    # Saving again with stale hash returns 409 Conflict and preserves latest content
    conflict = client.put(
        f"/api/v1/workspaces/{ws['id']}/file",
        json={"path": "app.py", "content": "STALE WRITE\n", "expected_hash": old_hash},
        headers=headers,
    )
    assert conflict.status_code == 409
    latest = client.get(f"/api/v1/workspaces/{ws['id']}/file?path=app.py", headers=headers).json()
    assert "STALE WRITE" not in latest["content"]


def test_agent_runs_history_chat_clear_and_run_command_trace_summary(client, db_session):
    alice_headers, _ = register_and_login(client, "ide_runs@example.com", "Runs Alice")
    bob_headers, _ = register_and_login(client, "ide_runs_bob@example.com", "Runs Bob")
    ws = _create_ws(client, alice_headers)
    alice = db_session.query(User).filter(User.email == "ide_runs@example.com").first()

    t = Task(
        user_id=alice.id,
        title="Refactor auth",
        description="Improve login_user validation",
        task_type="code",
        status="cancelled",
        context_json={"workspace_id": ws["id"], "mode": "iterative_coding_loop"},
    )
    db_session.add(t)
    db_session.commit()
    db_session.refresh(t)

    runs = client.get(f"/api/v1/workspaces/{ws['id']}/agent/runs", headers=alice_headers)
    assert runs.status_code == 200, runs.text
    items = runs.json()["runs"]
    assert len(items) == 1
    assert items[0]["id"] == t.id
    assert items[0]["resumable"] is True

    # Clear chat thread keeps files and past Task runs intact
    cleared = client.post(f"/api/v1/workspaces/{ws['id']}/chat/clear", headers=alice_headers)
    assert cleared.status_code == 200, cleared.text
    assert len(cleared.json()["conversation_history"]) == 1
    assert len(cleared.json()["files"]) == 2
    assert len(client.get(f"/api/v1/workspaces/{ws['id']}/agent/runs", headers=alice_headers).json()["runs"]) == 1

    # Cross-user isolation
    assert client.get(f"/api/v1/workspaces/{ws['id']}/agent/runs", headers=bob_headers).status_code == 404
    assert client.post(f"/api/v1/workspaces/{ws['id']}/chat/clear", headers=bob_headers).status_code == 404

    # Tool trace wording for run_command never claims execution occurred
    summary = _compact_tool_summary("run_command", {"command": "pytest -q"}, {"ok": True, "executed": False})
    assert "Approval required" in summary and "not executed" in summary


def test_coding_loop_preserves_multi_turn_history_and_emits_first_changed_path(client, db_session):
    import asyncio
    from unittest.mock import AsyncMock, patch
    from app.agent.coding_loop import CodingAgentLoop
    from app.integrations.base import ProviderChatResponse, ToolCall
    from app.services.workspace_service import workspace_service

    headers, _ = register_and_login(client, "ide_hist@example.com", "Hist User")
    ws_data = _create_ws(client, headers)
    user = db_session.query(User).filter(User.email == "ide_hist@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])
    ws.conversation_history_json = [
        {"role": "user", "content": "Add login endpoint", "changed_files": [], "status": "sent"},
        {"role": "assistant", "content": "Staged POST /login in app.py.", "changed_files": ["app.py"], "status": "staged"},
    ]
    db_session.commit()
    db_session.refresh(ws)

    captured_prompts = []
    emitted = []

    class FakeTracker:
        def get_task_token_totals(self, db, *, user_id, task_id):
            return {"tokens_in": 10, "tokens_out": 10, "tokens_thinking": 0, "tokens_cached": 0, "total_tokens": 20, "turn_count": 1}
        def get_user_daily_tokens(self, db, *, user_id):
            return 20

    class FakeRouter:
        def __init__(self):
            self.step = 0
            self.tracker = FakeTracker()
        async def route_with_tools(self, db, **kwargs):
            for m in kwargs.get("messages") or []:
                if m.role == "user":
                    captured_prompts.append(m.content)
            self.step += 1
            if self.step == 1:
                return ProviderChatResponse(
                    content="",
                    provider="gemini",
                    model_id="mock",
                    tokens_in=5,
                    tokens_out=5,
                    tool_calls=[ToolCall(id="c1", name="propose_edit", arguments={"path": "app.py", "content": "def login_user(n):\n    return n\n", "summary": "Add rate limit"})],
                )
            return ProviderChatResponse(content="Done adding rate limit.", provider="gemini", model_id="mock", tokens_in=5, tokens_out=5)

    async def _capture_emit(uid, event, payload):
        emitted.append((event, payload))

    loop = CodingAgentLoop(router=FakeRouter())
    with patch("app.agent.coding_loop.task_event_bus.broadcast", side_effect=_capture_emit):
        res = asyncio.run(loop.run(db_session, ws=ws, user_id=user.id, instruction="Now add rate limiting to login"))

    assert res["status"] == "staged"
    assert any("RECENT CONVERSATION CONTEXT" in p and "Add login endpoint" in p for p in captured_prompts)
    completed_events = [p for ev, p in emitted if ev == "agent_completed"]
    assert completed_events and completed_events[-1].get("first_changed_path") == "app.py"


def test_route_with_tools_propagates_tools_not_supported_for_fallback(db_session):
    import asyncio
    import pytest
    from app.core.exceptions import ProviderError
    from app.integrations.base import ChatMessage
    from app.integrations.registry import provider_registry
    from app.router.omni_router import OmniRouter

    class NoToolsProv:
        name = "gemini"
        supports_tools = True
        def is_configured(self):
            return True
        async def generate_with_tools(self, **kwargs):
            raise ProviderError(
                message="No tool support",
                status_code=501,
                error_code="tools_not_supported",
                internal_detail="mock unsupported",
                retryable=False,
            )

    orig = provider_registry.get("gemini")
    orig_or = provider_registry.get("openrouter")
    class UnconfProv:
        name = "openrouter"
        supports_tools = False
        def is_configured(self):
            return False
    provider_registry.register(NoToolsProv())
    provider_registry.register(UnconfProv())
    try:
        router = OmniRouter()
        with pytest.raises(ProviderError) as exc_info:
            asyncio.run(
                router.route_with_tools(
                    db_session,
                    messages=[ChatMessage(role="user", content="hi")],
                    tools=[],
                    capability="code",
                    user_id=None,
                )
            )
        assert exc_info.value.error_code == "tools_not_supported"
    finally:
        if orig:
            provider_registry.register(orig)
        if orig_or:
            provider_registry.register(orig_or)
