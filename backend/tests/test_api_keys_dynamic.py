import logging
import pytest
from app.core.logging import SecretRedactionFilter
from app.database.models import ProviderApiKey
from app.security.api_keys import get_effective_api_key, get_effective_key_source
from tests.conftest import register_and_login


def test_dynamic_api_keys_require_auth(client):
    assert client.get("/api/v1/api-keys").status_code == 401
    assert (
        client.post(
            "/api/v1/api-keys",
            json={"label": "Test", "provider": "openrouter", "api_key": "sk-or-v1-test12345678"},
        ).status_code
        == 401
    )


def test_dynamic_api_key_lifecycle_encryption_and_live_switching(client, db_session):
    headers, _ = register_and_login(client, "keys@example.com", "Keys User")
    user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    raw_secret_1 = "sk-or-v1-dynamic-primary-99887766"
    raw_secret_2 = "sk-or-v1-dynamic-rotated-11223344"

    # Initially no keyed providers configured (keyless providers may report configured=True)
    assert client.get("/api/v1/health").json()["ai_configured"] is False
    init_list = client.get("/api/v1/api-keys", headers=headers).json()
    keyed_configured = [p for p in init_list["providers"] if p["requires_api_key"] and p["configured"]]
    assert keyed_configured == []
    assert init_list["keys"] == []

    # Create first active key
    c1 = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Primary OpenRouter Key",
            "provider": "openrouter",
            "api_key": raw_secret_1,
            "is_active": True,
        },
    )
    assert c1.status_code == 201
    k1 = c1.json()
    assert k1["provider"] == "openrouter"
    assert k1["is_active"] is True
    assert raw_secret_1 not in c1.text
    assert "•" in k1["key_mask"]

    # Stored encrypted (not plaintext) in SQLite
    db_row = db_session.query(ProviderApiKey).filter(ProviderApiKey.id == k1["id"]).first()
    assert db_row is not None
    assert raw_secret_1 not in db_row.encrypted_key

    # Takes effect immediately without restarting (strictly scoped to owner)
    assert get_effective_api_key("openrouter", user_id=user_id) == raw_secret_1
    assert get_effective_key_source("openrouter", user_id=user_id) == "dynamic"
    assert client.get("/api/v1/health").json()["ai_configured"] is True

    # Dynamic key is redacted in logs
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, "leaked=%s", (raw_secret_1,), None)
    SecretRedactionFilter().filter(rec)
    assert raw_secret_1 not in rec.getMessage()

    # Rotate key via PATCH
    upd = client.patch(
        f"/api/v1/api-keys/{k1['id']}",
        headers=headers,
        json={"label": "Rotated Key", "api_key": raw_secret_2},
    )
    assert upd.status_code == 200
    assert upd.json()["label"] == "Rotated Key"
    assert raw_secret_2 not in upd.text
    assert get_effective_api_key("openrouter", user_id=user_id) == raw_secret_2

    # Adding a second active key for same provider deactivates the first
    c2 = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Newer OpenRouter Key",
            "provider": "openrouter",
            "api_key": "sk-or-v1-newer-55667788",
            "is_active": True,
        },
    )
    assert c2.status_code == 201
    listing = client.get("/api/v1/api-keys", headers=headers).json()
    by_id = {x["id"]: x for x in listing["keys"]}
    assert by_id[k1["id"]]["is_active"] is False
    assert by_id[c2.json()["id"]]["is_active"] is True
    assert get_effective_api_key("openrouter", user_id=user_id) == "sk-or-v1-newer-55667788"

    # Revoking active key removes it cleanly and resets health ai_configured
    assert client.delete(f"/api/v1/api-keys/{c2.json()['id']}", headers=headers).status_code == 204
    assert get_effective_key_source("openrouter", user_id=user_id) == "none"
    assert client.get("/api/v1/health").json()["ai_configured"] is False

    # Existing /settings/status remains clean with zero provider/model/key names
    st_text = client.get("/api/v1/settings/status", headers=headers).text.lower()
    for forbidden in ["openrouter", "gemini", "huggingface", "cohere", raw_secret_1, raw_secret_2]:
        assert forbidden not in st_text


@pytest.mark.asyncio
async def test_dynamic_key_last_used_and_capability_enforcement(client, db_session):
    from app.database.models import ProviderApiKey
    from app.integrations.base import ChatMessage
    from app.integrations.registry import provider_registry
    from app.router.omni_router import OmniRouter
    from app.security.api_keys import (
        is_capability_allowed_for_provider,
        mark_dynamic_key_used,
        refresh_dynamic_key_cache,
    )
    from tests.conftest import MockAIProvider

    headers, _ = register_and_login(client, "cap@example.com", "Cap User")
    user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    created = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Restricted OpenRouter",
            "provider": "openrouter",
            "api_key": "sk-or-v1-captest-12345678",
            "is_active": True,
        },
    ).json()

    # Restrict key capabilities in DB to chat only
    row = db_session.query(ProviderApiKey).filter(ProviderApiKey.id == created["id"]).first()
    assert row.last_used_at is None
    row.capabilities = ["chat"]
    db_session.commit()
    refresh_dynamic_key_cache(db_session)

    assert is_capability_allowed_for_provider("openrouter", "chat", user_id=user_id) is True
    assert is_capability_allowed_for_provider("openrouter", "vision", user_id=user_id) is False

    # Calling OmniRouter updates last_used_at ONLY after an actual call
    orig = provider_registry.get("openrouter")
    provider_registry.register(MockAIProvider("openrouter", configured=True, reply_text="ok"))
    try:
        router = OmniRouter(registry=provider_registry)
        res = await router.route_chat(
            db_session,
            [ChatMessage(role="user", content="Hi")],
            capability="chat",
            user_id=user_id,
        )
        assert res.content == "ok"
        db_session.refresh(row)
        assert row.last_used_at is not None
    finally:
        provider_registry.register(orig)


def test_http_402_maps_to_non_retryable_billing_error():
    import httpx
    from app.integrations.huggingface import HuggingFaceProvider

    prov = HuggingFaceProvider()
    req = httpx.Request("POST", "https://router.huggingface.co/hf-inference/models/test")
    resp = httpx.Response(402, request=req, text="Payment required")
    err = prov._map_http_error(httpx.HTTPStatusError("402", request=req, response=resp), "test")
    assert err.error_code == "provider_billing_required"
    assert err.retryable is False


@pytest.mark.asyncio
async def test_register_new_dynamic_openai_compatible_provider_and_route_without_code_change(
    client, db_session, restore_providers
):
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.integrations.base import ChatMessage
    from app.router.omni_router import OmniRouter
    from app.security.api_keys import is_provider_enabled, refresh_dynamic_key_cache

    from app.database.models import User

    headers, _ = register_and_login(client, "dynprov@example.com", "Dyn Prov")
    user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    admin_row = db_session.query(User).filter(User.id == user_id).first()
    admin_row.role = "admin"
    db_session.commit()

    # 1. Grok/xai rejected by policy
    bad = client.post(
        "/api/v1/api-keys/providers",
        headers=headers,
        json={"slug": "grok", "display_name": "Grok", "base_url": "https://api.x.ai/v1"},
    )
    assert bad.status_code == 422

    # 2. Register brand-new OpenAI-compatible provider purely via API
    p_resp = client.post(
        "/api/v1/api-keys/providers",
        headers=headers,
        json={
            "slug": "mygateway",
            "display_name": "My Custom Gateway",
            "adapter_type": "openai_compatible",
            "base_url": "https://api.mygateway.example/v1",
            "capabilities": ["chat"],
            "requires_api_key": True,
        },
    )
    assert p_resp.status_code == 201

    # 3. Add encrypted API key for the new provider
    k_resp = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Gateway Key",
            "provider": "mygateway",
            "api_key": "mg-secret-key-99887766",
            "capabilities": ["chat"],
            "is_active": True,
        },
    )
    assert k_resp.status_code == 201
    assert "mg-secret-key-99887766" not in k_resp.text

    # 4. Add free-tier model with priority 1 (primary!)
    m_resp = client.post(
        "/api/v1/api-keys/models",
        headers=headers,
        json={
            "provider": "mygateway",
            "model_id": "custom-free-llama",
            "capability": "chat",
            "tier": "free",
            "priority": 1,
        },
    )
    assert m_resp.status_code == 201
    model_cfg_id = m_resp.json()["id"]

    # Disable other chat providers in this test DB to prove mygateway alone handles routing
    for prov_name in ("openrouter", "gemini", "huggingface", "cohere"):
        client.patch(
            f"/api/v1/api-keys/providers/{prov_name}",
            headers=headers,
            json={"is_enabled": False},
        )
    refresh_dynamic_key_cache(db_session)

    # Confirm settings/status detects chat capability dynamically without exposing names!
    st = client.get("/api/v1/settings/status", headers=headers)
    assert st.status_code == 200
    assert st.json()["service_ready"] is True
    assert "mygateway" not in st.text.lower()
    assert "custom-free-llama" not in st.text.lower()

    # Route live through OmniRouter using mocked httpx response for the new adapter
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": "Hello from dynamic gateway!"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 5},
    }
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.return_value = fake_resp

    with patch("app.integrations.openai_compat.httpx.AsyncClient", return_value=mock_client):
        routed = await OmniRouter(registry=restore_providers).route_chat(
            db_session,
            [ChatMessage(role="user", content="Hi")],
            capability="chat",
            user_id=user_id,
        )
    assert routed.provider == "mygateway"
    assert routed.model_id == "custom-free-llama"
    assert routed.content == "Hello from dynamic gateway!"

    # 5. Disabling provider immediately excludes it
    client.patch("/api/v1/api-keys/providers/mygateway", headers=headers, json={"is_enabled": False})
    assert is_provider_enabled("mygateway") is False

    # 6. Deleting model config works cleanly
    assert client.delete(f"/api/v1/api-keys/models/{model_cfg_id}", headers=headers).status_code == 204
