import asyncio
from pathlib import Path
from typing import Optional
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.rate_limit import rate_limiter
from app.database.models import ModelConfiguration
from app.database.seed import seed_model_configurations
from app.database.session import Base, get_db
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
    ProviderEmbeddingResponse,
    ProviderImageResponse,
    ProviderRerankResponse,
    ProviderRerankResult,
)
from app.integrations.registry import provider_registry
from app.main import app


class MockAIProvider(BaseAIProvider):
    """Configurable mock hosted AI provider for deterministic testing."""

    def __init__(
        self,
        name: str,
        *,
        configured: bool = True,
        reply_text: str = "Mocked response",
        error: Optional[Exception] = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.name = name
        self._configured = configured
        self.reply_text = reply_text
        self.error = error
        self.delay_seconds = delay_seconds
        self.calls: list[dict] = []

    def is_configured(self) -> bool:
        return self._configured

    async def generate_chat(
        self,
        messages: list[ChatMessage],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> ProviderChatResponse:
        self.calls.append(
            {
                "type": "chat",
                "model_id": model_id,
                "messages": list(messages),
            }
        )
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if self.error:
            raise self.error
        return ProviderChatResponse(
            content=self.reply_text,
            provider=self.name,
            model_id=model_id,
            tokens_in=12,
            tokens_out=24,
            latency_ms=15,
        )

    async def generate_image(
        self,
        prompt: str,
        model_id: str,
        width: int = 768,
        height: int = 768,
        timeout_seconds: float = 60.0,
    ) -> ProviderImageResponse:
        self.calls.append({"type": "image", "model_id": model_id, "prompt": prompt})
        if self.error:
            raise self.error
        # Real valid 1x1 PNG generated via Pillow so strict image validation passes
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (1, 1), color=(90, 130, 240)).save(buf, format="PNG")
        png_bytes = buf.getvalue()
        return ProviderImageResponse(
            image_bytes=png_bytes,
            mime_type="image/png",
            provider=self.name,
            model_id=model_id,
            latency_ms=25,
        )

    async def transcribe_audio(
        self,
        audio_bytes: bytes,
        mime_type: str,
        model_id: str,
        timeout_seconds: float = 60.0,
        language: Optional[str] = None,
    ) -> ProviderChatResponse:
        self.calls.append({"type": "stt", "model_id": model_id})
        if self.error:
            raise self.error
        return ProviderChatResponse(
            content=self.reply_text,
            provider=self.name,
            model_id=model_id,
            latency_ms=18,
        )

    async def create_embeddings(
        self,
        texts: list[str],
        model_id: str,
        timeout_seconds: float = 30.0,
    ) -> ProviderEmbeddingResponse:
        self.calls.append({"type": "embedding", "model_id": model_id, "count": len(texts)})
        if self.error:
            raise self.error
        vectors = []
        for txt in texts:
            low = txt.lower()
            vectors.append([
                float("python" in low or "fastapi" in low),
                float("design" in low or "react" in low),
                float(max(len(low) % 5, 1)) / 5.0,
            ])
        return ProviderEmbeddingResponse(
            embeddings=vectors,
            provider=self.name,
            model_id=model_id,
            latency_ms=10,
        )

    async def rerank(
        self,
        query: str,
        documents: list[str],
        model_id: str,
        top_n: int = 5,
        timeout_seconds: float = 30.0,
    ) -> ProviderRerankResponse:
        self.calls.append({"type": "rerank", "model_id": model_id})
        if self.error:
            raise self.error
        q_words = set(query.lower().split())
        scored = []
        for i, doc in enumerate(documents):
            score = len(q_words & set(doc.lower().split())) / max(len(q_words), 1)
            scored.append(ProviderRerankResult(index=i, relevance_score=score, document=doc))
        scored.sort(key=lambda x: x.relevance_score, reverse=True)
        return ProviderRerankResponse(
            results=scored[:top_n],
            provider=self.name,
            model_id=model_id,
            latency_ms=9,
        )


@pytest.fixture(autouse=True)
def _reset_router_cooldowns():
    from app.agent.task_failover import model_degradation_tracker
    from app.router.omni_router import clear_cooldowns
    clear_cooldowns()
    model_degradation_tracker.clear()
    yield
    clear_cooldowns()
    model_degradation_tracker.clear()


@pytest.fixture()
def db_session(tmp_path: Path):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, future=True)
    from app.database.seed import seed_model_configurations, seed_provider_configs
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    seed_provider_configs(session)
    seed_model_configurations(session)
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture()
def client(db_session, tmp_path: Path, monkeypatch):
    rate_limiter.reset()
    settings = get_settings()
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    # Ensure no accidental real API keys leak into tests
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "HUGGINGFACE_API_KEY", "")
    monkeypatch.setattr(settings, "COHERE_API_KEY", "")
    monkeypatch.setattr(settings, "POLLINATIONS_API_KEY", "")
    monkeypatch.setattr(settings, "POLLINATIONS_ENABLED", False)
    monkeypatch.setattr(settings, "ALLOW_PAID_FALLBACK", False)
    monkeypatch.setattr(settings, "VALIDATE_GEMINI_ON_CREATE", False)

    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    import app.database.session as db_session_mod
    import app.main as main_mod
    from app.router.omni_router import clear_cooldowns
    from app.security.api_keys import clear_dynamic_key_cache

    test_engine = db_session.get_bind()
    TestingSessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, future=True
    )
    monkeypatch.setattr(main_mod, "init_db", lambda: None)
    monkeypatch.setattr(main_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(db_session_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(db_session_mod, "engine", test_engine)
    monkeypatch.setattr(main_mod, "refresh_dynamic_key_cache", lambda _db: clear_dynamic_key_cache())

    # Isolate FastAPI lifespan from the live host Docker daemon during tests so
    # TestClient startup/shutdown never kills running user project containers.
    async def _noop_reconcile(_db):
        return {"reconciled": 0, "orphaned_containers": 0, "orphaned_networks": 0}

    async def _noop_shutdown(_db):
        return {"workspaces_cleaned": 0, "removed_containers": 0}

    monkeypatch.setattr(main_mod.service_manager, "reconcile_on_startup", _noop_reconcile)
    monkeypatch.setattr(main_mod.service_manager, "shutdown_cleanup", _noop_shutdown)
    clear_dynamic_key_cache()
    clear_cooldowns()
    with TestClient(app) as tc:
        yield tc
    clear_cooldowns()
    clear_dynamic_key_cache()
    app.dependency_overrides.clear()


@pytest.fixture()
def restore_providers():
    original = provider_registry.all_providers()
    yield provider_registry
    for name, prov in original.items():
        provider_registry.register(prov)


def register_and_login(client: TestClient, email: str = "alice@example.com", name: str = "Alice Tester") -> tuple[dict, str]:
    resp = client.post(
        "/api/v1/auth/register",
        json={"email": email, "full_name": name, "password": "SecurePassword123!"},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}, token
