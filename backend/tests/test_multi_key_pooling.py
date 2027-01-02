"""Tests for multi-key pooling & automatic key failover per provider."""

import pytest

from app.core.exceptions import ProviderRateLimitError
from app.database.models import ModelConfiguration, ProviderApiKey, ProviderConfiguration
from app.integrations.base import ChatMessage, ProviderChatResponse
from app.integrations.registry import ProviderRegistry
from app.router.omni_router import OmniRouter, clear_cooldowns, get_active_cooldown
from app.security.api_keys import (
    clear_dynamic_key_cache,
    encrypt_secret,
    get_dynamic_key_cooldown,
    get_effective_api_key,
    list_active_dynamic_key_ids,
    refresh_dynamic_key_cache,
)


class _MultiKeyMockProvider:
    name = "mockmulti"
    supports_tools = True

    def __init__(self, fail_key: str):
        self.fail_key = fail_key
        self.seen_keys: list[str] = []

    def is_configured(self) -> bool:
        return bool(get_effective_api_key(self.name))

    def supports_capability(self, capability: str) -> bool:
        return capability in ("chat", "code")

    async def generate_chat(self, *, messages, model_id, timeout_seconds=30, temperature=0.7, max_tokens=1000):
        key = get_effective_api_key(self.name)
        self.seen_keys.append(key)
        if key == self.fail_key:
            raise ProviderRateLimitError(
                internal_detail=f"rate limited for {key}",
                reset_after_seconds=60.0,
                is_daily_quota=False,
            )
        return ProviderChatResponse(
            content=f"ok-from-{key}",
            provider=self.name,
            model_id=model_id,
            tokens_in=5,
            tokens_out=5,
            latency_ms=10,
        )

    async def stream_chat(self, *, messages, model_id, timeout_seconds=30, temperature=0.7, max_tokens=1000):
        resp = await self.generate_chat(
            messages=messages,
            model_id=model_id,
            timeout_seconds=timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        yield {"type": "chunk", "text": resp.content}
        yield {"type": "done", "response": resp}

    async def generate_with_tools(self, *, messages, tools, model_id, timeout_seconds=30, temperature=0.7, max_tokens=1000):
        return await self.generate_chat(
            messages=messages,
            model_id=model_id,
            timeout_seconds=timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
        )


def _seed_pool(db_session, *, user_id: str, key1: str, key2: str):
    if not db_session.query(ProviderConfiguration).filter_by(slug="mockmulti").first():
        db_session.add(
            ProviderConfiguration(
                slug="mockmulti",
                display_name="Mock Multi",
                adapter_type="openai_compatible",
                base_url="https://example.invalid/v1",
                capabilities=["chat", "code"],
                requires_api_key=True,
                is_enabled=True,
            )
        )
    if not db_session.query(ModelConfiguration).filter_by(provider="mockmulti", model_id="m-1").first():
        db_session.add(
            ModelConfiguration(
                provider="mockmulti",
                model_id="m-1",
                capability="chat",
                tier="free",
                priority=1,
                is_enabled=True,
            )
        )
    r1 = ProviderApiKey(
        label="Key 1",
        provider="mockmulti",
        encrypted_key=encrypt_secret(key1),
        key_mask="k1...1",
        capabilities=["chat", "code"],
        is_active=True,
        created_by_user_id=user_id,
    )
    r2 = ProviderApiKey(
        label="Key 2",
        provider="mockmulti",
        encrypted_key=encrypt_secret(key2),
        key_mask="k2...2",
        capabilities=["chat", "code"],
        is_active=True,
        created_by_user_id=user_id,
    )
    db_session.add_all([r1, r2])
    db_session.commit()
    db_session.refresh(r1)
    db_session.refresh(r2)
    refresh_dynamic_key_cache(db_session)
    return r1, r2


@pytest.mark.asyncio
async def test_omni_router_rotates_to_second_key_on_rate_limit(db_session):
    clear_cooldowns()
    clear_dynamic_key_cache()
    k1, k2 = _seed_pool(db_session, user_id="pool-user-a", key1="sk-first-111111", key2="sk-second-222222")
    ordered_ids = list_active_dynamic_key_ids("mockmulti", user_id="pool-user-a", capability="chat")
    assert set(ordered_ids) == {k1.id, k2.id}

    # Fail whichever key is tried first
    first_id = ordered_ids[0]
    first_secret = "sk-first-111111" if first_id == k1.id else "sk-second-222222"
    second_secret = "sk-second-222222" if first_id == k1.id else "sk-first-111111"

    reg = ProviderRegistry()
    mock_prov = _MultiKeyMockProvider(fail_key=first_secret)
    reg.register(mock_prov)
    router = OmniRouter(registry=reg)

    resp = await router.route_chat(
        db_session,
        messages=[ChatMessage(role="user", content="hi")],
        capability="chat",
        user_id="pool-user-a",
    )
    assert resp.content == f"ok-from-{second_secret}"
    assert mock_prov.seen_keys == [first_secret, second_secret]
    # Only the failed key is cooled down, NOT the whole provider/model
    assert get_dynamic_key_cooldown(first_id) is not None
    assert get_active_cooldown("mockmulti", "m-1") is None

    # Subsequent streaming call skips the cooled key automatically
    chunks = []
    async for evt in router.route_chat_stream(
        db_session,
        messages=[ChatMessage(role="user", content="stream hi")],
        capability="chat",
        user_id="pool-user-a",
    ):
        if evt["type"] == "chunk":
            chunks.append(evt["text"])
    assert "".join(chunks) == f"ok-from-{second_secret}"
    assert mock_prov.seen_keys[-1] == second_secret

    # Tool routing also uses the healthy remaining key
    tool_resp = await router.route_with_tools(
        db_session,
        messages=[ChatMessage(role="user", content="tool hi")],
        tools=[],
        capability="chat",
        user_id="pool-user-a",
    )
    assert tool_resp.content == f"ok-from-{second_secret}"
    assert list_active_dynamic_key_ids("mockmulti", user_id="other-user", capability="chat") == []
    clear_cooldowns()
    clear_dynamic_key_cache()


class _PerModelRateLimitMockProvider:
    name = "mocksingle"
    supports_tools = True

    def __init__(
        self,
        *,
        fail_model: str | None = None,
        fail_exc: Exception | None = None,
    ):
        self.fail_model = fail_model
        self.fail_exc = fail_exc
        self.seen_models: list[str] = []

    def is_configured(self) -> bool:
        return bool(get_effective_api_key(self.name))

    def supports_capability(self, capability: str) -> bool:
        return capability in ("chat", "code")

    async def generate_chat(self, *, messages, model_id, timeout_seconds=30, temperature=0.7, max_tokens=1000):
        self.seen_models.append(model_id)
        if self.fail_exc is not None and (self.fail_model is None or model_id == self.fail_model):
            raise self.fail_exc
        return ProviderChatResponse(
            content=f"ok-from-{model_id}",
            provider=self.name,
            model_id=model_id,
            tokens_in=5,
            tokens_out=5,
            latency_ms=10,
        )

    async def stream_chat(self, *, messages, model_id, timeout_seconds=30, temperature=0.7, max_tokens=1000):
        resp = await self.generate_chat(
            messages=messages,
            model_id=model_id,
            timeout_seconds=timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        yield {"type": "chunk", "text": resp.content}
        yield {"type": "done", "response": resp}

    async def generate_with_tools(self, *, messages, tools, model_id, timeout_seconds=30, temperature=0.7, max_tokens=1000):
        return await self.generate_chat(
            messages=messages,
            model_id=model_id,
            timeout_seconds=timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
        )


def _seed_single_key_multi_model(db_session, *, user_id: str):
    if not db_session.query(ProviderConfiguration).filter_by(slug="mocksingle").first():
        db_session.add(
            ProviderConfiguration(
                slug="mocksingle",
                display_name="Mock Single",
                adapter_type="openai_compatible",
                base_url="https://example.invalid/v1",
                capabilities=["chat", "code"],
                requires_api_key=True,
                is_enabled=True,
            )
        )
    db_session.query(ModelConfiguration).filter(ModelConfiguration.capability.in_(("code", "chat"))).delete()
    db_session.add_all(
        [
            ModelConfiguration(
                provider="mocksingle",
                model_id="m-primary",
                capability="code",
                tier="free",
                priority=1,
                is_enabled=True,
            ),
            ModelConfiguration(
                provider="mocksingle",
                model_id="m-backup",
                capability="code",
                tier="free",
                priority=2,
                is_enabled=True,
            ),
        ]
    )
    key = ProviderApiKey(
        label="Only Key",
        provider="mocksingle",
        encrypted_key=encrypt_secret("sk-only-key-999999"),
        key_mask="sk-only...9999",
        capabilities=["chat", "code"],
        is_active=True,
        created_by_user_id=user_id,
    )
    db_session.add(key)
    db_session.commit()
    db_session.refresh(key)
    refresh_dynamic_key_cache(db_session)
    return key


@pytest.mark.asyncio
async def test_single_key_per_model_daily_quota_does_not_block_sibling_model(db_session):
    clear_cooldowns()
    clear_dynamic_key_cache()
    key = _seed_single_key_multi_model(db_session, user_id="single-user-1")

    reg = ProviderRegistry()
    mock_prov = _PerModelRateLimitMockProvider(
        fail_model="m-primary",
        fail_exc=ProviderRateLimitError(
            internal_detail="model daily quota exhausted",
            is_daily_quota=True,
            scope_provider=False,
            reset_after_seconds=3600.0,
        ),
    )
    reg.register(mock_prov)
    router = OmniRouter(registry=reg)

    # Tool routing fails over from m-primary to m-backup using the SAME single key
    resp = await router.route_with_tools(
        db_session,
        messages=[ChatMessage(role="user", content="change theme")],
        tools=[],
        capability="code",
        user_id="single-user-1",
    )
    assert resp.model_id == "m-backup"
    assert mock_prov.seen_models == ["m-primary", "m-backup"]
    assert get_active_cooldown("mocksingle", "m-primary") is not None
    assert get_active_cooldown("mocksingle", "m-backup") is None
    assert get_dynamic_key_cooldown(key.id) is None

    # Subsequent route_chat skips cooled m-primary and still succeeds on m-backup
    resp2 = await router.route_chat(
        db_session,
        messages=[ChatMessage(role="user", content="hi")],
        capability="code",
        user_id="single-user-1",
    )
    assert resp2.model_id == "m-backup"
    clear_cooldowns()
    clear_dynamic_key_cache()


@pytest.mark.asyncio
async def test_single_key_provider_scoped_cooldown_and_zero_attempt_error_types(db_session):
    from app.core.exceptions import AllProvidersFailedError, ProviderError, QuotaExhaustedError
    from app.security.api_keys import mark_dynamic_key_cooldown

    clear_cooldowns()
    clear_dynamic_key_cache()
    key = _seed_single_key_multi_model(db_session, user_id="single-user-2")

    # 1. Provider-scoped daily quota DOES cool down the key
    reg = ProviderRegistry()
    mock_prov = _PerModelRateLimitMockProvider(
        fail_model="m-primary",
        fail_exc=ProviderRateLimitError(
            internal_detail="free-models-per-day exceeded",
            is_daily_quota=True,
            scope_provider=True,
            reset_after_seconds=3600.0,
        ),
    )
    reg.register(mock_prov)
    router = OmniRouter(registry=reg)
    with pytest.raises(AllProvidersFailedError):
        await router.route_with_tools(
            db_session,
            messages=[ChatMessage(role="user", content="hi")],
            tools=[],
            capability="code",
            user_id="single-user-2",
        )
    assert get_dynamic_key_cooldown(key.id) is not None

    # 2. Next call with zero actual attempts raises QuotaExhaustedError (not generic unreachable)
    clear_cooldowns()
    mark_dynamic_key_cooldown(key.id, 300.0, reason="daily_quota")
    with pytest.raises(QuotaExhaustedError):
        await router.route_with_tools(
            db_session,
            messages=[ChatMessage(role="user", content="hi")],
            tools=[],
            capability="code",
            user_id="single-user-2",
        )

    # 3. Temporary rate-limit cooldown with zero attempts gives accurate rate-limit message
    clear_cooldowns()
    mark_dynamic_key_cooldown(key.id, 60.0, reason="rate_limit")
    with pytest.raises(AllProvidersFailedError) as exc_info:
        await router.route_with_tools(
            db_session,
            messages=[ChatMessage(role="user", content="hi")],
            tools=[],
            capability="code",
            user_id="single-user-2",
        )
    assert "rate limit" in exc_info.value.message.lower()

    # 4. Auth error DOES cool down even a single key
    clear_cooldowns()
    auth_prov = _PerModelRateLimitMockProvider(
        fail_model=None,
        fail_exc=ProviderError(
            error_code="invalid_api_key",
            internal_detail="401 invalid key",
            retryable=False,
        ),
    )
    reg.register(auth_prov)
    with pytest.raises(AllProvidersFailedError):
        await router.route_chat(
            db_session,
            messages=[ChatMessage(role="user", content="hi")],
            capability="code",
            user_id="single-user-2",
        )
    assert get_dynamic_key_cooldown(key.id) is not None
    clear_cooldowns()
    clear_dynamic_key_cache()
