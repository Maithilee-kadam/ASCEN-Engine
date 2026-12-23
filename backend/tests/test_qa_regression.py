import asyncio
import io
import logging
import time
import httpx
import pytest

from app.core.config import get_settings
from app.core.exceptions import (
    ConfigurationError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ValidationError,
)
from app.core.logging import SecretRedactionFilter
from app.core.rate_limit import rate_limiter
from app.database.models import DocumentChunk, FileRecord, User
from app.integrations.openrouter import OpenRouterProvider
from app.router.omni_router import OmniRouter
from app.security.auth import hash_password
from app.security.file_validation import resolve_user_storage_path
from app.services.embedding_service import EmbeddingService
from app.tasks.executor import task_executor
from app.tasks.manager import task_manager
from tests.conftest import MockAIProvider, register_and_login


def _make_user(db_session, email: str = "qa@example.com") -> User:
    u = User(email=email, full_name="QA User", password_hash=hash_password("QaPass123!"))
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


def test_secret_redaction_covers_formatted_args():
    flt = SecretRedactionFilter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Upstream header=%s key=%s",
        args=("Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "sk-1234567890abcdef"),
        exc_info=None,
    )
    assert flt.filter(record) is True
    rendered = record.getMessage()
    assert "eyJhbGciOiJIUzI1NiJ9" not in rendered
    assert "sk-1234567890abcdef" not in rendered
    assert "[REDACTED]" in rendered
    assert "[REDACTED_KEY]" in rendered


def test_storage_path_traversal_and_sibling_prefix_blocked():
    with pytest.raises(ValidationError):
        resolve_user_storage_path("../other", "file.txt")
    with pytest.raises(ValidationError):
        resolve_user_storage_path("user-a", "../user-b/secret.txt")
    with pytest.raises(ValidationError):
        resolve_user_storage_path("user-a", "..\\secret.txt")
    ok = resolve_user_storage_path("user-a", "safe123.txt")
    assert ok.name == "safe123.txt"


def test_cross_user_file_download_denied(client):
    headers_a, token_a = register_and_login(client, "owner@example.com", "Owner")
    headers_b, token_b = register_and_login(client, "intruder@example.com", "Intruder")

    up = client.post(
        "/api/v1/files/upload",
        headers=headers_a,
        files={"file": ("private.txt", io.BytesIO(b"top secret text"), "text/plain")},
    )
    assert up.status_code == 201
    fid = up.json()["id"]

    # Owner can download via Bearer and via ?token=
    assert client.get(f"/api/v1/files/{fid}/download", headers=headers_a).status_code == 200
    assert client.get(f"/api/v1/files/{fid}/download?token={token_a}").status_code == 200

    # Other user cannot download or delete
    assert client.get(f"/api/v1/files/{fid}/download", headers=headers_b).status_code == 404
    assert client.get(f"/api/v1/files/{fid}/download?token={token_b}").status_code == 404
    assert client.delete(f"/api/v1/files/{fid}", headers=headers_b).status_code == 404


def test_chat_rate_limit_middleware_enforces_429(client, monkeypatch):
    rate_limiter.reset()
    settings = get_settings()
    monkeypatch.setattr(settings, "RATE_LIMIT_CHAT_PER_MINUTE", 2)

    headers, _ = register_and_login(client, "rl@example.com", "RL User")
    conv = client.post("/api/v1/conversations", headers=headers, json={}).json()

    r1 = client.post(f"/api/v1/conversations/{conv['id']}/messages", headers=headers, json={"content": "Hi 1"})
    r2 = client.post(f"/api/v1/conversations/{conv['id']}/messages", headers=headers, json={"content": "Hi 2"})
    r3 = client.post(f"/api/v1/conversations/{conv['id']}/messages", headers=headers, json={"content": "Hi 3"})
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert "Retry-After" in r3.headers


@pytest.mark.asyncio
async def test_embedding_reindex_preserves_old_chunks_on_api_failure(db_session, restore_providers):
    user = _make_user(db_session, "emb@example.com")
    record = FileRecord(
        user_id=user.id,
        original_name="doc.txt",
        stored_name="doc.txt",
        mime_type="text/plain",
        size_bytes=50,
        extracted_text="Existing indexed content preserved on failure.",
    )
    db_session.add(record)
    db_session.commit()
    db_session.refresh(record)

    existing = DocumentChunk(
        user_id=user.id,
        file_id=record.id,
        chunk_index=0,
        content="Original chunk",
        embedding=[1.0, 0.0, 0.0],
    )
    db_session.add(existing)
    db_session.commit()

    # Disable all embedding providers so route_embeddings raises ConfigurationError
    for name in ("openrouter", "gemini", "huggingface", "cohere"):
        restore_providers.register(MockAIProvider(name, configured=False))

    svc = EmbeddingService(router=OmniRouter(registry=restore_providers))
    with pytest.raises(ConfigurationError):
        await svc.index_file_chunks(db_session, user.id, record, embed_via_api=True)

    # Original chunk must still exist in DB!
    remaining = db_session.query(DocumentChunk).filter(DocumentChunk.file_id == record.id).all()
    assert len(remaining) == 1
    assert remaining[0].content == "Original chunk"


def test_multi_turn_context_preservation_and_no_duplicate_user_roles(client, restore_providers):
    mock_or = MockAIProvider("openrouter", configured=True, reply_text="First answer remembering cobalt.")
    restore_providers.register(mock_or)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    headers, _ = register_and_login(client, "ctx@example.com", "CTX User")
    conv = client.post("/api/v1/conversations", headers=headers, json={}).json()

    # Turn 1
    r1 = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "My favorite color is cobalt."},
    )
    assert r1.status_code == 200
    assert r1.json()["assistant_message"]["status"] == "completed"

    # Turn 2
    mock_or.reply_text = "Second answer."
    r2 = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "What color did I mention?"},
    )
    assert r2.status_code == 200

    turn2_msgs = mock_or.calls[-1]["messages"]
    assert any("cobalt" in m.content for m in turn2_msgs if m.role == "user")
    assert any("remembering cobalt" in m.content for m in turn2_msgs if m.role == "assistant")

    # Multi-step request must NOT emit two consecutive 'user' role messages
    r3 = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Research electric cars and also write a short buyer guide"},
    )
    assert r3.status_code == 200
    for call in mock_or.calls[2:]:
        roles = [m.role for m in call["messages"]]
        for a, b in zip(roles, roles[1:]):
            assert not (a == "user" and b == "user"), f"Duplicate consecutive user roles: {roles}"


@pytest.mark.asyncio
async def test_parallel_dag_wave_runs_concurrently(db_session):
    user = _make_user(db_session, "par@example.com")
    t1 = task_manager.create_task(db_session, user_id=user.id, title="Parallel 1")
    t2 = task_manager.create_task(db_session, user_id=user.id, title="Parallel 2")

    async def slow_runner(task, ctx):
        await asyncio.sleep(0.15)
        return f"done:{task.title}", {}

    start = time.perf_counter()
    out = await task_executor.execute_dag(db_session, [t1, t2], slow_runner)
    elapsed = time.perf_counter() - start

    assert out[t1.id] == "done:Parallel 1"
    assert out[t2.id] == "done:Parallel 2"
    # Concurrent execution of two 0.15s tasks should finish well under 0.28s
    assert elapsed < 0.28, f"Expected parallel execution, took {elapsed:.3f}s"


def test_multimodal_endpoints_return_honest_503_when_unconfigured(client, restore_providers):
    from tests.conftest import MockAIProvider
    restore_providers.register(MockAIProvider("aihorde", configured=False))
    headers, _ = register_and_login(client, "mmerr@example.com", "MM Err")

    # Image generation unconfigured
    r_img = client.post(
        "/api/v1/multimodal/image/generate",
        headers=headers,
        json={"prompt": "A mountain sunrise"},
    )
    assert r_img.status_code == 503
    assert r_img.json()["error"] == "service_not_configured"

    # TTS unconfigured
    r_tts = client.post(
        "/api/v1/multimodal/speech/synthesize",
        headers=headers,
        json={"text": "Hello world"},
    )
    assert r_tts.status_code == 503

    # Rerank unconfigured
    r_rr = client.post(
        "/api/v1/multimodal/rerank",
        headers=headers,
        json={"query": "python", "documents": ["python guide", "baking bread"]},
    )
    assert r_rr.status_code == 503

    # STT unconfigured
    r_stt = client.post(
        "/api/v1/multimodal/speech/transcribe",
        headers=headers,
        files={"audio": ("clip.wav", io.BytesIO(b"RIFF0000WAVEfmt " + b"\x00" * 240), "audio/wav")},
    )
    assert r_stt.status_code == 503


def test_change_password_and_cors_headers(client):
    headers, _ = register_and_login(client, "pw@example.com", "PW User")

    bad_cp = client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"current_password": "WrongPassword!", "new_password": "NewPassword456!"},
    )
    assert bad_cp.status_code == 400

    ok_cp = client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"current_password": "SecurePassword123!", "new_password": "NewPassword456!"},
    )
    assert ok_cp.status_code == 200

    # Old password fails, new password succeeds
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"email": "pw@example.com", "password": "SecurePassword123!"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"email": "pw@example.com", "password": "NewPassword456!"},
        ).status_code
        == 200
    )

    # CORS allows configured origin and omits header for unconfigured origin
    allowed = client.options(
        "/api/v1/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:5173"

    blocked = client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://evil.example.net",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in blocked.headers


def test_provider_http_error_mapping():
    prov = OpenRouterProvider()
    timeout_err = prov._map_http_error(httpx.ReadTimeout("timeout"), "test-model")
    assert isinstance(timeout_err, ProviderTimeoutError)
    assert timeout_err.retryable is True

    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    resp_429 = httpx.Response(429, request=req, text="rate limited")
    rate_err = prov._map_http_error(httpx.HTTPStatusError("429", request=req, response=resp_429), "m")
    assert isinstance(rate_err, ProviderRateLimitError)

    resp_401 = httpx.Response(401, request=req, text="invalid key")
    auth_err = prov._map_http_error(httpx.HTTPStatusError("401", request=req, response=resp_401), "m")
    assert auth_err.retryable is False
    assert "invalid key" not in auth_err.message


def test_public_task_api_hides_internal_provider_and_model_names(client, restore_providers):
    primary = MockAIProvider("openrouter", configured=True, error=ProviderTimeoutError("boom"))
    backup = MockAIProvider("gemini", configured=True, reply_text="Backup OK")
    restore_providers.register(primary)
    restore_providers.register(backup)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    headers, _ = register_and_login(client, "hide@example.com", "Hide User")
    conv = client.post("/api/v1/conversations", headers=headers, json={}).json()
    res = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Say hello"},
    )
    assert res.status_code == 200
    task_id = res.json()["task_id"]

    detail = client.get(f"/api/v1/tasks/{task_id}", headers=headers)
    assert detail.status_code == 200
    text = detail.text.lower()
    for internal in ["openrouter", "gemini", "huggingface", "cohere", "llama", "deepseek"]:
        assert internal not in text
