import pytest
from app.core.exceptions import ProviderRateLimitError
from app.integrations.base import ProviderChatResponse
from app.router.model_metadata import (
    clear_context_limit_cache,
    compute_token_status,
    set_cached_context_limit,
)
from tests.conftest import MockAIProvider, register_and_login


def test_compute_token_status_uses_provider_reported_values():
    snap = compute_token_status(
        provider="gemini",
        model_id="gemini-3.1-flash-lite",
        input_tokens=120,
        output_tokens=45,
        total_tokens=165,
        context_limit=1048576,
        latency_ms=812,
        status="active",
        usage_source="provider_reported",
    )
    assert snap["input_tokens"] == 120
    assert snap["output_tokens"] == 45
    assert snap["total_tokens"] == 165
    assert snap["total_tokens_calculated"] is False
    assert snap["remaining_context_tokens"] == 1048576 - 120
    assert snap["context_usage_percent"] == round((120 / 1048576) * 100.0, 4)
    assert snap["latency_ms"] == 812


def test_compute_token_status_calculates_total_only_when_absent():
    snap = compute_token_status(
        provider="cohere",
        model_id="command-a-03-2025",
        input_tokens=50,
        output_tokens=20,
        total_tokens=None,
        context_limit=288000,
        latency_ms=640,
        status="active",
        usage_source="provider_reported",
    )
    assert snap["total_tokens"] == 70
    assert snap["total_tokens_calculated"] is True
    assert snap["remaining_context_tokens"] == 288000 - 50


def test_compute_token_status_missing_usage_and_unknown_context():
    snap = compute_token_status(
        provider="custom",
        model_id="unknown-model",
        input_tokens=None,
        output_tokens=None,
        total_tokens=None,
        context_limit=None,
        latency_ms=300,
        status="active",
        usage_source="unavailable",
    )
    assert snap["input_tokens"] is None
    assert snap["output_tokens"] is None
    assert snap["total_tokens"] is None
    assert snap["context_limit"] is None
    assert snap["remaining_context_tokens"] is None
    assert snap["context_usage_percent"] is None


def test_chat_endpoint_returns_failover_and_persists_status(client, restore_providers):
    clear_context_limit_cache()
    set_cached_context_limit("gemini", "gemini-3.1-flash-lite", 1048576)

    p1 = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderRateLimitError("429 quota", is_daily_quota=True, reset_after_seconds=3600.0, scope_provider=True),
    )

    class TokenGemini(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content="Hello!",
                provider=self.name,
                model_id=model_id,
                tokens_in=34,
                tokens_out=12,
                total_tokens=46,
                latency_ms=420,
            )

    p2 = TokenGemini("gemini", configured=True)
    restore_providers.register(p1)
    restore_providers.register(p2)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    # Auth check on status endpoint
    assert client.get("/api/v1/conversations/fake-id/status").status_code == 401

    headers, _ = register_and_login(client, "statusqa@example.com")
    conv = client.post("/api/v1/conversations", json={"title": "Status QA"}, headers=headers).json()
    res = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"content": "Hi there"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    ms = res.json()["model_status"]
    assert ms is not None
    assert ms["provider"] == "gemini"
    assert ms["model_id"] == "gemini-3.1-flash-lite"
    assert ms["input_tokens"] == 34
    assert ms["output_tokens"] == 12
    assert ms["total_tokens"] == 46
    assert ms["context_limit"] == 1048576
    assert ms["remaining_context_tokens"] == 1048576 - 34
    assert ms["latency_ms"] == 420
    assert ms["status"] == "active"
    assert any(h["provider"] == "openrouter" and h["status"] == "failed" for h in ms["failover_history"])
    assert any(h["provider"] == "gemini" and h["status"] == "success" for h in ms["failover_history"])

    # Status endpoint restores exact same persisted snapshot!
    st = client.get(f"/api/v1/conversations/{conv['id']}/status", headers=headers)
    assert st.status_code == 200
    assert st.json()["provider"] == "gemini"
    assert st.json()["total_tokens"] == 46
    assert st.json()["used_tokens"] == 46
    clear_context_limit_cache()


def test_new_conversation_never_inherits_previous_tokens(client, db_session, restore_providers):
    from app.database.models import UsageRecord

    clear_context_limit_cache()
    set_cached_context_limit("gemini", "gemini-3.1-flash-lite", 1048576)

    class CountingGemini(MockAIProvider):
        def __init__(self):
            super().__init__("gemini", configured=True)
            self.calls = 0

        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            self.calls += 1
            if self.calls == 1:
                return ProviderChatResponse(
                    content="First answer", provider="gemini", model_id=model_id,
                    tokens_in=100, tokens_out=25, total_tokens=125, latency_ms=200,
                )
            if self.calls == 2:
                return ProviderChatResponse(
                    content="Second answer in conv 1", provider="gemini", model_id=model_id,
                    tokens_in=180, tokens_out=40, total_tokens=220, latency_ms=250,
                )
            return ProviderChatResponse(
                content="Fresh answer in conv 2", provider="gemini", model_id=model_id,
                tokens_in=30, tokens_out=10, total_tokens=40, latency_ms=150,
            )

    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(CountingGemini())
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    headers, _ = register_and_login(client, "conv_iso_qa@example.com")
    user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]

    # Seed a legacy global UsageRecord with conversation_id=None to verify it NEVER leaks
    db_session.add(UsageRecord(
        user_id=user_id,
        conversation_id=None,
        task_id=None,
        provider="gemini",
        model_id="gemini-3.1-flash-lite",
        capability="chat",
        tier="free",
        usage_date="2026-12-22",
        tokens_in=9999,
        tokens_out=1111,
        latency_ms=500,
        success=True,
    ))
    db_session.commit()

    # 1. Conversation A — two turns (cumulative total = (100+180) + (25+40) = 345)
    #    remaining context uses latest turn context usage (180), NOT cumulative 345
    conv_a = client.post("/api/v1/conversations", json={"title": "Conv A"}, headers=headers).json()
    res_a1 = client.post(f"/api/v1/conversations/{conv_a['id']}/messages", json={"content": "Turn 1"}, headers=headers)
    assert res_a1.status_code == 200
    assert res_a1.json()["model_status"]["total_tokens"] == 125
    assert res_a1.json()["model_status"]["remaining_context_tokens"] == 1048576 - 100

    res_a2 = client.post(f"/api/v1/conversations/{conv_a['id']}/messages", json={"content": "Turn 2"}, headers=headers)
    assert res_a2.status_code == 200
    ms_a2 = res_a2.json()["model_status"]
    assert ms_a2["input_tokens"] == 280
    assert ms_a2["output_tokens"] == 65
    assert ms_a2["used_tokens"] == 345
    assert ms_a2["total_tokens"] == 345
    assert ms_a2["current_context_usage"] == 180
    assert ms_a2["remaining_context_tokens"] == 1048576 - 180

    # 2. Create multiple NEW empty conversations — every one must start at 0 with NO model & NO leaked tokens!
    for idx in range(3):
        empty_conv = client.post("/api/v1/conversations", json={"title": f"Empty {idx}"}, headers=headers).json()
        st_empty = client.get(f"/api/v1/conversations/{empty_conv['id']}/status", headers=headers)
        assert st_empty.status_code == 200
        body = st_empty.json()
        assert body["conversation_id"] == empty_conv["id"]
        assert body["model_id"] is None
        assert body["provider"] is None
        assert body["used_tokens"] == 0
        assert body["total_tokens"] == 0
        assert body["input_tokens"] == 0
        assert body["output_tokens"] == 0
        assert body["remaining_context_tokens"] is None
        assert body["status"] == "idle"
        assert body["usage_source"] == "empty"

    # 3. Send a message in Conv B — must ONLY reflect Conv B's own 40 tokens
    conv_b = client.post("/api/v1/conversations", json={"title": "Conv B"}, headers=headers).json()
    res_b1 = client.post(f"/api/v1/conversations/{conv_b['id']}/messages", json={"content": "Fresh chat"}, headers=headers)
    assert res_b1.status_code == 200
    ms_b = res_b1.json()["model_status"]
    assert ms_b["conversation_id"] == conv_b["id"]
    assert ms_b["input_tokens"] == 30
    assert ms_b["output_tokens"] == 10
    assert ms_b["total_tokens"] == 40
    assert ms_b["remaining_context_tokens"] == 1048576 - 30

    # 4. Switch back to Conv A — original cumulative 345 tokens untouched (no double count!)
    st_a_back = client.get(f"/api/v1/conversations/{conv_a['id']}/status", headers=headers).json()
    assert st_a_back["total_tokens"] == 345
    assert st_a_back["input_tokens"] == 280
    assert st_a_back["output_tokens"] == 65
    assert st_a_back["remaining_context_tokens"] == 1048576 - 180

    # 5. Re-fetching Conv B stays at 40 tokens
    st_b_back = client.get(f"/api/v1/conversations/{conv_b['id']}/status", headers=headers).json()
    assert st_b_back["total_tokens"] == 40
    assert st_b_back["remaining_context_tokens"] == 1048576 - 30
    clear_context_limit_cache()


def test_no_double_counting_and_legacy_task_fallback(client, db_session, restore_providers):
    from app.database.models import Task, UsageRecord

    clear_context_limit_cache()
    set_cached_context_limit("gemini", "gemini-3.1-flash-lite", 1048576)

    headers, _ = register_and_login(client, "nodouble_qa@example.com")
    user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    conv = client.post("/api/v1/conversations", json={"title": "Legacy + Linked"}, headers=headers).json()

    # Legacy pre-migration parent task (NO linked UsageRecord)
    t_legacy = Task(
        user_id=user_id,
        conversation_id=conv["id"],
        title="Legacy turn",
        description="hi",
        status="completed",
        checkpoint_json={
            "model_status": {
                "provider": "gemini",
                "model_id": "gemini-3.1-flash-lite",
                "input_tokens": 50,
                "output_tokens": 20,
                "total_tokens": 70,
                "status": "active",
            }
        },
    )
    # Modern parent task WITH linked UsageRecord AND checkpoint_json["model_status"]
    t_linked = Task(
        user_id=user_id,
        conversation_id=conv["id"],
        title="Linked turn",
        description="hello",
        status="completed",
        checkpoint_json={
            "model_status": {
                "provider": "gemini",
                "model_id": "gemini-3.1-flash-lite",
                "input_tokens": 80,
                "output_tokens": 30,
                "total_tokens": 110,
                "status": "active",
            }
        },
    )
    db_session.add_all([t_legacy, t_linked])
    db_session.commit()
    db_session.refresh(t_linked)

    # Linked UsageRecord (success=True) + failed failover UsageRecord (success=False)
    db_session.add(UsageRecord(
        user_id=user_id,
        conversation_id=conv["id"],
        task_id=t_linked.id,
        provider="openrouter",
        model_id="nvidia/nemotron:free",
        capability="chat",
        tier="free",
        usage_date="2026-12-22",
        tokens_in=500,
        tokens_out=500,
        latency_ms=100,
        success=False,
        error_code="rate_limit",
    ))
    db_session.add(UsageRecord(
        user_id=user_id,
        conversation_id=conv["id"],
        task_id=t_linked.id,
        provider="gemini",
        model_id="gemini-3.1-flash-lite",
        capability="chat",
        tier="free",
        usage_date="2026-12-22",
        tokens_in=80,
        tokens_out=30,
        latency_ms=210,
        success=True,
    ))
    db_session.commit()

    st = client.get(f"/api/v1/conversations/{conv['id']}/status", headers=headers)
    assert st.status_code == 200
    data = st.json()
    # Legacy (50+20=70) + Linked (80+30=110) = 180 (NOT 290, NOT 1180!)
    assert data["input_tokens"] == 130
    assert data["output_tokens"] == 50
    assert data["total_tokens"] == 180
    assert data["used_tokens"] == 180
    assert data["remaining_context_tokens"] == 1048576 - 80
    clear_context_limit_cache()


def test_missing_provider_usage_stays_unavailable_not_zero(client, restore_providers):
    clear_context_limit_cache()
    set_cached_context_limit("gemini", "gemini-3.1-flash-lite", 1048576)

    class NoUsageGemini(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content="Answer without usage",
                provider="gemini",
                model_id=model_id,
                tokens_in=None,
                tokens_out=None,
                total_tokens=None,
                latency_ms=190,
            )

    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(NoUsageGemini("gemini", configured=True))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    headers, _ = register_and_login(client, "nousage_qa@example.com")
    conv = client.post("/api/v1/conversations", json={"title": "No Usage"}, headers=headers).json()
    res = client.post(f"/api/v1/conversations/{conv['id']}/messages", json={"content": "Hi"}, headers=headers)
    assert res.status_code == 200
    ms = res.json()["model_status"]
    assert ms["model_id"] == "gemini-3.1-flash-lite"
    assert ms["total_tokens"] is None
    assert ms["used_tokens"] is None
    assert ms["remaining_context_tokens"] is None
    assert ms["usage_source"] == "unavailable"
    clear_context_limit_cache()


def test_dynamic_model_routing_live_usage_and_active_highlight(client, restore_providers):
    from app.core.config import get_settings

    or_chat_model = get_settings().OPENROUTER_FREE_CHAT_MODEL
    gem_chat_model = get_settings().GEMINI_FREE_CHAT_MODEL
    clear_context_limit_cache()
    set_cached_context_limit("openrouter", or_chat_model, 131072)
    set_cached_context_limit("gemini", gem_chat_model, 1048576)

    class FailoverSwitchOpenRouter(MockAIProvider):
        def __init__(self):
            super().__init__("openrouter", configured=True)
            self.fail_now = False

        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            if self.fail_now:
                raise ProviderRateLimitError(
                    "429 daily limit", is_daily_quota=True, reset_after_seconds=3600.0, scope_provider=True
                )
            return ProviderChatResponse(
                content="OpenRouter ok", provider="openrouter", model_id=model_id,
                tokens_in=150, tokens_out=50, total_tokens=200, latency_ms=210,
            )

    class UsageGemini(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content="Gemini failover ok", provider="gemini", model_id=model_id,
                tokens_in=80, tokens_out=20, total_tokens=100, latency_ms=190,
            )

    or_prov = FailoverSwitchOpenRouter()
    restore_providers.register(or_prov)
    restore_providers.register(UsageGemini("gemini", configured=True))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    headers_a, _ = register_and_login(client, "routing_a@example.com")
    headers_b, _ = register_and_login(client, "routing_b@example.com")

    # 1. New Chat (no conversation_id): NO model highlighted (not even priority 1!), 0 used
    ov_empty = client.get("/api/v1/api-keys", headers=headers_a).json()
    assert ov_empty["active_model"] is None
    assert not any(m["is_currently_using"] for m in ov_empty["models"])
    or_empty = next(
        m for m in ov_empty["models"]
        if m["provider"] == "openrouter" and m["capability"] == "chat"
    )
    assert or_empty["context_limit"] == 131072
    assert or_empty["used_tokens"] == 0
    assert or_empty["remaining_tokens"] == 131072
    assert or_empty["usage_percent"] == 0.0

    # Non-LLM model stays honestly unavailable for context tokens
    tts_row = next(m for m in ov_empty["models"] if m["capability"] == "tts")
    assert tts_row["context_limit"] is None
    assert tts_row["used_tokens"] is None
    assert tts_row["remaining_tokens"] is None
    assert tts_row["is_currently_using"] is False

    # 2. Conv A: OpenRouter succeeds (200 tokens) -> OpenRouter chat row highlighted!
    conv_a = client.post("/api/v1/conversations", json={"title": "Conv A"}, headers=headers_a).json()
    assert client.post(
        f"/api/v1/conversations/{conv_a['id']}/messages",
        json={"content": "Say hi"},
        headers=headers_a,
    ).status_code == 200

    ov_a = client.get(f"/api/v1/api-keys?conversation_id={conv_a['id']}", headers=headers_a).json()
    assert ov_a["active_model"]["provider"] == "openrouter"
    or_a = next(m for m in ov_a["models"] if m["provider"] == "openrouter" and m["capability"] == "chat")
    gem_a = next(m for m in ov_a["models"] if m["provider"] == "gemini" and m["capability"] == "chat")
    assert or_a["is_currently_using"] is True
    assert or_a["used_tokens"] == 200
    assert or_a["remaining_tokens"] == 131072 - 200
    assert gem_a["is_currently_using"] is False
    assert gem_a["used_tokens"] == 0

    # 3. Conv B: OpenRouter fails (429) -> Gemini succeeds (100 tokens) -> GEMINI highlighted, NOT OpenRouter!
    or_prov.fail_now = True
    conv_b = client.post("/api/v1/conversations", json={"title": "Conv B"}, headers=headers_a).json()
    assert client.post(
        f"/api/v1/conversations/{conv_b['id']}/messages",
        json={"content": "Failover please"},
        headers=headers_a,
    ).status_code == 200

    ov_b = client.get(f"/api/v1/api-keys?conversation_id={conv_b['id']}", headers=headers_a).json()
    assert ov_b["active_model"]["provider"] == "gemini"
    or_b = next(m for m in ov_b["models"] if m["provider"] == "openrouter" and m["capability"] == "chat")
    gem_b = next(m for m in ov_b["models"] if m["provider"] == "gemini" and m["capability"] == "chat")
    assert or_b["is_currently_using"] is False
    assert or_b["used_tokens"] == 0  # failed attempt NOT counted!
    assert gem_b["is_currently_using"] is True
    assert gem_b["used_tokens"] == 100
    assert gem_b["remaining_tokens"] == 1048576 - 100

    # 4. Conv A remains completely isolated (still OpenRouter 200 tokens)
    ov_a_again = client.get(f"/api/v1/api-keys?conversation_id={conv_a['id']}", headers=headers_a).json()
    assert ov_a_again["active_model"]["provider"] == "openrouter"
    or_a_again = next(m for m in ov_a_again["models"] if m["provider"] == "openrouter" and m["capability"] == "chat")
    assert or_a_again["used_tokens"] == 200

    # 5. Cross-user isolation: User B passing Conv A's ID gets ZERO usage & NO active model
    ov_cross = client.get(f"/api/v1/api-keys?conversation_id={conv_a['id']}", headers=headers_b).json()
    assert ov_cross["active_model"] is None
    assert not any(m["is_currently_using"] for m in ov_cross["models"])
    assert ov_cross["conversation_id"] is None

    clear_context_limit_cache()


def test_colour_coded_model_availability_statuses(client, db_session, restore_providers):
    from datetime import datetime, timezone
    from app.core.config import get_settings
    from app.database.models import UsageRecord
    from app.router.omni_router import clear_cooldowns, mark_cooldown

    clear_cooldowns()
    clear_context_limit_cache()
    set_cached_context_limit("openrouter", get_settings().OPENROUTER_FREE_CHAT_MODEL, 1000000)
    set_cached_context_limit("gemini", get_settings().GEMINI_FREE_CHAT_MODEL, 1048576)

    restore_providers.register(MockAIProvider("openrouter", configured=True))
    restore_providers.register(MockAIProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=True))

    from app.database.models import User

    headers, _ = register_and_login(client, "avail_qa@example.com")
    user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    admin_user = db_session.query(User).filter(User.id == user_id).first()
    admin_user.role = "admin"
    db_session.commit()

    # 1. Available unused models -> YELLOW ("ready"), NOT green and NOT red!
    ov1 = client.get("/api/v1/api-keys", headers=headers).json()
    gem_chat = next(m for m in ov1["models"] if m["provider"] == "gemini" and m["capability"] == "chat")
    assert gem_chat["availability_status"] == "ready"
    assert gem_chat["availability_reason"] == "Ready"

    # Unconfigured HF -> RED ("unavailable", "Missing API key")
    hf_chat = next(m for m in ov1["models"] if m["provider"] == "huggingface" and m["capability"] == "chat")
    assert hf_chat["availability_status"] == "unavailable"
    assert hf_chat["availability_reason"] == "Missing API key"

    # 2. Disabled model -> RED ("unavailable", "Disabled")
    client.patch(f"/api/v1/api-keys/models/{gem_chat['id']}", json={"is_enabled": False}, headers=headers)
    ov2 = client.get("/api/v1/api-keys", headers=headers).json()
    gem_dis = next(m for m in ov2["models"] if m["id"] == gem_chat["id"])
    assert gem_dis["availability_status"] == "unavailable"
    assert gem_dis["availability_reason"] == "Disabled"

    # 3. Re-enable -> recovers from RED to YELLOW ("ready")!
    client.patch(f"/api/v1/api-keys/models/{gem_chat['id']}", json={"is_enabled": True}, headers=headers)
    ov3 = client.get("/api/v1/api-keys", headers=headers).json()
    gem_rec = next(m for m in ov3["models"] if m["id"] == gem_chat["id"])
    assert gem_rec["availability_status"] == "ready"

    # 4. Daily quota cooldown on OpenRouter -> RED with cooldown_remaining_seconds!
    mark_cooldown("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", 3600.0, is_daily_quota=True, scope_provider=True)
    ov4 = client.get("/api/v1/api-keys", headers=headers).json()
    or_cd = next(m for m in ov4["models"] if m["provider"] == "openrouter" and m["capability"] == "chat")
    assert or_cd["availability_status"] == "unavailable"
    assert or_cd["availability_reason"] == "Daily quota exhausted"
    assert (or_cd["cooldown_remaining_seconds"] or 0) > 3000

    # 5. Clear cooldown -> recovers from RED to YELLOW ("ready")!
    clear_cooldowns()
    ov5 = client.get("/api/v1/api-keys", headers=headers).json()
    or_rec = next(m for m in ov5["models"] if m["provider"] == "openrouter" and m["capability"] == "chat")
    assert or_rec["availability_status"] == "ready"

    # 6. Chat and Code tracked separately: latest success on gemini/code -> ONLY gemini/code is GREEN ("using"),
    #    while gemini/chat stays YELLOW ("ready")!
    conv = client.post("/api/v1/conversations", json={"title": "Cap Split"}, headers=headers).json()
    db_session.add(UsageRecord(
        user_id=user_id,
        conversation_id=conv["id"],
        provider="gemini",
        model_id="gemini-3.1-flash-lite",
        capability="code",
        tier="free",
        usage_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        tokens_in=100,
        tokens_out=50,
        latency_ms=200,
        success=True,
    ))
    db_session.commit()

    ov6 = client.get(f"/api/v1/api-keys?conversation_id={conv['id']}", headers=headers).json()
    g_code = next(m for m in ov6["models"] if m["provider"] == "gemini" and m["capability"] == "code")
    g_chat = next(m for m in ov6["models"] if m["provider"] == "gemini" and m["capability"] == "chat")
    assert g_code["availability_status"] == "using"
    assert g_code["availability_reason"] == "Currently Using"
    assert g_chat["availability_status"] == "ready"
    assert g_chat["is_currently_using"] is False

    clear_cooldowns()
    clear_context_limit_cache()
