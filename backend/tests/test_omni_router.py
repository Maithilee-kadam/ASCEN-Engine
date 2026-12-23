import time
import httpx
import pytest
from app.core.config import get_settings
from app.core.exceptions import (
    AllProvidersFailedError,
    ConfigurationError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    QuotaExhaustedError,
)
from app.database.models import ModelConfiguration, UsageRecord
from app.integrations.base import ChatMessage
from app.router.classifier import classify_capability, is_complex_request
from app.router.omni_router import OmniRouter, get_active_cooldown, mark_cooldown
from tests.conftest import MockAIProvider


def test_task_classifier():
    assert classify_capability("Write a Python FastAPI endpoint") == "code"
    assert classify_capability("Debug this JavaScript function") == "code"
    assert classify_capability("What is a class in school?") == "chat"
    assert classify_capability("Tell me about a bug I saw in my garden") == "chat"
    assert classify_capability("How are you today?") == "chat"
    assert classify_capability("Generate an image of a calm ocean") == "image_generation"
    assert classify_capability("Compare pros and cons of two architectures") == "reasoning"
    assert classify_capability("Analyze this photo", has_images=True) == "vision"
    assert classify_capability("Hello, how are you?") == "chat"
    assert is_complex_request("Research market trends and also write an executive summary") is True
    assert is_complex_request("What is 2+2?") is False


@pytest.mark.asyncio
async def test_router_empty_content_fails_over_once_without_duplicate_retry(
    db_session, restore_providers
):
    from app.core.exceptions import ProviderError

    primary = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderError(
            error_code="empty_content",
            internal_detail="OpenRouter returned empty content",
            retryable=False,
        ),
    )
    backup = MockAIProvider("gemini", configured=True, reply_text="Backup answered cleanly")
    restore_providers.register(primary)
    restore_providers.register(backup)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)
    msgs = [
        ChatMessage(role="user", content="Remember alpha"),
        ChatMessage(role="assistant", content="Noted alpha"),
        ChatMessage(role="user", content="Summarize"),
    ]
    res = await router.route_chat(db_session, msgs, capability="chat")
    assert res.content == "Backup answered cleanly"
    assert res.provider == "gemini"
    assert len(primary.calls) == 1  # No duplicate retry on empty content!
    assert len(backup.calls[0]["messages"]) == 3  # Full context preserved!


@pytest.mark.asyncio
async def test_router_missing_credentials_raises_configuration_error(db_session, restore_providers):
    for name in ("openrouter", "gemini", "huggingface", "cohere"):
        restore_providers.register(MockAIProvider(name, configured=False))

    router = OmniRouter(registry=restore_providers)
    with pytest.raises(ConfigurationError):
        await router.route_chat(db_session, [ChatMessage(role="user", content="Hi")])


@pytest.mark.asyncio
async def test_router_primary_failure_triggers_backup_failover(db_session, restore_providers):
    primary = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderTimeoutError("Primary timed out"),
    )
    backup = MockAIProvider(
        "gemini",
        configured=True,
        reply_text="Backup model succeeded",
    )
    restore_providers.register(primary)
    restore_providers.register(backup)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)
    msgs = [
        ChatMessage(role="user", content="First context message"),
        ChatMessage(role="assistant", content="Understood"),
        ChatMessage(role="user", content="Follow-up question"),
    ]
    res = await router.route_chat(db_session, msgs, capability="chat")

    assert res.content == "Backup model succeeded"
    assert res.provider == "gemini"
    assert len(primary.calls) >= 1
    assert len(backup.calls) == 1
    # Verify full conversation context preserved on failover
    assert len(backup.calls[0]["messages"]) == 3

    records = db_session.query(UsageRecord).all()
    assert any(r.provider == "openrouter" and not r.success for r in records)
    assert any(r.provider == "gemini" and r.success and r.was_fallback for r in records)


@pytest.mark.asyncio
async def test_router_rate_limit_fails_over_immediately(db_session, restore_providers):
    primary = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderRateLimitError("429 Too Many Requests"),
    )
    backup = MockAIProvider("gemini", configured=True, reply_text="Served by backup")
    restore_providers.register(primary)
    restore_providers.register(backup)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)
    res = await router.route_chat(db_session, [ChatMessage(role="user", content="Hello")])
    assert res.provider == "gemini"
    assert len(primary.calls) == 1  # No wasteful retry loop on 429


@pytest.mark.asyncio
async def test_router_all_providers_failed(db_session, restore_providers):
    restore_providers.register(
        MockAIProvider("openrouter", configured=True, error=ProviderTimeoutError("down"))
    )
    restore_providers.register(
        MockAIProvider("gemini", configured=True, error=ProviderRateLimitError("429"))
    )
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)
    with pytest.raises(AllProvidersFailedError):
        await router.route_chat(db_session, [ChatMessage(role="user", content="Hello")])


@pytest.mark.asyncio
async def test_router_never_uses_paid_fallback_after_free_quota_exhausted(
    db_session, restore_providers, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "ALLOW_PAID_FALLBACK", False)

    # Set openrouter free limit to 1 and add a paid model for gemini
    free_cfg = (
        db_session.query(ModelConfiguration)
        .filter(ModelConfiguration.provider == "openrouter", ModelConfiguration.capability == "chat")
        .first()
    )
    free_cfg.daily_limit = 1
    db_session.add(
        ModelConfiguration(
            provider="gemini",
            model_id="paid-pro-model",
            capability="chat",
            tier="paid",
            priority=5,
            daily_limit=1000,
        )
    )
    # Disable other free providers for this test
    for row in db_session.query(ModelConfiguration).filter(
        ModelConfiguration.capability == "chat",
        ModelConfiguration.provider.in_(["gemini", "huggingface", "cohere"]),
        ModelConfiguration.tier == "free",
    ).all():
        row.is_enabled = False
    db_session.commit()

    openrouter_mock = MockAIProvider("openrouter", configured=True, reply_text="Free ok")
    paid_mock = MockAIProvider("gemini", configured=True, reply_text="SHOULD NOT BE CALLED")
    restore_providers.register(openrouter_mock)
    restore_providers.register(paid_mock)

    router = OmniRouter(registry=restore_providers)
    # First call succeeds within free quota
    first = await router.route_chat(db_session, [ChatMessage(role="user", content="First")])
    assert first.content == "Free ok"

    # Second call hits quota exhaustion and MUST NOT fall back to paid tier
    with pytest.raises(QuotaExhaustedError):
        await router.route_chat(db_session, [ChatMessage(role="user", content="Second")])
    assert len(paid_mock.calls) == 0


def test_parse_rate_limit_openrouter_daily_quota():
    provider = MockAIProvider("openrouter", configured=True)
    future_epoch_ms = int((time.time() + 7200) * 1000)
    resp = httpx.Response(
        status_code=429,
        json={
            "error": {
                "message": "Rate limit exceeded: free-models-per-day. Add credits to unlock more.",
                "code": 429,
                "metadata": {
                    "headers": {
                        "X-RateLimit-Limit": "50",
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(future_epoch_ms),
                    },
                    "provider_name": None,
                },
            }
        },
        request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
    )
    exc = httpx.HTTPStatusError("429 Too Many Requests", request=resp.request, response=resp)
    err = provider._map_http_error(exc, "nvidia/nemotron-3-ultra-550b-a55b:free")

    assert isinstance(err, ProviderRateLimitError)
    assert err.is_daily_quota is True
    assert err.scope_provider is True
    assert err.limit == 50
    assert err.remaining == 0
    assert err.retryable is False
    assert err.error_code == "daily_quota_exhausted"
    assert err.reset_after_seconds is not None
    assert 7000 <= err.reset_after_seconds <= 7250


def test_parse_rate_limit_temporary_retry_after():
    provider = MockAIProvider("gemini", configured=True)
    resp = httpx.Response(
        status_code=429,
        headers={"Retry-After": "30"},
        json={"error": {"message": "Too many requests per minute"}},
        request=httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/test"),
    )
    exc = httpx.HTTPStatusError("429 Too Many Requests", request=resp.request, response=resp)
    err = provider._map_http_error(exc, "gemini-3.1-flash-lite")

    assert isinstance(err, ProviderRateLimitError)
    assert err.is_daily_quota is False
    assert err.scope_provider is False
    assert err.reset_after_seconds == 30.0
    assert err.retryable is False
    assert err.error_code == "rate_limited"


@pytest.mark.asyncio
async def test_router_daily_quota_429_fails_over_and_skips_exhausted_provider(
    db_session, restore_providers
):
    # Ensure a second OpenRouter free model exists so we also verify provider-wide scoping
    db_session.add(
        ModelConfiguration(
            provider="openrouter",
            model_id="meta-llama/second-free-model:free",
            capability="chat",
            tier="free",
            priority=1,
            daily_limit=50,
        )
    )
    db_session.commit()

    primary = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderRateLimitError(
            "openrouter free-models-per-day limit=50 remaining=0",
            is_daily_quota=True,
            reset_after_seconds=3600.0,
            scope_provider=True,
            limit=50,
            remaining=0,
        ),
    )
    backup = MockAIProvider("gemini", configured=True, reply_text="Served by Gemini backup")
    restore_providers.register(primary)
    restore_providers.register(backup)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)

    # First call hits OpenRouter 429 daily quota, sets provider-wide cooldown, fails over to Gemini
    res1 = await router.route_chat(db_session, [ChatMessage(role="user", content="First message")])
    assert res1.provider == "gemini"
    assert res1.content == "Served by Gemini backup"
    assert len(primary.calls) == 1
    assert len(backup.calls) == 1
    cd = get_active_cooldown("openrouter", "meta-llama/second-free-model:free")
    assert cd is not None and cd[1] == "daily_quota"

    # Second call MUST skip all OpenRouter free models immediately without calling OpenRouter again
    res2 = await router.route_chat(db_session, [ChatMessage(role="user", content="Second message")])
    assert res2.provider == "gemini"
    assert len(primary.calls) == 1
    assert len(backup.calls) == 2


@pytest.mark.asyncio
async def test_router_daily_quota_cooldown_blocks_paid_fallback_and_raises_quota_error(
    db_session, restore_providers, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "ALLOW_PAID_FALLBACK", False)

    # Add a paid backup model and disable other free providers
    db_session.add(
        ModelConfiguration(
            provider="gemini",
            model_id="paid-model-only",
            capability="chat",
            tier="paid",
            priority=5,
            daily_limit=1000,
        )
    )
    for row in (
        db_session.query(ModelConfiguration)
        .filter(
            ModelConfiguration.capability == "chat",
            ModelConfiguration.provider.in_(["gemini", "huggingface", "cohere"]),
            ModelConfiguration.tier == "free",
        )
        .all()
    ):
        row.is_enabled = False
    db_session.commit()

    openrouter_mock = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderRateLimitError(
            "openrouter free-models-per-day limit=50 remaining=0",
            is_daily_quota=True,
            reset_after_seconds=3600.0,
            scope_provider=True,
            limit=50,
            remaining=0,
        ),
    )
    paid_mock = MockAIProvider("gemini", configured=True, reply_text="PAID SHOULD NEVER RUN")
    restore_providers.register(openrouter_mock)
    restore_providers.register(paid_mock)

    router = OmniRouter(registry=restore_providers)
    # First call hits OpenRouter 429 daily quota, sets cooldown, and fails without touching paid model
    with pytest.raises(AllProvidersFailedError):
        await router.route_chat(db_session, [ChatMessage(role="user", content="One")])
    assert len(openrouter_mock.calls) == 1
    assert len(paid_mock.calls) == 0

    # Subsequent call sees active daily quota cooldown, raises QuotaExhaustedError, and never calls paid or OpenRouter
    with pytest.raises(QuotaExhaustedError):
        await router.route_chat(db_session, [ChatMessage(role="user", content="Two")])
    assert len(openrouter_mock.calls) == 1
    assert len(paid_mock.calls) == 0


@pytest.mark.asyncio
async def test_router_temporary_rate_limit_cooldown_raises_all_providers_failed(
    db_session, restore_providers
):
    for row in (
        db_session.query(ModelConfiguration)
        .filter(
            ModelConfiguration.capability == "chat",
            ModelConfiguration.provider.in_(["gemini", "huggingface", "cohere"]),
        )
        .all()
    ):
        row.is_enabled = False
    db_session.commit()

    openrouter_mock = MockAIProvider("openrouter", configured=True, reply_text="Should skip")
    restore_providers.register(openrouter_mock)
    mark_cooldown("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", 45.0, is_daily_quota=False)

    # Also ensure any other openrouter chat models are disabled for strict assertion
    for row in (
        db_session.query(ModelConfiguration)
        .filter(
            ModelConfiguration.capability == "chat",
            ModelConfiguration.provider == "openrouter",
            ModelConfiguration.model_id != "nvidia/nemotron-3-ultra-550b-a55b:free",
        )
        .all()
    ):
        row.is_enabled = False
    db_session.commit()

    router = OmniRouter(registry=restore_providers)
    with pytest.raises(AllProvidersFailedError):
        await router.route_chat(db_session, [ChatMessage(role="user", content="Test")])
    assert len(openrouter_mock.calls) == 0


@pytest.mark.asyncio
async def test_router_gemini_timeout_fails_over_immediately_to_cohere_without_double_retry(
    db_session, restore_providers
):
    primary = MockAIProvider("openrouter", configured=True, error=ProviderRateLimitError(
        "openrouter free-models-per-day",
        is_daily_quota=True,
        reset_after_seconds=3600.0,
        scope_provider=True,
    ))
    gem_timeout = MockAIProvider("gemini", configured=True, error=ProviderTimeoutError("Gemini timed out"))
    hf_off = MockAIProvider("huggingface", configured=False)
    cohere_ok = MockAIProvider("cohere", configured=True, reply_text="Cohere answered cleanly")

    restore_providers.register(primary)
    restore_providers.register(gem_timeout)
    restore_providers.register(hf_off)
    restore_providers.register(cohere_ok)

    router = OmniRouter(registry=restore_providers)
    res = await router.route_chat(db_session, [ChatMessage(role="user", content="Hello")])
    assert res.provider == "cohere"
    assert res.content == "Cohere answered cleanly"
    assert len(primary.calls) == 1
    assert len(gem_timeout.calls) == 1  # Immediate failover; NO double timeout stall!
    assert len(cohere_ok.calls) == 1
