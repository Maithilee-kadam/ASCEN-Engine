import asyncio
from unittest.mock import AsyncMock, patch

from app.agent.coding_loop import CodingAgentLoop
from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse, ToolCall
from app.services.workspace_service import workspace_service
from tests.conftest import register_and_login


def _upload_ws(client, headers: dict, name: str = "Phase4WS") -> dict:
    files = [
        ("files", ("main.py", b"from utils import greet\n\nprint(greet('world'))\n", "text/x-python")),
        ("files", ("utils.py", b"def greet(name: str) -> str:\n    return f'hello {name}'\n", "text/x-python")),
        ("files", ("app.py", b"from fastapi import FastAPI\napp = FastAPI()\n@app.get('/health')\ndef health():\n    return {'ok': True}\n", "text/x-python")),
    ]
    data = {"paths": '["main.py","utils.py","app.py"]', "name": name}
    resp = client.post("/api/v1/workspaces/upload-folder", files=files, data=data, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _stage_two_edits(db_session, ws) -> None:
    ws.staged_changes_json = {
        "change_id": "chg_p4_test",
        "status": "pending",
        "summary": "Stage two edits",
        "edits": [
            {
                "path": "utils.py",
                "action": "update",
                "language": "python",
                "summary": "Update greet",
                "updated_content": "def greet(name: str) -> str:\n    return f'hi {name}'\n",
                "diff": "@@ -1,2 +1,2 @@\n-    return f'hello {name}'\n+    return f'hi {name}'\n",
            },
            {
                "path": "extra.py",
                "action": "create",
                "language": "python",
                "summary": "Create extra module",
                "updated_content": "VALUE = 42\n",
                "diff": "+VALUE = 42\n",
            },
            {
                "path": "main.py",
                "action": "delete",
                "language": "python",
                "summary": "Delete main.py",
                "updated_content": "",
                "diff": "-from utils import greet\n",
            },
        ],
    }
    db_session.commit()
    db_session.refresh(ws)


def test_per_file_apply_and_reject_preserve_remaining_and_undo(client, db_session):
    headers, _ = register_and_login(client, "p4_apply@example.com", "P4 Apply")
    ws_data = _upload_ws(client, headers)
    user = db_session.query(User).filter(User.email == "p4_apply@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])
    _stage_two_edits(db_session, ws)

    # Reject extra.py — should NOT create it on disk and should leave other edits pending
    rej = client.post(
        f"/api/v1/workspaces/{ws.id}/changes/reject-file",
        json={"path": "extra.py"},
        headers=headers,
    )
    assert rej.status_code == 200, rej.text
    remaining_paths = [e["path"] for e in rej.json()["workspace"]["staged_changes"]["edits"]]
    assert "extra.py" not in remaining_paths
    assert "utils.py" in remaining_paths
    assert "main.py" in remaining_paths
    assert client.get(f"/api/v1/workspaces/{ws.id}/file?path=extra.py", headers=headers).status_code == 404

    # Delete without explicit approval must fail
    bad_del = client.post(
        f"/api/v1/workspaces/{ws.id}/changes/apply-file",
        json={"path": "main.py", "approved_deletion": False, "run_verification": False},
        headers=headers,
    )
    assert bad_del.status_code == 400

    # Apply utils.py only — updates utils.py and leaves main.py delete pending
    app_one = client.post(
        f"/api/v1/workspaces/{ws.id}/changes/apply-file",
        json={"path": "utils.py", "run_verification": False},
        headers=headers,
    )
    assert app_one.status_code == 200, app_one.text
    utils_file = client.get(f"/api/v1/workspaces/{ws.id}/file?path=utils.py", headers=headers).json()
    assert "hi {name}" in utils_file["content"]
    assert app_one.json()["workspace"]["staged_changes"]["status"] == "pending"
    assert [e["path"] for e in app_one.json()["workspace"]["staged_changes"]["edits"]] == ["main.py"]

    # Undo restores utils.py cleanly
    undo_resp = client.post(f"/api/v1/workspaces/{ws.id}/changes/undo", headers=headers)
    assert undo_resp.status_code == 200, undo_resp.text
    utils_restored = client.get(f"/api/v1/workspaces/{ws.id}/file?path=utils.py", headers=headers).json()
    assert "hello {name}" in utils_restored["content"]


def test_workspace_summary_api_map_and_related_endpoints(client):
    headers, _ = register_and_login(client, "p4_nav@example.com", "P4 Nav")
    bob_headers, _ = register_and_login(client, "p4_bob@example.com", "P4 Bob")
    ws = _upload_ws(client, headers, name="NavWS")

    summary = client.get(f"/api/v1/workspaces/{ws['id']}/summary", headers=headers)
    assert summary.status_code == 200, summary.text
    assert summary.json()["file_count"] == 3

    api_map = client.get(f"/api/v1/workspaces/{ws['id']}/api-map", headers=headers)
    assert api_map.status_code == 200, api_map.text
    assert any(ep.get("path") == "/health" for ep in api_map.json().get("endpoints", []))

    related = client.get(f"/api/v1/workspaces/{ws['id']}/related?path=main.py", headers=headers)
    assert related.status_code == 200, related.text
    assert "utils.py" in related.json().get("imports", [])

    # Cross-user isolation
    assert client.get(f"/api/v1/workspaces/{ws['id']}/summary", headers=bob_headers).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws['id']}/api-map", headers=bob_headers).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws['id']}/related?path=main.py", headers=bob_headers).status_code == 404


def test_ai_action_and_last_resumable_task_id(client, db_session):
    headers, _ = register_and_login(client, "p4_ai@example.com", "P4 AI")
    ws_data = _upload_ws(client, headers, name="AiActionWS")
    user = db_session.query(User).filter(User.email == "p4_ai@example.com").first()

    # Seed a cancelled iterative_coding_loop task for this workspace
    t = Task(
        user_id=user.id,
        title="Previous run",
        description="Earlier instruction",
        task_type="code",
        status="cancelled",
        context_json={"workspace_id": ws_data["id"], "mode": "iterative_coding_loop"},
    )
    db_session.add(t)
    db_session.commit()
    db_session.refresh(t)

    usage = client.get(f"/api/v1/workspaces/{ws_data['id']}/agent/usage", headers=headers)
    assert usage.status_code == 200, usage.text
    assert usage.json()["last_resumable_task_id"] == t.id

    with patch("app.api.workspace._run_workspace_agent_bg", AsyncMock(return_value=None)):
        action_resp = client.post(
            f"/api/v1/workspaces/{ws_data['id']}/ai-action",
            json={"action": "refactor", "path": "utils.py", "selected_code": "def greet(name): return name"},
            headers=headers,
        )
    assert action_resp.status_code == 202, action_resp.text
    body = action_resp.json()
    assert body["action"] == "refactor"
    assert body["task_id"]


def test_audit_fixes_read_file_framing_and_per_file_cache_key(client, db_session):
    headers, _ = register_and_login(client, "p4_audit@example.com", "P4 Audit")
    ws_data = _upload_ws(client, headers, name="AuditWS")
    user = db_session.query(User).filter(User.email == "p4_audit@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])

    overlay = WorkspaceOverlay(base_files=workspace_service.read_all_files(ws))
    tool_exec = WorkspaceToolExecutor(ws, overlay, user_id=user.id)
    # Audit fix #7: read_file wraps untrusted file contents in <UNTRUSTED_PROJECT_FILE>
    out = asyncio.run(tool_exec.execute("read_file", {"path": "utils.py"}))
    assert out["ok"] is True
    assert '<UNTRUSTED_PROJECT_FILE path="utils.py">' in out["content"]
    assert "</UNTRUSTED_PROJECT_FILE>" in out["content"]

    # Audit fix #6: editing main.py must NOT invalidate cached read_file key for utils.py
    k_utils_before = tool_exec._canonical_call_key("read_file", {"path": "utils.py"})
    asyncio.run(tool_exec.execute("propose_edit", {"path": "main.py", "content": "x = 1\n", "summary": "edit main"}))
    k_utils_after = tool_exec._canonical_call_key("read_file", {"path": "utils.py"})
    assert k_utils_before == k_utils_after

    # Editing utils.py itself SHOULD change utils.py's cache key
    asyncio.run(tool_exec.execute("propose_edit", {"path": "utils.py", "content": "y = 2\n", "summary": "edit utils"}))
    k_utils_modified = tool_exec._canonical_call_key("read_file", {"path": "utils.py"})
    assert k_utils_modified != k_utils_before


def test_audit_fix_4_failed_verify_staged_triggers_repair_and_fix_5_resume_trace(client, db_session):
    headers, _ = register_and_login(client, "p4_loop@example.com", "P4 Loop")
    ws_data = _upload_ws(client, headers, name="LoopWS")
    user = db_session.query(User).filter(User.email == "p4_loop@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_data["id"])

    # Create a cancelled task with prior tool_trace (Audit fix #5)
    existing_task = Task(
        user_id=user.id,
        title="Resumed task",
        description="Fix utils.py syntax",
        task_type="code",
        status="cancelled",
        context_json={"workspace_id": ws.id, "mode": "iterative_coding_loop"},
        checkpoint_json={
            "original_request": "Fix utils.py syntax",
            "turns_used": 1,
            "plan": [{"key": "s1", "title": "Fix utils", "description": "Repair syntax", "files": ["utils.py"], "depends_on": [], "status": "pending"}],
            "tool_trace": [{"tool": "read_file", "ok": True, "summary": "read_file(utils.py) -> ok"}],
        },
    )
    db_session.add(existing_task)
    db_session.commit()
    db_session.refresh(existing_task)

    captured_prompts: list[str] = []

    class FakeTracker:
        def get_task_token_totals(self, db, *, user_id, task_id):
            return {"tokens_in": 40, "tokens_out": 40, "tokens_thinking": 0, "tokens_cached": 0, "total_tokens": 80, "turn_count": 4}

        def get_user_daily_tokens(self, db, *, user_id):
            return 80

    class FakeRouter:
        def __init__(self):
            self.step = 0
            self.tracker = FakeTracker()

        async def route_with_tools(self, db, **kwargs):
            msgs = kwargs.get("messages") or []
            for m in msgs:
                if m.role == "user" and m.content:
                    captured_prompts.append(m.content)
            self.step += 1
            if self.step == 1:
                # Write broken Python file so verify_staged fails
                return ProviderChatResponse(
                    content="",
                    provider="gemini",
                    model_id="mock-model",
                    tokens_in=10,
                    tokens_out=10,
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="propose_edit",
                            arguments={"path": "utils.py", "content": "def broken(:\n", "summary": "Broken edit"},
                        )
                    ],
                )
            if self.step == 2:
                return ProviderChatResponse(
                    content="",
                    provider="gemini",
                    model_id="mock-model",
                    tokens_in=10,
                    tokens_out=10,
                    tool_calls=[ToolCall(id="c2", name="verify_staged", arguments={})],
                )
            if self.step == 3:
                # Reply without editing while overlay.last_verification is already FAILED -> triggers repair!
                return ProviderChatResponse(
                    content="I ran verification.",
                    provider="gemini",
                    model_id="mock-model",
                    tokens_in=10,
                    tokens_out=10,
                )
            if self.step == 4:
                # Repair turn fixes the syntax error
                return ProviderChatResponse(
                    content="",
                    provider="gemini",
                    model_id="mock-model",
                    tokens_in=10,
                    tokens_out=10,
                    tool_calls=[
                        ToolCall(
                            id="c3",
                            name="propose_edit",
                            arguments={"path": "utils.py", "content": "def greet(name: str) -> str:\n    return f'fixed {name}'\n", "summary": "Fix syntax"},
                        )
                    ],
                )
            return ProviderChatResponse(
                content="All fixed and verified.",
                provider="gemini",
                model_id="mock-model",
                tokens_in=10,
                tokens_out=10,
            )

        async def route_chat(self, **kwargs):
            return ProviderChatResponse(content="ok", provider="gemini", model_id="mock-model", tokens_in=5, tokens_out=5)

    loop = CodingAgentLoop(router=FakeRouter())
    res = asyncio.run(
        loop.run(
            db_session,
            ws=ws,
            user_id=user.id,
            instruction="Fix utils.py syntax",
            existing_task=existing_task,
        )
    )
    assert res["status"] == "staged"
    # Audit fix #5: PRIOR TOOL TRACE injected on resume
    assert any("PRIOR TOOL TRACE" in p and "read_file" in p for p in captured_prompts)
    # Audit fix #4: repair turn was actually triggered after failed verify_staged
    assert res["repair_attempts"] >= 1
    assert any("fixed {name}" in (e.get("updated_content") or "") for e in (ws.staged_changes_json or {}).get("edits", []))
