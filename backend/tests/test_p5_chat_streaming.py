import json

import pytest

from app.core.exceptions import ProviderError, ProviderTimeoutError
from app.database.models import Message, UsageRecord
from app.integrations.base import ChatMessage, ProviderChatResponse
from app.integrations.gemini import GeminiProvider
from app.integrations.openrouter import OpenRouterProvider
from app.router.omni_router import OmniRouter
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
                    internal_detail=f"sk-proj-SECRET1234567890 upstream failure on {model_id}"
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
                tokens_in=15,
                tokens_out=30,
                total_tokens=45,
                latency_ms=42,
                raw_metadata={"streamed": True},
            ),
        }


def test_p5_stream_chat_persists_once_and_records_tokens(client, db_session, restore_providers):
    headers, _ = register_and_login(client, email="p5ok@example.com", name="P5 OK")
    conv_id = client.post("/api/v1/conversations", json={"title": "Stream"}, headers=headers).json()["id"]

    primary = ChunkStreamingMock("openrouter", ["Hello ", "from ", "stream!"])
    restore_providers.register(primary)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    resp = client.post(
        f"/api/v1/conversations/{conv_id}/messages/stream",
        json={"content": "Say hello"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]

    events = _parse_sse(resp.text)
    names = [e[0] for e in events]
    assert names[0] == "start"
    assert names.count("chunk") == 3
    assert names[-1] == "done"

    start_data = events[0][1]
    done_data = events[-1][1]
    assert done_data["assistant_message"]["id"] == start_data["message_id"]
    assert done_data["assistant_message"]["content"] == "Hello from stream!"
    assert done_data["assistant_message"]["status"] == "completed"

    # Zero duplicate assistant messages persisted
    assistants = db_session.query(Message).filter_by(conversation_id=conv_id, role="assistant").all()
    assert len(assistants) == 1
    assert assistants[0].content == "Hello from stream!"

    # Token usage recorded accurately
    usage = db_session.query(UsageRecord).filter_by(conversation_id=conv_id, success=True).all()
    assert len(usage) == 1
    assert usage[0].tokens_in == 15
    assert usage[0].tokens_out == 30


def test_p5_non_streaming_chat_remains_intact(client, restore_providers):
    headers, _ = register_and_login(client, email="p5std@example.com", name="P5 Std")
    conv_id = client.post("/api/v1/conversations", json={"title": "Standard"}, headers=headers).json()["id"]

    restore_providers.register(MockAIProvider("openrouter", configured=True, reply_text="Classic reply"))
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    resp = client.post(
        f"/api/v1/conversations/{conv_id}/messages",
        json={"content": "Classic hello"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["assistant_message"]["content"] == "Classic reply"


def test_p5_stream_auth_and_ownership_enforced(client, restore_providers):
    headers_a, _ = register_and_login(client, email="p5a@example.com", name="Alice")
    headers_b, _ = register_and_login(client, email="p5b@example.com", name="Bob")
    conv_a = client.post("/api/v1/conversations", json={"title": "Alice Private"}, headers=headers_a).json()["id"]

    # Missing token -> 401
    r_unauth = client.post(f"/api/v1/conversations/{conv_a}/messages/stream", json={"content": "Hi"})
    assert r_unauth.status_code == 401

    # Bob trying to stream into Alice's conversation -> 404
    r_cross = client.post(
        f"/api/v1/conversations/{conv_a}/messages/stream",
        json={"content": "Steal"},
        headers=headers_b,
    )
    assert r_cross.status_code == 404


def test_p5_pre_chunk_failover_and_mid_stream_partial_error(client, db_session, restore_providers):
    headers, _ = register_and_login(client, email="p5fail@example.com", name="P5 Fail")

    # Case 1: Fail BEFORE first chunk -> seamless backup failover to Gemini (non-streaming default wrapper)
    conv1 = client.post("/api/v1/conversations", json={"title": "Failover"}, headers=headers).json()["id"]
    bad_first = ChunkStreamingMock("openrouter", [], fail_after=0, error=ProviderTimeoutError("boom"))
    backup_gem = MockAIProvider("gemini", configured=True, reply_text="Backup Gemini reply")
    restore_providers.register(bad_first)
    restore_providers.register(backup_gem)
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    r1 = client.post(f"/api/v1/conversations/{conv1}/messages/stream", json={"content": "Test failover"}, headers=headers)
    ev1 = _parse_sse(r1.text)
    assert ev1[-1][0] == "done"
    assert ev1[-1][1]["assistant_message"]["content"] == "Backup Gemini reply"

    # Case 2: Fail AFTER first chunk -> saves partial content, emits safe error (no secret leak, no model stitching)
    conv2 = client.post("/api/v1/conversations", json={"title": "Partial"}, headers=headers).json()["id"]
    mid_fail = ChunkStreamingMock("openrouter", ["Part one. ", "Never sent."], fail_after=1)
    restore_providers.register(mid_fail)
    restore_providers.register(backup_gem)
    backup_gem.calls.clear()

    r2 = client.post(f"/api/v1/conversations/{conv2}/messages/stream", json={"content": "Test partial"}, headers=headers)
    ev2 = _parse_sse(r2.text)
    assert ev2[-1][0] == "error"
    err_data = ev2[-1][1]
    assert err_data["partial_content_saved"] is True
    assert "sk-proj-SECRET" not in json.dumps(err_data)
    assert len(backup_gem.calls) == 0  # MUST NOT stitch another model onto partial output!

    saved = db_session.query(Message).filter_by(conversation_id=conv2, role="assistant").one()
    assert saved.status == "failed"
    assert saved.content == "Part one."


@pytest.mark.asyncio
async def test_p5_disconnect_marks_message_cancelled(client, db_session, restore_providers, monkeypatch):
    from fastapi import Request

    headers, _ = register_and_login(client, email="p5disc@example.com", name="P5 Disc")
    conv_id = client.post("/api/v1/conversations", json={"title": "Disconnect"}, headers=headers).json()["id"]

    restore_providers.register(ChunkStreamingMock("openrouter", ["Chunk 1 ", "Chunk 2"]))
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    async def _always_disconnected(self):
        return True

    monkeypatch.setattr(Request, "is_disconnected", _always_disconnected)

    resp = client.post(f"/api/v1/conversations/{conv_id}/messages/stream", json={"content": "Stop me"}, headers=headers)
    assert resp.status_code == 200
    saved = db_session.query(Message).filter_by(conversation_id=conv_id, role="assistant").one()
    assert saved.status == "cancelled"


@pytest.mark.asyncio
async def test_p5_gemini_and_openrouter_sse_parsers(monkeypatch):
    seen_gemini = {}

    class FakeStreamResp:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aread(self):
            return b""

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class FakeClient:
        def __init__(self, lines, store):
            self._lines = lines
            self._store = store

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, params=None, headers=None, json=None):
            self._store["url"] = url
            self._store["params"] = params or {}
            self._store["headers"] = headers or {}
            return FakeStreamResp(self._lines)

    # Gemini SSE test (verifies API key goes in header, NEVER query string!)
    from app.integrations import gemini as gem_mod

    gem_lines = [
        'data: {"candidates":[{"content":{"parts":[{"text":"Hi "}]}}]}',
        'data: {"candidates":[{"content":{"parts":[{"text":"Gemini"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"totalTokenCount":15}}',
    ]
    monkeypatch.setattr(gem_mod, "get_effective_api_key", lambda _name: "AIzaFakeTestKey1234567890")
    monkeypatch.setattr(gem_mod.httpx, "AsyncClient", lambda *a, **kw: FakeClient(gem_lines, seen_gemini))

    gem_prov = GeminiProvider()
    monkeypatch.setattr(gem_prov, "is_configured", lambda: True)
    gem_out = [e async for e in gem_prov.stream_chat([ChatMessage(role="user", content="Hi")], "gemini-3.1-flash-lite")]
    assert [e["text"] for e in gem_out if e["type"] == "chunk"] == ["Hi ", "Gemini"]
    assert gem_out[-1]["response"].total_tokens == 15
    assert "key" not in seen_gemini["params"]
    assert seen_gemini["headers"].get("x-goog-api-key") == "AIzaFakeTestKey1234567890"

    # OpenRouter SSE test
    from app.integrations import openrouter as or_mod

    seen_or = {}
    or_lines = [
        'data: {"choices":[{"delta":{"content":"Open"}}]}',
        'data: {"choices":[{"delta":{"content":"Router"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":4,"total_tokens":12}}',
        "data: [DONE]",
    ]
    monkeypatch.setattr(or_mod, "get_effective_api_key", lambda _name: "sk-or-v1-fake-test-key-123456")
    monkeypatch.setattr(or_mod.httpx, "AsyncClient", lambda *a, **kw: FakeClient(or_lines, seen_or))

    or_prov = OpenRouterProvider()
    monkeypatch.setattr(or_prov, "is_configured", lambda: True)
    or_out = [e async for e in or_prov.stream_chat([ChatMessage(role="user", content="Hi")], "openrouter/free")]
    assert [e["text"] for e in or_out if e["type"] == "chunk"] == ["Open", "Router"]
    assert or_out[-1]["response"].total_tokens == 12


@pytest.mark.asyncio
async def test_sse_fallback_emits_keepalives_and_preserves_result_and_errors():
    import asyncio
    from app.api.chat import _await_with_sse_keepalive
    from app.core.exceptions import AscenException

    async def _slow_ok():
        await asyncio.sleep(0.06)
        return {"ok": True}

    items = [x async for x in _await_with_sse_keepalive(_slow_ok(), interval_seconds=0.02)]
    pings = [x for x in items if isinstance(x, str)]
    results = [x for x in items if isinstance(x, tuple)]
    assert len(pings) >= 1 and all(p == ": keepalive\n\n" for p in pings)
    assert results == [("result", {"ok": True})]

    async def _slow_fail():
        await asyncio.sleep(0.04)
        raise AscenException("boom", status_code=400, error_code="boom")

    with pytest.raises(AscenException, match="boom"):
        _ = [x async for x in _await_with_sse_keepalive(_slow_fail(), interval_seconds=0.015)]
