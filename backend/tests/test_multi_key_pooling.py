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
