import io
import json
import sqlite3

import pytest
from sqlalchemy import create_engine, inspect, text

from app.api.chat import _ACTIVE_CONV_EDITS, _acquire_edit_lock, _release_edit_lock
from app.core.exceptions import ProviderError, ProviderTimeoutError
from app.database.models import FileRecord, Message
from app.integrations.base import ProviderChatResponse
from tests.conftest import MockAIProvider, register_and_login


def _parse_sse(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        ename = "message"
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ename = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ename, json.loads("\n".join(data_lines))))
    return events


class ChunkStreamingMock(MockAIProvider):
    supports_streaming = True

    def __init__(self, name: str, chunks: list[str], *, fail_after: int | None = None, error=None):
        super().__init__(name, configured=True)
        self._chunks = chunks
        self._fail_after = fail_after
        self._stream_error = error

    async def stream_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
        self.calls.append({"type": "stream", "model_id": model_id, "messages": list(messages)})
        sent: list[str] = []
        for idx, ch in enumerate(self._chunks):
            if self._fail_after is not None and idx == self._fail_after:
                raise self._stream_error or ProviderError(
                    internal_detail=f"sk-proj-SECRET999999 upstream failure on {model_id}"
                )
            sent.append(ch)
            yield {"type": "chunk", "text": ch}
        if self._fail_after is not None and self._fail_after >= len(self._chunks):
            raise self._stream_error or ProviderError(internal_detail="Failed before done")
        yield {
            "type": "done",
            "response": ProviderChatResponse(
                content="".join(sent),
                provider=self.name,
                model_id=model_id,
                tokens_in=12,
                tokens_out=20,
                total_tokens=32,
                latency_ms=25,
                raw_metadata={"streamed": True},
            ),
        }


def _configure_single_provider(restore_providers, provider):
    restore_providers.register(provider)
    for other in ("gemini", "cohere", "huggingface"):
        if other != provider.name:
            restore_providers.register(MockAIProvider(other, configured=False))


def test_edit_user_message_preserves_original_and_regenerates(client, db_session, restore_providers):
    headers, _ = register_and_login(client, email="edit1@example.com", name="Editor")
    conv_id = client.post("/api/v1/conversations", json={"title": "Edit Test"}, headers=headers).json()["id"]

    mock = MockAIProvider("openrouter", configured=True, reply_text="Original reply")
    _configure_single_provider(restore_providers, mock)

    r1 = client.post(
        f"/api/v1/conversations/{conv_id}/messages",
        json={"content": "Original prompt"},
        headers=headers,
    )
    assert r1.status_code == 200
    orig_user_id = r1.json()["user_message"]["id"]
    orig_asst_id = r1.json()["assistant_message"]["id"]

    mock.reply_text = "Regenerated reply"
    r_edit = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{orig_user_id}/edit",
        json={"content": "Updated prompt"},
        headers=headers,
    )
    assert r_edit.status_code == 200
    body = r_edit.json()
    assert body["user_message"]["content"] == "Updated prompt"
    assert body["user_message"]["version_index"] == 2
    assert body["user_message"]["version_count"] == 2
    assert orig_user_id in body["user_message"]["version_ids"]
    assert body["assistant_message"]["content"] == "Regenerated reply"
    assert len(body["messages"]) == 2

    # Active conversation only contains the new branch
    conv_detail = client.get(f"/api/v1/conversations/{conv_id}", headers=headers).json()
    assert [m["content"] for m in conv_detail["messages"]] == ["Updated prompt", "Regenerated reply"]

    # Original messages are safely preserved in DB
    orig_user = db_session.query(Message).filter_by(id=orig_user_id).one()
    orig_asst = db_session.query(Message).filter_by(id=orig_asst_id).one()
    assert orig_user.is_active is False
    assert orig_user.content == "Original prompt"
    assert orig_asst.is_active is False
    assert orig_asst.content == "Original reply"

    # Versions endpoint lists both preserved versions
    vers = client.get(
        f"/api/v1/conversations/{conv_id}/messages/{orig_user_id}/versions",
        headers=headers,
    )
    assert vers.status_code == 200
    assert [v["content"] for v in vers.json()] == ["Original prompt", "Updated prompt"]
    assert [v["is_active"] for v in vers.json()] == [False, True]


def test_edit_earlier_message_archives_tail_and_excludes_from_context(client, db_session, restore_providers):
    headers, _ = register_and_login(client, email="editbranch@example.com", name="Brancher")
    conv_id = client.post("/api/v1/conversations", json={"title": "Multi Turn"}, headers=headers).json()["id"]

    mock = MockAIProvider("openrouter", configured=True, reply_text="Answer 1")
    _configure_single_provider(restore_providers, mock)

    m1 = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"content": "First Q"}, headers=headers).json()
    mock.reply_text = "Answer 2 (OLD)"
    m2 = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"content": "Second Q (OLD)"}, headers=headers).json()
    mock.reply_text = "Answer 3 (OLD)"
    m3 = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"content": "Third Q (OLD)"}, headers=headers).json()

    mock.calls.clear()
    mock.reply_text = "Answer 2 (NEW)"
    r_edit = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{m2['user_message']['id']}/edit",
        json={"content": "Second Q (NEW)"},
        headers=headers,
    )
    assert r_edit.status_code == 200
    active = r_edit.json()["messages"]
    assert [m["content"] for m in active] == [
        "First Q",
        "Answer 1",
        "Second Q (NEW)",
        "Answer 2 (NEW)",
    ]

    # Verify LLM context included First Q/Answer 1 and Second Q (NEW), NOT OLD turns
    assert len(mock.calls) == 1
    sent_text = "\n".join(cm.content for cm in mock.calls[0]["messages"])
    assert "First Q" in sent_text
    assert "Answer 1" in sent_text
    assert "Second Q (NEW)" in sent_text
    assert "Second Q (OLD)" not in sent_text
    assert "Answer 2 (OLD)" not in sent_text
    assert "Third Q (OLD)" not in sent_text
    assert "Answer 3 (OLD)" not in sent_text

    # Switch back to original version -> restores the entire original tail!
    r_back = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{m2['user_message']['id']}/activate",
        headers=headers,
    )
    assert r_back.status_code == 200
    restored = [m["content"] for m in r_back.json()["messages"]]
    assert restored == [
        "First Q",
        "Answer 1",
        "Second Q (OLD)",
        "Answer 2 (OLD)",
        "Third Q (OLD)",
        "Answer 3 (OLD)",
    ]

    # Switch forward to edited version again!
    new_v2_id = r_edit.json()["user_message"]["id"]
    r_fwd = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{new_v2_id}/activate",
        headers=headers,
    )
    assert r_fwd.status_code == 200
    assert [m["content"] for m in r_fwd.json()["messages"]] == [
        "First Q",
        "Answer 1",
        "Second Q (NEW)",
        "Answer 2 (NEW)",
    ]


def test_edit_validation_auth_and_ownership(client, restore_providers):
    headers_a, _ = register_and_login(client, email="edita@example.com", name="Alice")
    headers_b, _ = register_and_login(client, email="editb@example.com", name="Bob")
    conv_a = client.post("/api/v1/conversations", json={"title": "Alice"}, headers=headers_a).json()["id"]

    _configure_single_provider(restore_providers, MockAIProvider("openrouter", configured=True, reply_text="Hi Alice"))
    sent = client.post(f"/api/v1/conversations/{conv_a}/messages", json={"content": "Hello"}, headers=headers_a).json()
    user_msg_id = sent["user_message"]["id"]
    asst_msg_id = sent["assistant_message"]["id"]

    # Empty / whitespace prompt rejected
    assert client.post(f"/api/v1/conversations/{conv_a}/messages/{user_msg_id}/edit", json={"content": ""}, headers=headers_a).status_code in (400, 422)
    assert client.post(f"/api/v1/conversations/{conv_a}/messages/{user_msg_id}/edit", json={"content": "   \n\t  "}, headers=headers_a).status_code == 400

    # Editing assistant message rejected
    assert client.post(f"/api/v1/conversations/{conv_a}/messages/{asst_msg_id}/edit", json={"content": "Hack"}, headers=headers_a).status_code == 400

    # Missing auth -> 401
    assert client.post(f"/api/v1/conversations/{conv_a}/messages/{user_msg_id}/edit", json={"content": "No auth"}).status_code == 401

    # Cross-user edit, versions, and activate -> 404
    assert client.post(f"/api/v1/conversations/{conv_a}/messages/{user_msg_id}/edit", json={"content": "Steal"}, headers=headers_b).status_code == 404
    assert client.get(f"/api/v1/conversations/{conv_a}/messages/{user_msg_id}/versions", headers=headers_b).status_code == 404
    assert client.post(f"/api/v1/conversations/{conv_a}/messages/{user_msg_id}/activate", headers=headers_b).status_code == 404


def test_edit_preserves_attachments_without_duplication(client, db_session, restore_providers):
    headers, _ = register_and_login(client, email="editatt@example.com", name="Attach")
    upload = client.post(
        "/api/v1/files/upload",
        files={"file": ("notes.txt", io.BytesIO(b"Quarterly revenue was 42M."), "text/plain")},
        headers=headers,
    )
    assert upload.status_code in (200, 201)
    file_id = upload.json()["id"]
    initial_file_count = db_session.query(FileRecord).count()

    conv_id = client.post("/api/v1/conversations", json={"title": "Docs"}, headers=headers).json()["id"]
    mock = MockAIProvider("openrouter", configured=True, reply_text="Old doc summary")
    _configure_single_provider(restore_providers, mock)

    r1 = client.post(
        f"/api/v1/conversations/{conv_id}/messages",
        json={"content": "Summarize this", "attachment_ids": [file_id]},
        headers=headers,
    )
    assert r1.status_code == 200
    orig_user_id = r1.json()["user_message"]["id"]

    mock.calls.clear()
    mock.reply_text = "Revenue figure: 42M"
    r_edit = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{orig_user_id}/edit",
        json={"content": "What was the revenue number?"},
        headers=headers,
    )
    assert r_edit.status_code == 200
    edited_user = r_edit.json()["user_message"]
    assert len(edited_user["attachments"]) == 1
    assert edited_user["attachments"][0]["file_id"] == file_id
    # Zero duplicate FileRecord rows created
    assert db_session.query(FileRecord).count() == initial_file_count
    # Attached document content was passed into the regenerated request
    sent_text = "\n".join(cm.content for cm in mock.calls[0]["messages"])
    assert "Quarterly revenue was 42M." in sent_text


def test_edit_provider_failure_rolls_back_preserving_original(client, db_session, restore_providers):
    headers, _ = register_and_login(client, email="editfail@example.com", name="Fail")
    conv_id = client.post("/api/v1/conversations", json={"title": "Fail Test"}, headers=headers).json()["id"]

    mock = MockAIProvider("openrouter", configured=True, reply_text="Safe original answer")
    _configure_single_provider(restore_providers, mock)

    r1 = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"content": "Safe original prompt"}, headers=headers).json()
    orig_user_id = r1["user_message"]["id"]

    # Force provider failure during edit
    mock.error = ProviderError(internal_detail="sk-proj-LEAKTEST upstream crash")
    r_edit = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{orig_user_id}/edit",
        json={"content": "Failing updated prompt"},
        headers=headers,
    )
    assert r_edit.status_code == 502
    assert "sk-proj-LEAKTEST" not in r_edit.text

    # Original conversation timeline is completely preserved!
    conv = client.get(f"/api/v1/conversations/{conv_id}", headers=headers).json()
    assert [m["content"] for m in conv["messages"]] == ["Safe original prompt", "Safe original answer"]
    assert db_session.query(Message).filter_by(conversation_id=conv_id, is_active=True).count() == 2


def test_edit_stream_success_rollback_and_partial_error(client, db_session, restore_providers):
    headers, _ = register_and_login(client, email="editstream@example.com", name="StreamEdit")
    conv_id = client.post("/api/v1/conversations", json={"title": "Stream Edit"}, headers=headers).json()["id"]

    _configure_single_provider(restore_providers, ChunkStreamingMock("openrouter", ["Old ", "reply."]))
    r1 = client.post(f"/api/v1/conversations/{conv_id}/messages/stream", json={"content": "Initial"}, headers=headers)
    ev1 = _parse_sse(r1.text)
    orig_user_id = ev1[-1][1]["user_message"]["id"]

    # 1. Pre-chunk failure rolls back cleanly without losing original message
    _configure_single_provider(
        restore_providers,
        ChunkStreamingMock("openrouter", [], fail_after=0, error=ProviderTimeoutError("boom")),
    )
    r_pre = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{orig_user_id}/edit/stream",
        json={"content": "Will rollback"},
        headers=headers,
    )
    ev_pre = _parse_sse(r_pre.text)
    assert ev_pre[-1][0] == "error"
    assert ev_pre[-1][1]["rolled_back"] is True
    assert [m["content"] for m in ev_pre[-1][1]["messages"]] == ["Initial", "Old reply."]

    # 2. Successful stream edit
    _configure_single_provider(restore_providers, ChunkStreamingMock("openrouter", ["New ", "streamed ", "answer!"]))
    r_ok = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{orig_user_id}/edit/stream",
        json={"content": "Updated via stream"},
        headers=headers,
    )
    assert r_ok.status_code == 200
    ev_ok = _parse_sse(r_ok.text)
    assert ev_ok[0][0] == "start"
    assert [e[0] for e in ev_ok].count("chunk") == 3
    assert ev_ok[-1][0] == "done"
    assert ev_ok[-1][1]["assistant_message"]["content"] == "New streamed answer!"
    assert ev_ok[-1][1]["user_message"]["version_count"] == 2

    # 3. Mid-stream failure saves partial output without leaking secrets
    v2_id = ev_ok[-1][1]["user_message"]["id"]
    _configure_single_provider(
        restore_providers,
        ChunkStreamingMock("openrouter", ["Partial. ", "Dropped."], fail_after=1),
    )
    r_part = client.post(
        f"/api/v1/conversations/{conv_id}/messages/{v2_id}/edit/stream",
        json={"content": "Will partially fail"},
        headers=headers,
    )
    ev_part = _parse_sse(r_part.text)
    assert ev_part[-1][0] == "error"
    assert ev_part[-1][1]["partial_content_saved"] is True
    assert ev_part[-1][1]["rolled_back"] is False
    assert "sk-proj-SECRET" not in json.dumps(ev_part[-1][1])


def test_edit_concurrency_lock_returns_409(client, restore_providers):
    headers, _ = register_and_login(client, email="editlock@example.com", name="Lock")
    conv_id = client.post("/api/v1/conversations", json={"title": "Lock Test"}, headers=headers).json()["id"]
    _configure_single_provider(restore_providers, MockAIProvider("openrouter", configured=True, reply_text="Hi"))
    orig_user_id = client.post(
        f"/api/v1/conversations/{conv_id}/messages", json={"content": "Ping"}, headers=headers
    ).json()["user_message"]["id"]

    _acquire_edit_lock(conv_id)
    try:
        r = client.post(
            f"/api/v1/conversations/{conv_id}/messages/{orig_user_id}/edit",
            json={"content": "Concurrent"},
            headers=headers,
        )
        assert r.status_code == 409
    finally:
        _release_edit_lock(conv_id)
    assert conv_id not in _ACTIVE_CONV_EDITS


def test_legacy_messages_table_migration_is_backward_compatible(tmp_path, monkeypatch):
    from app.database import session as db_session_mod

    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE messages (
            id VARCHAR(36) PRIMARY KEY,
            conversation_id VARCHAR(36) NOT NULL,
            role VARCHAR(20) NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            attachments JSON NOT NULL DEFAULT '[]',
            artifacts JSON NOT NULL DEFAULT '[]',
            status VARCHAR(24) NOT NULL DEFAULT 'completed',
            error_message TEXT,
            task_id VARCHAR(36),
            created_at DATETIME NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
        ("m-legacy-1", "c-legacy-1", "user", "Legacy question", "2026-01-01 00:00:00"),
    )
    conn.commit()
    conn.close()

    test_engine = create_engine(f"sqlite:///{db_file}", future=True)
    monkeypatch.setattr(db_session_mod, "engine", test_engine)
    db_session_mod._ensure_message_columns()
    # Idempotent when run a second time
    db_session_mod._ensure_message_columns()

    cols = {c["name"] for c in inspect(test_engine).get_columns("messages")}
    assert {"is_active", "edit_group_id", "parked_under_version_id"}.issubset(cols)
    with test_engine.connect() as c:
        row = c.execute(text("SELECT id, content, is_active, edit_group_id, parked_under_version_id FROM messages")).fetchone()
    assert row[0] == "m-legacy-1"
    assert row[1] == "Legacy question"
    assert row[2] in (1, True)
    assert row[3] is None
    assert row[4] is None
    test_engine.dispose()
