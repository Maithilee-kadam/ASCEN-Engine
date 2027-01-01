"""Tests for Code Workspace Chat History persistence, switching, search, rename, delete, and staged-change isolation."""

import asyncio
from unittest.mock import AsyncMock, patch

from app.agent.coding_loop import CodingAgentLoop
from app.database.models import CodeWorkspace, User
from app.integrations.base import ProviderChatResponse, ToolCall
from app.services.workspace_service import workspace_service
from tests.conftest import register_and_login


def _upload_ws(client, headers: dict, name: str = "ChatHistoryWS") -> dict:
    files = [
        ("files", ("main.py", b"def run():\n    return 'v1'\n", "text/x-python")),
        ("files", ("helper.py", b"VALUE = 1\n", "text/x-python")),
    ]
    data = {"paths": '["main.py","helper.py"]', "name": name}
    resp = client.post("/api/v1/workspaces/upload-folder", files=files, data=data, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_workspace_chat_history_crud_and_isolation(client, db_session):
    headers, _ = register_and_login(client, "chathist@example.com")
    ws_data = _upload_ws(client, headers)
    ws_id = ws_data["id"]
    first_chat_id = ws_data["active_chat_id"]
    assert first_chat_id

    # Initial chat exists in list
    chats_resp = client.get(f"/api/v1/workspaces/{ws_id}/chats", headers=headers)
    assert chats_resp.status_code == 200
    assert len(chats_resp.json()) == 1
    assert chats_resp.json()[0]["id"] == first_chat_id

    # Stage changes and add a message with attachments in chat 1
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    ws.conversation_history_json = [
        *ws.conversation_history_json,
        {
            "role": "user",
            "content": "Update main.py to return v2",
            "attached_paths": ["main.py"],
            "changed_files": [],
            "status": "sent",
        },
        {
            "role": "assistant",
            "content": "Staged v2 update in main.py",
            "changed_files": ["main.py"],
            "status": "staged",
        },
    ]
    ws.staged_changes_json = {
        "change_id": "chg_chat1",
        "status": "pending",
        "summary": "Update main.py",
        "task_id": "task_chat1",
        "edits": [
            {
                "path": "main.py",
                "action": "update",
                "language": "python",
                "summary": "Return v2",
                "updated_content": "def run():\n    return 'v2'\n",
                "diff": "@@ -1,2 +1,2 @@\n-    return 'v1'\n+    return 'v2'\n",
            }
        ],
    }
    workspace_service.sync_active_chat(db_session, ws, last_task_id="task_chat1")

    # Create a New Chat (chat 2)
    create_resp = client.post(f"/api/v1/workspaces/{ws_id}/chats", json={}, headers=headers)
    assert create_resp.status_code == 201
    ws_chat2 = create_resp.json()
    second_chat_id = ws_chat2["active_chat_id"]
    assert second_chat_id != first_chat_id
    # Chat 2 must start clean with no staged changes or chat 1 messages
    assert ws_chat2["staged_changes"] is None
    assert len(ws_chat2["conversation_history"]) == 1
    assert not any("Update main.py to return v2" in m.get("content", "") for m in ws_chat2["conversation_history"])

    # Rename chat 2
    ren_resp = client.patch(
        f"/api/v1/workspaces/{ws_id}/chats/{second_chat_id}",
        json={"title": "Authentication Migration"},
        headers=headers,
    )
    assert ren_resp.status_code == 200
    assert ren_resp.json()["title"] == "Authentication Migration"

    # Search chats by title and by message content
    search_title = client.get(f"/api/v1/workspaces/{ws_id}/chats?q=Authentication", headers=headers)
    assert search_title.status_code == 200
    assert [c["id"] for c in search_title.json()] == [second_chat_id]

    search_msg = client.get(f"/api/v1/workspaces/{ws_id}/chats?q=return%20v2", headers=headers)
    assert search_msg.status_code == 200
    assert [c["id"] for c in search_msg.json()] == [first_chat_id]

    # Switch back to chat 1 -> restores messages, attachments, and staged changes
    act1 = client.post(f"/api/v1/workspaces/{ws_id}/chats/{first_chat_id}/activate", headers=headers)
    assert act1.status_code == 200
    d1 = act1.json()
    assert d1["active_chat_id"] == first_chat_id
    assert d1["staged_changes"]["change_id"] == "chg_chat1"
    assert d1["staged_changes"]["task_id"] == "task_chat1"
    user_msgs = [m for m in d1["conversation_history"] if m.get("role") == "user"]
    assert len(user_msgs) == 1
    assert user_msgs[0]["attached_paths"] == ["main.py"]

    # Simulate page refresh (GET /workspaces/{ws_id}) -> active chat persists
    refreshed = client.get(f"/api/v1/workspaces/{ws_id}", headers=headers)
    assert refreshed.status_code == 200
    assert refreshed.json()["active_chat_id"] == first_chat_id
    assert refreshed.json()["staged_changes"]["change_id"] == "chg_chat1"

    # Delete active chat 1 -> falls back cleanly to chat 2
    del_resp = client.delete(f"/api/v1/workspaces/{ws_id}/chats/{first_chat_id}", headers=headers)
    assert del_resp.status_code == 200
    assert del_resp.json()["active_chat_id"] == second_chat_id
    assert del_resp.json()["staged_changes"] is None

    # Deleting the last remaining chat creates a fresh empty chat automatically
    del_last = client.delete(f"/api/v1/workspaces/{ws_id}/chats/{second_chat_id}", headers=headers)
    assert del_last.status_code == 200
    assert del_last.json()["active_chat_id"] not in (first_chat_id, second_chat_id)


def test_coding_loop_isolates_background_run_when_user_switches_chat(client, db_session):
    headers, _ = register_and_login(client, "loopiso@example.com")
    ws_data = _upload_ws(client, headers, name="LoopIsolationWS")
    ws_id = ws_data["id"]
    chat1_id = ws_data["active_chat_id"]

    # Create chat 2 and make it active BEFORE running loop targeted at chat 1
    c2 = client.post(f"/api/v1/workspaces/{ws_id}/chats", json={"title": "Other Chat"}, headers=headers)
    assert c2.status_code == 201
    chat2_id = c2.json()["active_chat_id"]
    assert chat2_id != chat1_id

    user = db_session.query(User).filter(User.email == "loopiso@example.com").first()
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()

    loop = CodingAgentLoop()
    fake_responses = [
        ProviderChatResponse(
            content="",
            provider="mock",
            model_id="mock-coder",
            tool_calls=[
                ToolCall(
                    id="tc1",
                    name="propose_edit",
                    arguments={
                        "path": "helper.py",
                        "content": "VALUE = 99\n",
                        "summary": "Update VALUE",
                    },
                )
            ],
            tokens_in=50,
            tokens_out=30,
        ),
        ProviderChatResponse(
            content="Updated VALUE to 99 in helper.py.",
            provider="mock",
            model_id="mock-coder",
            tool_calls=[],
            tokens_in=40,
            tokens_out=20,
        ),
    ]

    with patch.object(loop.router, "route_with_tools", new=AsyncMock(side_effect=fake_responses)):
        result = asyncio.run(
            loop.run(
                db_session,
                ws=ws,
                user_id=user.id,
                instruction="Set VALUE to 99",
                attached_paths=["helper.py"],
                chat_id=chat1_id,
            )
        )

    assert result["status"] == "staged"
    # Active chat 2 must remain untouched
    active_now = client.get(f"/api/v1/workspaces/{ws_id}", headers=headers).json()
    assert active_now["active_chat_id"] == chat2_id
    assert active_now["staged_changes"] is None
    assert len(active_now["conversation_history"]) == 1

    # Switching back to chat 1 reveals its messages, attachment, and staged change
    restored = client.post(f"/api/v1/workspaces/{ws_id}/chats/{chat1_id}/activate", headers=headers).json()
    assert restored["staged_changes"]["status"] == "pending"
    assert restored["staged_changes"]["task_id"] == result["task_id"]
    assert restored["staged_changes"]["edits"][0]["path"] == "helper.py"
    assert any(
        m.get("role") == "user" and m.get("attached_paths") == ["helper.py"]
        for m in restored["conversation_history"]
    )
