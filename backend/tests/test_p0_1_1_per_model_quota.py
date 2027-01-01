"""P0-1.1: Per-model daily quota isolation regression tests.

Proves that:
1. One high-volume model (e.g. gemini-3.1-flash-lite) exceeding its daily limit
   or another model's limit does NOT lock out gemini-2.5-pro on the same provider.
2. A model exceeding its own daily limit IS still blocked.
3. Different providers remain isolated.
4. Missing, empty, or whitespace-only model_id falls back safely to provider-wide counting.
5. Failed usage records (success=False) do not consume quota, and daily_limit <= 0 blocks.
"""

import pytest

from app.core.exceptions import QuotaExhaustedError
from app.database.models import ModelConfiguration, UsageRecord
from app.integrations.base import ChatMessage
from app.router.omni_router import OmniRouter
from app.router.quota import QuotaTracker, today_utc_str
from tests.conftest import MockAIProvider


def _seed_usage(db, provider: str, model_id: str, count: int, *, success: bool = True, capability: str = "code"):
    day = today_utc_str()
    for _ in range(count):
        db.add(
            UsageRecord(
                provider=provider,
                model_id=model_id,
                capability=capability,
                tier="free",
                usage_date=day,
                tokens_in=10,
                tokens_out=20,
                success=success,
            )
        )
    db.commit()


def _upsert_model(db, *, provider: str, model_id: str, capability: str, priority: int, daily_limit: int, tier: str = "free"):
    existing = (
        db.query(ModelConfiguration)
        .filter(
            ModelConfiguration.provider == provider,
            ModelConfiguration.model_id == model_id,
            ModelConfiguration.capability == capability,
        )
        .first()
    )
    if existing:
        existing.priority = priority
        existing.daily_limit = daily_limit
        existing.is_enabled = True
        existing.tier = tier
    else:
        db.add(
            ModelConfiguration(
                provider=provider,
                model_id=model_id,
                capability=capability,
                priority=priority,
                daily_limit=daily_limit,
                is_enabled=True,
                tier=tier,
            )
        )
    db.commit()


@pytest.mark.asyncio
async def test_flash_lite_exhaustion_does_not_block_gemini_25_pro(db_session, restore_providers):
    # Ensure isolated test routing rows for code
    db_session.query(ModelConfiguration).filter(ModelConfiguration.capability == "code").delete()
    db_session.commit()
    _upsert_model(db_session, provider="gemini", model_id="gemini-2.5-pro", capability="code", priority=1, daily_limit=100)
    _upsert_model(db_session, provider="gemini", model_id="gemini-3.1-flash-lite", capability="code", priority=2, daily_limit=5)

    # Simulate flash-lite exhausting its own limit (and even exceeding 2.5-pro's limit in a high-volume case)
    _seed_usage(db_session, "gemini", "gemini-3.1-flash-lite", 120)

    gemini_mock = MockAIProvider("gemini", configured=True, reply_text="ok from pro")
    restore_providers.register(gemini_mock)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)
    eligible, had_configured, had_quota, _ = router._select_eligible(db_session, "code")
    eligible_ids = [c.model_id for c in eligible]
    assert had_configured is True
    assert had_quota is True  # flash-lite WAS skipped for quota exhaustion
    assert "gemini-2.5-pro" in eligible_ids
    assert "gemini-3.1-flash-lite" not in eligible_ids

    resp = await router.route_chat(
        db_session,
        [ChatMessage(role="user", content="Write a function")],
        capability="code",
    )
    assert resp.model_id == "gemini-2.5-pro"
    assert gemini_mock.calls[-1]["model_id"] == "gemini-2.5-pro"


@pytest.mark.asyncio
async def test_model_exceeding_own_limit_is_still_blocked(db_session, restore_providers):
    db_session.query(ModelConfiguration).filter(ModelConfiguration.capability.in_(("code", "chat"))).delete()
    db_session.commit()
    _upsert_model(db_session, provider="gemini", model_id="gemini-2.5-pro", capability="code", priority=1, daily_limit=3)
    _seed_usage(db_session, "gemini", "gemini-2.5-pro", 3)

    restore_providers.register(MockAIProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)
    with pytest.raises(QuotaExhaustedError):
        await router.route_chat(
            db_session,
            [ChatMessage(role="user", content="Write code")],
            capability="code",
        )


def test_different_providers_remain_isolated(db_session):
    tracker = QuotaTracker()
    _seed_usage(db_session, "gemini", "gemini-2.5-pro", 10)
    _seed_usage(db_session, "openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", 2)

    assert tracker.has_quota(db_session, "gemini", 10, model_id="gemini-2.5-pro") is False
    assert tracker.has_quota(db_session, "openrouter", 10, model_id="nvidia/nemotron-3-ultra-550b-a55b:free") is True
    assert tracker.has_quota(db_session, "openrouter", 10, model_id="gemini-2.5-pro") is True


def test_missing_or_blank_model_id_uses_provider_wide_quota(db_session):
    tracker = QuotaTracker()
    _seed_usage(db_session, "gemini", "gemini-3.1-flash-lite", 4)
    _seed_usage(db_session, "gemini", "gemini-2.5-flash", 2)
    # Failed rows must NOT count toward quota
    _seed_usage(db_session, "gemini", "gemini-2.5-pro", 5, success=False)

    # Provider-wide successful count = 6
    assert tracker.get_daily_count(db_session, "gemini") == 6
    assert tracker.get_daily_count(db_session, "gemini", model_id=None) == 6
    assert tracker.get_daily_count(db_session, "gemini", model_id="") == 6
    assert tracker.get_daily_count(db_session, "gemini", model_id="   ") == 6

    # Provider-wide quota check blocks at limit=6 for missing/blank/whitespace model_id
    assert tracker.has_quota(db_session, "gemini", 6, model_id=None) is False
    assert tracker.has_quota(db_session, "gemini", 6, model_id="") is False
    assert tracker.has_quota(db_session, "gemini", 6, model_id="   ") is False
    assert tracker.has_quota(db_session, "gemini", 7, model_id=None) is True

    # Per-model counts remain strictly isolated
    assert tracker.get_daily_count(db_session, "gemini", model_id="gemini-2.5-pro") == 0
    assert tracker.get_daily_count(db_session, "gemini", model_id=" gemini-3.1-flash-lite ") == 4
    assert tracker.has_quota(db_session, "gemini", 0, model_id="gemini-2.5-pro") is False
    assert tracker.has_quota(db_session, "gemini", 1, model_id="gemini-2.5-pro") is True
