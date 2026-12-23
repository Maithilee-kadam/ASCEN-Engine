import io
from tests.conftest import MockAIProvider, register_and_login


def test_full_end_to_end_chat_file_and_preview_flow(client, restore_providers):
    mock_or = MockAIProvider(
        "openrouter",
        configured=True,
        reply_text=(
            "Here is your summary and landing page preview:\n"
            "```html\n<section><h1>ASCEN Launch</h1></section>\n```"
        ),
    )
    restore_providers.register(mock_or)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    headers, token = register_and_login(client, "e2e@example.com", "E2E User")

    # 1. Create project
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"name": "Launch Site"},
    ).json()

    # 2. Upload document attached to project
    upload = client.post(
        "/api/v1/files/upload",
        headers=headers,
        data={"project_id": proj["id"]},
        files={"file": ("brief.txt", io.BytesIO(b"Build a minimal launch page."), "text/plain")},
    )
    assert upload.status_code == 201
    file_id = upload.json()["id"]

    # 3. Create conversation inside project
    conv = client.post(
        "/api/v1/conversations",
        headers=headers,
        json={"title": "New Conversation", "project_id": proj["id"]},
    ).json()

    # 4. Send message with attachment
    send_resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={
            "content": "Build a website landing page from the attached brief.",
            "attachment_ids": [file_id],
        },
    )
    assert send_resp.status_code == 200
    body = send_resp.json()
    assert body["assistant_message"]["status"] == "completed"
    assert any(a["type"] == "html_preview" for a in body["assistant_message"]["artifacts"])
    assert body["conversation"]["title"] != "New Conversation"

    # 5. Verify attached file text actually reached the model context
    sent_messages = mock_or.calls[0]["messages"]
    assert any("minimal launch page" in m.content for m in sent_messages)

    # 6. Verify task recorded and completed
    task_id = body["task_id"]
    task_detail = client.get(f"/api/v1/tasks/{task_id}", headers=headers)
    assert task_detail.status_code == 200
    assert task_detail.json()["status"] == "completed"

    # 7. Verify WebSocket connects with valid JWT token and rejects invalid token
    with client.websocket_connect(f"/ws/tasks?token={token}") as ws:
        ws.send_text("ping")

    import pytest
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/tasks?token=bad.invalid.token"):
            pass
