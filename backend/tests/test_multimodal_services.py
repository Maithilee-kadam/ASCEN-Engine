from pathlib import Path
import pytest
from app.database.models import FileRecord, User
from app.router.omni_router import OmniRouter
from app.security.auth import hash_password
from app.services.document_service import document_service
from app.services.embedding_service import EmbeddingService, cosine_similarity
from app.services.image_service import ImageService
from app.services.rendering_service import rendering_service
from app.services.rerank_service import RerankService
from app.services.speech_service import SpeechService
from app.services.vision_service import VisionService
from tests.conftest import MockAIProvider


def _create_user(db_session) -> User:
    u = User(email="mm@example.com", full_name="MM User", password_hash=hash_password("Pass123456!"))
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


def test_document_extraction_and_chunking(tmp_path: Path):
    txt_file = tmp_path / "sample.txt"
    txt_file.write_text("ASCEN Engine builds modular AI workflows. " * 40, encoding="utf-8")
    extracted = document_service.extract_text(txt_file, ".txt")
    assert "ASCEN Engine" in extracted
    chunks = document_service.chunk_text(extracted, chunk_size=200, overlap=40)
    assert len(chunks) >= 3


def test_rendering_service_extracts_and_sanitizes_html():
    md = "Here is your page:\n```html\n<div class='hero'><h1>Hello</h1></div>\n```"
    doc = rendering_service.extract_html_artifact(md)
    assert doc is not None
    assert "Content-Security-Policy" in doc
    assert "<h1>Hello</h1>" in doc


@pytest.mark.asyncio
async def test_image_vision_stt_embedding_rerank_services(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = _create_user(db_session)

    hf = MockAIProvider("huggingface", configured=True, reply_text="Transcribed speech text")
    gem = MockAIProvider("gemini", configured=True, reply_text="Image shows a blue square")
    coh = MockAIProvider("cohere", configured=True, reply_text="Cohere ok")
    restore_providers.register(hf)
    restore_providers.register(gem)
    restore_providers.register(coh)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("pollinations", configured=False))
    restore_providers.register(MockAIProvider("aihorde", configured=False))

    router = OmniRouter(registry=restore_providers)

    # Image generation
    img_svc = ImageService(router=router)
    img_record = await img_svc.generate(db_session, user.id, prompt="Minimalist logo")
    assert img_record.category == "generated"
    assert img_record.mime_type == "image/png"

    # Vision analysis
    vis_svc = VisionService(router=router)
    desc = await vis_svc.analyze_image(db_session, user.id, img_record.id, prompt="Describe")
    assert "blue square" in desc

    # Speech-to-text (routed through Gemini primary when configured)
    stt_svc = SpeechService(router=router, registry=restore_providers)
    transcript = await stt_svc.speech_to_text(db_session, user.id, b"audio-bytes", "audio/webm")
    assert transcript == "Image shows a blue square"

    # Embeddings + semantic search
    doc_record = FileRecord(
        user_id=user.id,
        original_name="guide.txt",
        stored_name="guide.txt",
        mime_type="text/plain",
        size_bytes=100,
        extracted_text="FastAPI with Python makes building APIs quick. React builds user interfaces.",
    )
    db_session.add(doc_record)
    db_session.commit()
    db_session.refresh(doc_record)

    emb_svc = EmbeddingService(router=router)
    indexed = await emb_svc.index_file_chunks(db_session, user.id, doc_record)
    assert indexed >= 1
    results = await emb_svc.semantic_search(db_session, user.id, "python fastapi", top_k=3)
    assert len(results) >= 1
    assert results[0]["method"] == "semantic"
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)

    # Reranking
    rerank_svc = RerankService(router=router)
    ranked = await rerank_svc.rerank(
        db_session,
        user.id,
        query="python backend",
        documents=["Cooking pasta recipe", "Python FastAPI backend guide"],
        top_k=2,
    )
    assert ranked[0]["index"] == 1


@pytest.mark.asyncio
async def test_gemini_tts_wraps_l16_pcm_as_valid_wav(db_session, monkeypatch):
    import base64
    import io
    import wave
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.integrations.gemini import GeminiProvider
    from app.security.api_keys import clear_dynamic_key_cache, refresh_dynamic_key_cache
    from app.core.config import get_settings

    clear_dynamic_key_cache()
    refresh_dynamic_key_cache(db_session)
    monkeypatch.setattr(get_settings(), "GEMINI_API_KEY", "test-gem-key-123456")

    pcm_bytes = b"\x00\x00\x10\x00" * 100
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "audio/L16;codec=pcm;rate=24000",
                                "data": base64.b64encode(pcm_bytes).decode("ascii"),
                            }
                        }
                    ]
                }
            }
        ]
    }
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.return_value = fake_resp

    with patch("app.integrations.gemini.httpx.AsyncClient", return_value=mock_client):
        wav_bytes, mime = await GeminiProvider().synthesize_speech(
            text="Hello", model_id="gemini-2.5-flash-preview-tts"
        )
    assert mime == "audio/wav"
    assert wav_bytes.startswith(b"RIFF")
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getframerate() == 24000
        assert wf.getnchannels() == 1
        assert wf.readframes(wf.getnframes()) == pcm_bytes


@pytest.mark.asyncio
async def test_pollinations_provider_rejects_non_image(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.core.config import get_settings
    from app.core.exceptions import ProviderError
    from app.integrations.pollinations import PollinationsProvider

    monkeypatch.setattr(get_settings(), "POLLINATIONS_ENABLED", True)
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.content = b"<html>error</html>"
    fake_resp.headers = {"content-type": "text/html"}

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.get.return_value = fake_resp

    with patch("app.integrations.pollinations.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ProviderError):
            await PollinationsProvider().generate_image("test", model_id="flux")


def test_speech_validation_and_audio_magic_checks(client):
    from app.security.file_validation import validate_audio_bytes, validate_audio_upload
    from app.core.exceptions import ValidationError
    from tests.conftest import register_and_login

    # Empty, short, and unsupported audio uploads
    with pytest.raises(ValidationError):
        validate_audio_upload("rec.webm", "audio/webm", b"")
    with pytest.raises(ValidationError):
        validate_audio_upload("rec.webm", "audio/webm", b"tiny")
    with pytest.raises(ValidationError):
        validate_audio_upload("script.exe", "application/octet-stream", b"x" * 500)

    # Codec parameter stripping & normalization
    assert validate_audio_upload("rec.webm", "audio/webm;codecs=opus", b"x" * 500) == "audio/webm"
    assert validate_audio_upload("rec.mp4", "video/mp4", b"x" * 500) == "audio/mp4"

    # TTS output validation rejects fake HTML or truncated WAV headers
    assert validate_audio_bytes(b"<html>not audio</html>", "audio/wav") is False
    assert validate_audio_bytes(b"RIFF" + b"\x00" * 20, "audio/wav") is False
    assert validate_audio_bytes(b"RIFF" + b"\x00\x01\x00\x00WAVEfmt " + b"\x00" * 100, "audio/wav") is True

    headers, _ = register_and_login(client, "speechval@example.com")
    # Empty recording via HTTP
    r_empty = client.post(
        "/api/v1/multimodal/speech/transcribe",
        files={"audio": ("rec.webm", b"", "audio/webm")},
        headers=headers,
    )
    assert r_empty.status_code in (400, 422)

    # Whitespace-only TTS via HTTP
    r_tts_blank = client.post(
        "/api/v1/multimodal/speech/synthesize",
        json={"text": "   \n  "},
        headers=headers,
    )
    assert r_tts_blank.status_code in (400, 422)


@pytest.mark.asyncio
async def test_stt_and_tts_failover_on_error_and_invalid_audio(db_session, restore_providers):
    import io
    import wave
    from app.core.exceptions import ProviderTimeoutError
    from app.integrations.base import ProviderChatResponse
    from app.router.omni_router import OmniRouter

    user = _create_user(db_session)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 800)
    valid_wav = buf.getvalue()

    class FailoverGemini(MockAIProvider):
        def __init__(self):
            super().__init__("gemini", configured=True)
            self.stt_models = []
            self.tts_models = []

        async def transcribe_audio(self, audio_bytes, mime_type, model_id, timeout_seconds=60.0, language=None):
            self.stt_models.append((model_id, language))
            if model_id == "gemini-3.5-transcribe":
                raise ProviderTimeoutError(internal_detail="Primary STT timeout")
            return ProviderChatResponse(content="नमस्ते", provider="gemini", model_id=model_id, latency_ms=120)

        async def synthesize_speech(self, text, model_id, timeout_seconds=60.0, voice_name=None, language=None):
            self.tts_models.append((model_id, language))
            if model_id == "gemini-3.8-flash-tts":
                # Simulate invalid/corrupt audio returned by primary
                return b"not-valid-audio" * 10, "audio/wav"
            return valid_wav, "audio/wav"

    gem = FailoverGemini()
    restore_providers.register(gem)
    router = OmniRouter(registry=restore_providers)
    svc = SpeechService(router=router, registry=restore_providers)

    transcript = await svc.speech_to_text(db_session, user.id, valid_wav, "audio/wav", language="hi")
    assert transcript == "नमस्ते"
    assert gem.stt_models[0] == ("gemini-3.5-transcribe", "hi")
    assert gem.stt_models[1] == ("gemini-transcribe-1", "hi")

    audio_out, mime_out = await svc.text_to_speech(db_session, "नमस्कार", user_id=user.id, language="mr")
    assert mime_out == "audio/wav"
    assert audio_out.startswith(b"RIFF")
    assert gem.tts_models[0] == ("gemini-3.8-flash-tts", "mr")
    assert gem.tts_models[1] == ("gemini-3.1-flash-tts-preview", "mr")


@pytest.mark.asyncio
async def test_gemini_25_tts_uses_transcript_instruction_and_38_uses_plain_text(db_session, monkeypatch):
    import base64
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.integrations.gemini import GeminiProvider
    from app.security.api_keys import clear_dynamic_key_cache, refresh_dynamic_key_cache
    from app.core.config import get_settings

    clear_dynamic_key_cache()
    refresh_dynamic_key_cache(db_session)
    monkeypatch.setattr(get_settings(), "GEMINI_API_KEY", "test-gem-key-123456")

    captured = []
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "audio/L16;codec=pcm;rate=24000",
                                "data": base64.b64encode(b"\x00\x00\x10\x00" * 50).decode("ascii"),
                            }
                        }
                    ]
                }
            }
        ]
    }

    async def fake_post(url, params=None, json=None):
        captured.append((url, json["contents"][0]["parts"][0]["text"]))
        return fake_resp

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.side_effect = fake_post

    with patch("app.integrations.gemini.httpx.AsyncClient", return_value=mock_client):
        prov = GeminiProvider()
        await prov.synthesize_speech("Hello world", model_id="gemini-2.5-flash-preview-tts")
        await prov.synthesize_speech("Hello world", model_id="gemini-3.8-flash-tts")

    assert captured[0][1].startswith("Say the following text aloud")
    assert "Hello world" in captured[0][1]
    assert captured[1][1] == "Hello world"


@pytest.mark.asyncio
async def test_tts_router_preserves_specific_errors_and_never_uses_chat_models(db_session, restore_providers):
    from app.core.exceptions import (
        ConfigurationError,
        ProviderError,
        ProviderRateLimitError,
        ProviderTimeoutError,
        QuotaExhaustedError,
    )
    from app.database.models import ModelConfiguration
    from app.router.omni_router import OmniRouter, clear_cooldowns

    # 1. Disable all TTS routes — must NOT fall back to chat models
    db_session.query(ModelConfiguration).filter(ModelConfiguration.capability == "tts").update(
        {"is_enabled": False}
    )
    db_session.commit()
    chat_gem = MockAIProvider("gemini", configured=True, reply_text="not audio")
    restore_providers.register(chat_gem)
    router = OmniRouter(registry=restore_providers)

    with pytest.raises(ConfigurationError) as exc_info:
        await router.route_tts(db_session, "Hello")
    assert "text-to-speech" in exc_info.value.message.lower()

    # 2. Re-enable a single TTS route and verify specific error preservation
    row = (
        db_session.query(ModelConfiguration)
        .filter(
            ModelConfiguration.capability == "tts",
            ModelConfiguration.model_id == "gemini-3.8-flash-tts",
        )
        .first()
    )
    row.is_enabled = True
    db_session.commit()

    class ErrorTTSGemini(MockAIProvider):
        def __init__(self, err):
            super().__init__("gemini", configured=True)
            self._err = err

        async def synthesize_speech(self, text, model_id, timeout_seconds=60.0, voice_name=None, language=None):
            raise self._err

    # Daily quota exhausted -> QuotaExhaustedError (429)
    clear_cooldowns()
    restore_providers.register(
        ErrorTTSGemini(ProviderRateLimitError(is_daily_quota=True, reset_after_seconds=3600))
    )
    with pytest.raises(QuotaExhaustedError) as q_err:
        await router.route_tts(db_session, "Hello")
    assert "daily free limit" in q_err.value.message.lower()

    # Auth error -> ProviderError(provider_auth_error)
    clear_cooldowns()
    restore_providers.register(
        ErrorTTSGemini(
            ProviderError(error_code="provider_auth_error", status_code=503, retryable=False)
        )
    )
    with pytest.raises(ProviderError) as a_err:
        await router.route_tts(db_session, "Hello")
    assert a_err.value.error_code == "provider_auth_error"

    # Timeout -> ProviderTimeoutError
    clear_cooldowns()
    restore_providers.register(ErrorTTSGemini(ProviderTimeoutError(internal_detail="timed out")))
    with pytest.raises(ProviderTimeoutError):
        await router.route_tts(db_session, "Hello")

    # Unsupported model -> ProviderError(unsupported_model)
    clear_cooldowns()
    restore_providers.register(
        ErrorTTSGemini(
            ProviderError(error_code="unsupported_model", status_code=503, retryable=False)
        )
    )
    with pytest.raises(ProviderError) as u_err:
        await router.route_tts(db_session, "Hello")
    assert u_err.value.error_code == "unsupported_model"

    # Invalid/empty audio -> ProviderError(invalid_audio)
    clear_cooldowns()
    restore_providers.register(
        ErrorTTSGemini(
            ProviderError(error_code="invalid_audio", status_code=502, retryable=False)
        )
    )
    with pytest.raises(ProviderError) as i_err:
        await router.route_tts(db_session, "Hello")
    assert i_err.value.error_code == "invalid_audio"


def test_parse_gemini_retry_in_and_retry_delay():
    import httpx
    from app.integrations.gemini import GeminiProvider

    prov = GeminiProvider()
    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/x:generateContent")

    resp_text = httpx.Response(
        429,
        request=req,
        json={
            "error": {
                "code": 429,
                "message": "Quota exceeded for generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 10.\nPlease retry in 20h56m17.5s.",
                "status": "RESOURCE_EXHAUSTED",
            }
        },
    )
    err1 = prov._parse_rate_limit_error(resp_text, "gemini-3.8-flash-tts")
    assert err1.is_daily_quota is True
    assert 75000 <= err1.reset_after_seconds <= 76000

    resp_detail = httpx.Response(
        429,
        request=req,
        json={
            "error": {
                "code": 429,
                "message": "Quota exceeded",
                "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "120s"}],
            }
        },
    )
    err2 = prov._parse_rate_limit_error(resp_detail, "gemini-3.8-flash-tts")
    assert err2.reset_after_seconds == pytest.approx(120.0)
