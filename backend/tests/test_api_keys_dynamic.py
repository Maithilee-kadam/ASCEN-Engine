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

    # Adding a second active key for same provider keeps BOTH active (multi-key pooling)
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
    assert by_id[k1["id"]]["is_active"] is True
    assert by_id[c2.json()["id"]]["is_active"] is True
    assert get_effective_api_key("openrouter", user_id=user_id) == "sk-or-v1-newer-55667788"

    # Revoking newest key falls back cleanly to the remaining active key
    assert client.delete(f"/api/v1/api-keys/{c2.json()['id']}", headers=headers).status_code == 204
    assert get_effective_api_key("openrouter", user_id=user_id) == raw_secret_2
    assert client.get("/api/v1/health").json()["ai_configured"] is True

    # Revoking the last active key resets health ai_configured
    assert client.delete(f"/api/v1/api-keys/{k1['id']}", headers=headers).status_code == 204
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


def test_unknown_custom_provider_registration_honest_status(client, db_session, restore_providers):
    from app.database.models import ProviderApiKey, ProviderConfiguration

    headers, _ = register_and_login(client, "unknownprov@example.com", "Unknown Prov User")
    raw_secret = "unk_test_custom_secret_1234567890"

    # Empty / whitespace / too-short / reserved custom provider names rejected
    for bad_name in ["", "   ", "a", "!!!", "custom", "grok", "xai"]:
        resp = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Bad Custom",
                "provider": "custom",
                "custom_provider_name": bad_name,
                "api_key": raw_secret,
                "capabilities": ["chat"],
            },
        )
        assert resp.status_code == 422, f"Expected 422 for {bad_name!r}, got {resp.status_code}: {resp.text}"

    # Missing custom_provider_name rejected
    missing = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={"label": "No Name", "provider": "custom", "api_key": raw_secret},
    )
    assert missing.status_code == 422

    # Unrecognized custom provider name: encrypt key, zero invented endpoint/models/caps,
    # honest Integration Required status.
    created = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "My Unknown Key",
            "provider": "custom",
            "custom_provider_name": "  AcmeMysteryAI  ",
            "api_key": raw_secret,
            "capabilities": ["chat", "vision"],
            "is_active": True,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["provider"] == "acmemysteryai"
    assert body["provider_display_name"] == "AcmeMysteryAI"
    assert body["capabilities"] == []
    assert body["integration_status"] == "requires_integration"
    assert body["discovered_models_count"] == 0
    assert "integration required" in (body["integration_message"] or "").lower()
    assert raw_secret not in created.text
    assert "•" in body["key_mask"]

    key_row = db_session.query(ProviderApiKey).filter(ProviderApiKey.id == body["id"]).first()
    assert key_row is not None
    assert raw_secret not in key_row.encrypted_key
    assert key_row.capabilities == []

    prov_row = db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "acmemysteryai").first()
    assert prov_row is not None
    assert prov_row.base_url == ""
    assert prov_row.capabilities == []
    assert prov_row.is_enabled is False

    assert "acmemysteryai" in restore_providers.all_providers()
    assert restore_providers.all_providers()["acmemysteryai"].is_configured() is False
    assert client.get("/api/v1/health").json()["ai_configured"] is False

    overview = client.get("/api/v1/api-keys", headers=headers).json()
    st = next(p for p in overview["providers"] if p["provider"] == "acmemysteryai")
    assert st["configured"] is False
    assert st["source"] == "requires_integration"
    assert overview["active_model"] is None

    # Duplicates rejected safely
    for dup_name in ["acmemysteryai", "ACMEMYSTERYAI", "Google Gemini", "OpenRouter"]:
        dup = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Dup Key",
                "provider": "custom",
                "custom_provider_name": dup_name,
                "api_key": "unk_duplicate_key_1234567890",
            },
        )
        assert dup.status_code == 400

    # Rotate / disable / revoke continue to work for unknown custom keys
    rotated_secret = "unk_rotated_secret_9876543210"
    upd = client.patch(
        f"/api/v1/api-keys/{body['id']}",
        headers=headers,
        json={"label": "Acme Rotated", "api_key": rotated_secret, "is_active": False},
    )
    assert upd.status_code == 200
    assert rotated_secret not in upd.text
    assert upd.json()["is_active"] is False
    assert upd.json()["capabilities"] == []
    assert client.delete(f"/api/v1/api-keys/{body['id']}", headers=headers).status_code == 204


@pytest.mark.asyncio
async def test_recognized_custom_provider_auto_integration_discovery_and_routing(
    client, db_session, restore_providers
):
    import json
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.database.models import ModelConfiguration, ProviderApiKey, ProviderConfiguration, User
    from app.integrations.base import ChatMessage
    from app.integrations.provider_catalog import lookup_catalog_provider
    from app.router.omni_router import OmniRouter
    from app.security.api_keys import refresh_dynamic_key_cache

    # Catalog verifies all 6 requested custom integrations with official HTTPS endpoints
    expected = {
        "Groq": ("groq", "https://api.groq.com/openai/v1"),
        "DeepSeek": ("deepseek", "https://api.deepseek.com"),
        "Mistral AI": ("mistral", "https://api.mistral.ai/v1"),
        "Together AI": ("together", "https://api.together.xyz/v1"),
        "Fireworks AI": ("fireworks", "https://api.fireworks.ai/inference/v1"),
        "Cerebras": ("cerebras", "https://api.cerebras.ai/v1"),
    }
    for name, (slug, url) in expected.items():
        entry = lookup_catalog_provider(name)
        assert entry is not None, name
        assert entry.slug == slug
        assert entry.base_url == url
        assert entry.adapter_type == "openai_compatible"
    assert lookup_catalog_provider("grok") is None
    assert lookup_catalog_provider("xai") is None

    headers, _ = register_and_login(client, "groqint@example.com", "Groq User")
    user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    raw_secret = "gsk_live_mock_test_key_9988776655"

    def _make_stream_client(status_code: int, body_bytes: bytes):
        stream_resp = AsyncMock()
        stream_resp.status_code = status_code

        async def _aiter_bytes():
            yield body_bytes

        stream_resp.aiter_bytes = _aiter_bytes
        stream_cm = AsyncMock()
        stream_cm.__aenter__.return_value = stream_resp
        stream_cm.__aexit__.return_value = False

        http_client = MagicMock()
        http_client.stream.return_value = stream_cm
        client_cm = AsyncMock()
        client_cm.__aenter__.return_value = http_client
        client_cm.__aexit__.return_value = False
        return client_cm

    # 1. Invalid API key (401) must fail cleanly without leaking key or saving provider
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_make_stream_client(401, b'{"error":"invalid api key"}'),
    ):
        bad_auth = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Bad Groq",
                "provider": "custom",
                "custom_provider_name": "Groq",
                "api_key": raw_secret,
                "capabilities": ["chat"],
            },
        )
    assert bad_auth.status_code == 400
    assert raw_secret not in bad_auth.text
    assert "authentication failed" in bad_auth.text.lower()
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "groq").first() is None
    assert db_session.query(ProviderApiKey).filter(ProviderApiKey.provider == "groq").first() is None

    # 2. Unsafe redirect (302) must be rejected
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_make_stream_client(302, b""),
    ):
        redir = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Redir Groq",
                "provider": "custom",
                "custom_provider_name": "Groq",
                "api_key": raw_secret,
            },
        )
    assert redir.status_code == 400
    assert "redirect" in redir.text.lower()

    # 3. Oversized discovery payload (>1MB) must be rejected
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_make_stream_client(200, b"x" * (1_048_576 + 10)),
    ):
        big = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Big Groq",
                "provider": "custom",
                "custom_provider_name": "Groq",
                "api_key": raw_secret,
            },
        )
    assert big.status_code == 400
    assert "size limit" in big.text.lower()

    # 4. Valid discovery connects Groq, detects verified capabilities only, skips whisper/tts,
    #    marks priced models paid, registers models at priority 25+, and routes via OmniRouter!
    models_payload = {
        "data": [
            {"id": "llama-3.3-70b-versatile", "active": True, "context_window": 131072},
            {"id": "deepseek-r1-distill-llama-70b", "active": True, "context_window": 131072},
            {"id": "qwen2.5-coder-32b", "active": True, "context_window": 32768},
            {"id": "whisper-large-v3", "active": True},  # skipped (STT unsupported by openai_compat)
            {"id": "paid-only-model", "active": True, "pricing": {"prompt": "0.002", "completion": "0.004"}},
        ]
    }
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_make_stream_client(200, json.dumps(models_payload).encode("utf-8")),
    ):
        created = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Groq Prod Key",
                "provider": "custom",
                "custom_provider_name": "  Groq  ",
                "api_key": raw_secret,
                "capabilities": ["chat", "image_generation", "reasoning"],  # image_gen unsupported -> NOT granted!
                "is_active": True,
            },
        )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["provider"] == "groq"
    assert body["provider_display_name"] == "Groq"
    assert body["integration_status"] == "connected"
    assert set(body["capabilities"]) == {"chat", "reasoning"}
    assert "image_generation" not in body["capabilities"]
    assert "llama-3.3-70b-versatile" in body["discovered_models"]
    assert "whisper-large-v3" not in body["discovered_models"]
    assert raw_secret not in created.text

    # Provider config saved enabled with verified official endpoint & capabilities
    prov_row = db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "groq").first()
    assert prov_row is not None
    assert prov_row.base_url == "https://api.groq.com/openai/v1"
    assert prov_row.is_enabled is True
    assert "image_generation" not in prov_row.capabilities
    assert "chat" in prov_row.capabilities

    # Priced model tagged paid; free-tier candidates at priority >= 25 (does not hijack primary)
    paid_row = (
        db_session.query(ModelConfiguration)
        .filter(ModelConfiguration.provider == "groq", ModelConfiguration.model_id == "paid-only-model")
        .first()
    )
    assert paid_row is not None and paid_row.tier == "paid"
    llama_row = (
        db_session.query(ModelConfiguration)
        .filter(
            ModelConfiguration.provider == "groq",
            ModelConfiguration.model_id == "llama-3.3-70b-versatile",
            ModelConfiguration.capability == "chat",
        )
        .first()
    )
    assert llama_row is not None and llama_row.priority >= 25

    # Route live through OmniRouter using mocked httpx response (disable other chat providers for isolation)
    admin = db_session.query(User).filter(User.id == user_id).first()
    admin.role = "admin"
    db_session.commit()
    for p_name in ("openrouter", "gemini", "huggingface", "cohere"):
        client.patch(f"/api/v1/api-keys/providers/{p_name}", headers=headers, json={"is_enabled": False})
    refresh_dynamic_key_cache(db_session)

    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": "Hello from Groq!"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 4},
    }
    mock_post_client = AsyncMock()
    mock_post_client.__aenter__.return_value.post.return_value = fake_resp

    with patch("app.integrations.openai_compat.httpx.AsyncClient", return_value=mock_post_client):
        routed = await OmniRouter(registry=restore_providers).route_chat(
            db_session,
            [ChatMessage(role="user", content="Say hi")],
            capability="chat",
            user_id=user_id,
        )
    assert routed.provider == "groq"
    assert routed.content == "Hello from Groq!"
    assert routed.tokens_in == 7
    assert routed.tokens_out == 4

    # Duplicate registration rejected
    dup = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Dup Groq",
            "provider": "custom",
            "custom_provider_name": "groq",
            "api_key": "gsk_another_secret_1234567890",
        },
    )
    assert dup.status_code == 400


def test_together_top_level_list_model_discovery():
    from app.integrations.provider_catalog import _parse_models_payload, lookup_catalog_provider

    entry = lookup_catalog_provider("Together AI")
    assert entry is not None
    res = _parse_models_payload(
        [
            {"id": "meta-llama/Llama-3.3-70B-Instruct-Turbo", "context_length": 131072},
            {"id": "BAAI/bge-large-en-v1.5", "type": "embedding"},
            {"id": "black-forest-labs/FLUX.1-schnell", "type": "image"},
        ],
        entry,
    )
    ids = [m.model_id for m in res.models]
    assert "meta-llama/Llama-3.3-70B-Instruct-Turbo" in ids
    assert "BAAI/bge-large-en-v1.5" in ids
    assert "black-forest-labs/FLUX.1-schnell" not in ids
    assert "chat" in res.supported_capabilities
    assert "embedding" in res.supported_capabilities
    assert "image_generation" not in res.supported_capabilities


def test_custom_provider_slug_resolution_deepseek_mistral_gemini_and_no_literal_custom(
    client, db_session, restore_providers
):
    import json
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.database.models import ProviderApiKey, ProviderConfiguration

    headers, _ = register_and_login(client, "slugres@example.com", "Slug Resolution User")

    def _mock_stream(model_id: str):
        stream_resp = AsyncMock()
        stream_resp.status_code = 200

        async def _aiter_bytes():
            yield json.dumps({"data": [{"id": model_id, "active": True}]}).encode("utf-8")

        stream_resp.aiter_bytes = _aiter_bytes
        stream_cm = AsyncMock()
        stream_cm.__aenter__.return_value = stream_resp
        stream_cm.__aexit__.return_value = False
        http_client = MagicMock()
        http_client.stream.return_value = stream_cm
        client_cm = AsyncMock()
        client_cm.__aenter__.return_value = http_client
        client_cm.__aexit__.return_value = False
        return client_cm

    # Custom + DeepSeek -> resolves to slug "deepseek" (never "custom")
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream("deepseek-chat"),
    ):
        ds = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "DeepSeek Key",
                "provider": "custom",
                "custom_provider_name": "DeepSeek",
                "api_key": "sk-deepseek-test-1234567890",
                "capabilities": ["chat"],
            },
        )
    assert ds.status_code == 201, ds.text
    assert ds.json()["provider"] == "deepseek"
    assert ds.json()["provider_display_name"] == "DeepSeek"
    assert ds.json()["integration_status"] == "connected"

    # Custom + Mistral -> resolves to slug "mistral" (never "custom")
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream("mistral-small-latest"),
    ):
        ms = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Mistral Key",
                "provider": "custom",
                "custom_provider_name": "Mistral",
                "api_key": "mistral-test-key-1234567890",
                "capabilities": ["chat"],
            },
        )
    assert ms.status_code == 201, ms.text
    assert ms.json()["provider"] == "mistral"
    assert ms.json()["provider_display_name"] == "Mistral"
    assert ms.json()["integration_status"] == "connected"

    # Built-in Gemini registration remains completely unchanged
    gm = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Gemini Key",
            "provider": "gemini",
            "api_key": "AIzaSyBuiltInGeminiKey123456789",
            "capabilities": ["chat", "vision"],
        },
    )
    assert gm.status_code == 201, gm.text
    assert gm.json()["provider"] == "gemini"
    assert gm.json()["provider_display_name"] == "Google Gemini"
    assert gm.json()["integration_status"] == "connected"

    # Literal "custom" is NEVER stored anywhere as a provider slug
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "custom").first() is None
    assert db_session.query(ProviderApiKey).filter(ProviderApiKey.provider == "custom").first() is None

    # Duplicate DeepSeek registration via Custom is rejected cleanly
    dup = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "DeepSeek Dup",
            "provider": "custom",
            "custom_provider_name": "deepseek",
            "api_key": "sk-deepseek-dup-1234567890",
        },
    )
    assert dup.status_code == 400


def test_gemini_builtin_validation_discovery_and_alias_protection(
    client, db_session, monkeypatch
):
    import json
    import httpx
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.core.config import get_settings
    from app.database.models import ModelConfiguration, ProviderApiKey, ProviderConfiguration

    settings = get_settings()
    monkeypatch.setattr(settings, "VALIDATE_GEMINI_ON_CREATE", True)

    headers, _ = register_and_login(client, "geminival@example.com", "Gemini User")
    raw_secret = "AIzaSyMockedValidGeminiKey12345678"

    def _mock_stream(status_code: int, body_bytes: bytes):
        stream_resp = AsyncMock()
        stream_resp.status_code = status_code

        async def _aiter_bytes():
            yield body_bytes

        stream_resp.aiter_bytes = _aiter_bytes
        stream_cm = AsyncMock()
        stream_cm.__aenter__.return_value = stream_resp
        stream_cm.__aexit__.return_value = False
        http_client = MagicMock()
        http_client.stream.return_value = stream_cm
        client_cm = AsyncMock()
        client_cm.__aenter__.return_value = http_client
        client_cm.__aexit__.return_value = False
        return client_cm

    # 1. Entering "Gemini API" / "gemini" / "Google AI Studio" / "Gem" (with Gemini key prefix)
    #    under Custom seamlessly integrates with existing built-in "gemini" provider
    #    (NO bogus "gemini-api" or "gem" Integration Required row created!).
    gemini_alias_models = {
        "models": [
            {
                "name": "models/gemini-2.5-flash-alias-test",
                "supportedGenerationMethods": ["generateContent"],
                "inputTokenLimit": 1048576,
            }
        ]
    }
    for alias, secret in [
        ("Gemini API", raw_secret),
        ("Gem", "AQ.Ab8MockedGeminiToken123456789"),
        ("Google AI Studio", "AIzaSyAnotherGeminiKey123456789"),
    ]:
        with patch(
            "app.integrations.provider_catalog.httpx.AsyncClient",
            return_value=_mock_stream(200, json.dumps(gemini_alias_models).encode("utf-8")),
        ):
            resp = client.post(
                "/api/v1/api-keys",
                headers=headers,
                json={
                    "label": f"Alias {alias}",
                    "provider": "custom",
                    "custom_provider_name": alias,
                    "api_key": secret,
                    "capabilities": ["chat"],
                },
            )
        assert resp.status_code == 201, f"Expected 201 for {alias!r}, got {resp.status_code}: {resp.text}"
        assert resp.json()["provider"] == "gemini"
        assert resp.json()["provider_display_name"] == "Google Gemini"
        assert resp.json()["integration_status"] == "connected"
        assert secret not in resp.text
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "gemini-api").first() is None
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "gem").first() is None

    # Clean up alias keys before testing failure paths
    for row in db_session.query(ProviderApiKey).filter(ProviderApiKey.provider == "gemini").all():
        client.delete(f"/api/v1/api-keys/{row.id}", headers=headers)

    # Entering "My Fast AI" with a Groq `gsk_...` key auto-integrates with Groq catalog!
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream(200, json.dumps({"data": [{"id": "llama-3.3-70b-versatile", "active": True}]}).encode("utf-8")),
    ):
        auto_groq = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "My Fast Key",
                "provider": "custom",
                "custom_provider_name": "My Fast AI",
                "api_key": "gsk_autodetect_groq_key_12345678",
                "capabilities": ["chat"],
            },
        )
    assert auto_groq.status_code == 201, auto_groq.text
    assert auto_groq.json()["provider"] == "groq"
    assert auto_groq.json()["integration_status"] == "connected"
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "my-fast-ai").first() is None

    # 2. Gemini authentication failure (401 and 400 API_KEY_INVALID) fails cleanly & never leaks key
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream(401, b'{"error":{"message":"Unauthorized"}}'),
    ):
        bad401 = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={"label": "Bad Gemini 401", "provider": "gemini", "api_key": raw_secret},
        )
    assert bad401.status_code == 400
    assert "authentication failed" in bad401.text.lower()
    assert raw_secret not in bad401.text

    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream(400, b'{"error":{"status":"INVALID_ARGUMENT","message":"API key not valid."}}'),
    ):
        bad400 = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={"label": "Bad Gemini 400", "provider": "gemini", "api_key": raw_secret},
        )
    assert bad400.status_code == 400
    assert "invalid api key" in bad400.text.lower()
    assert raw_secret not in bad400.text

    # 3. Discovery failure (timeout / empty model list) never falsely shows Connected
    timeout_cm = AsyncMock()
    timeout_http = MagicMock()
    timeout_stream = AsyncMock()
    timeout_stream.__aenter__.side_effect = httpx.ReadTimeout("timeout")
    timeout_http.stream.return_value = timeout_stream
    timeout_cm.__aenter__.return_value = timeout_http
    timeout_cm.__aexit__.return_value = False
    with patch("app.integrations.provider_catalog.httpx.AsyncClient", return_value=timeout_cm):
        tout = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={"label": "Timeout Gemini", "provider": "gemini", "api_key": raw_secret},
        )
    assert tout.status_code == 400
    assert "timed out" in tout.text.lower()

    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream(200, b'{"models": []}'),
    ):
        empty = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={"label": "Empty Gemini", "provider": "gemini", "api_key": raw_secret},
        )
    assert empty.status_code == 400
    assert "no compatible models" in empty.text.lower()
    assert db_session.query(ProviderApiKey).filter(ProviderApiKey.provider == "gemini").first() is None

    # 4. Valid Gemini registration discovers models, preserves existing rows/priorities,
    #    enables provider, refreshes cache, and reports Connected/configured!
    existing_count_before = (
        db_session.query(ModelConfiguration)
        .filter(ModelConfiguration.provider == "gemini")
        .count()
    )
    existing_first = (
        db_session.query(ModelConfiguration)
        .filter(ModelConfiguration.provider == "gemini")
        .order_by(ModelConfiguration.priority.asc())
        .first()
    )
    orig_priority = existing_first.priority if existing_first else None

    gemini_models = {
        "models": [
            {
                "name": "models/gemini-2.5-flash-qa-discovered",
                "supportedGenerationMethods": ["generateContent"],
                "inputTokenLimit": 1048576,
            },
            {
                "name": "models/text-embedding-004-qa",
                "supportedGenerationMethods": ["embedContent"],
                "inputTokenLimit": 2048,
            },
        ]
    }
    # Temporarily disable gemini provider row to confirm successful registration re-enables it
    gem_prov = db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "gemini").first()
    gem_prov.is_enabled = False
    db_session.commit()

    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream(200, json.dumps(gemini_models).encode("utf-8")),
    ):
        ok = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "My Real Gemini Key",
                "provider": "gemini",
                "api_key": raw_secret,
                "capabilities": ["chat", "vision", "embedding"],
            },
        )
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["provider"] == "gemini"
    assert body["provider_display_name"] == "Google Gemini"
    assert body["integration_status"] == "connected"
    assert body["discovered_models_count"] == 2
    assert "gemini-2.5-flash-qa-discovered" in body["discovered_models"]
    assert raw_secret not in ok.text

    # Re-enabled, configured, and existing model priority untouched
    db_session.refresh(gem_prov)
    assert gem_prov.is_enabled is True
    assert (
        db_session.query(ModelConfiguration)
        .filter(ModelConfiguration.provider == "gemini")
        .count()
        > existing_count_before
    )
    if existing_first is not None:
        db_session.refresh(existing_first)
        assert existing_first.priority == orig_priority

    overview = client.get("/api/v1/api-keys", headers=headers).json()
    g_status = next(p for p in overview["providers"] if p["provider"] == "gemini")
    assert g_status["configured"] is True
    assert g_status["source"] == "dynamic"
    assert g_status["is_enabled"] is True


def test_builtin_provider_permissions_validated_strictly(client, db_session):
    headers, _ = register_and_login(client, "permval@example.com", "Perm User")

    # Cohere supports ["chat", "embedding", "rerank"], NOT "image_generation"
    bad_perm = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Bad Cohere Perm",
            "provider": "cohere",
            "api_key": "co-test-key-1234567890",
            "capabilities": ["chat", "image_generation"],
        },
    )
    assert bad_perm.status_code == 400
    assert "image_generation" in bad_perm.text

    # Unknown permission name rejected
    unknown_perm = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Unknown Perm",
            "provider": "gemini",
            "api_key": "AIzaSyTestKey1234567890123456",
            "capabilities": ["chat", "teleport"],
        },
    )
    assert unknown_perm.status_code == 400

    # Valid subset succeeds
    ok = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Valid Cohere Key",
            "provider": "cohere",
            "api_key": "co-valid-key-1234567890",
            "capabilities": ["chat", "rerank"],
        },
    )
    assert ok.status_code == 201
    assert ok.json()["capabilities"] == ["chat", "rerank"]
    assert ok.json()["integration_status"] == "connected"

    # PATCH also rejects unsupported permissions
    bad_upd = client.patch(
        f"/api/v1/api-keys/{ok.json()['id']}",
        headers=headers,
        json={"capabilities": ["vision"]},
    )
    assert bad_upd.status_code == 400


def test_stale_unintegrated_provider_auto_heals_and_orphan_cleanup(
    client, db_session, monkeypatch
):
    import json
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.core.config import get_settings
    from app.database.models import ProviderConfiguration
    from app.integrations.provider_catalog import lookup_catalog_provider

    # OpenAI ("open ai") is now in the verified catalog
    oai = lookup_catalog_provider("open ai")
    assert oai is not None
    assert oai.slug == "openai"
    assert oai.base_url == "https://api.openai.com/v1"

    settings = get_settings()
    monkeypatch.setattr(settings, "VALIDATE_GEMINI_ON_CREATE", True)
    headers, _ = register_and_login(client, "heal@example.com", "Heal User")

    # Simulate a legacy unintegrated "gemini-api" row left in SQLite
    stale = ProviderConfiguration(
        slug="gemini-api",
        display_name="Gemini API",
        adapter_type="openai_compatible",
        base_url="",
        capabilities=[],
        requires_api_key=True,
        is_enabled=False,
    )
    db_session.add(stale)
    db_session.commit()

    def _mock_stream(status_code: int, body_bytes: bytes):
        stream_resp = AsyncMock()
        stream_resp.status_code = status_code

        async def _aiter_bytes():
            yield body_bytes

        stream_resp.aiter_bytes = _aiter_bytes
        stream_cm = AsyncMock()
        stream_cm.__aenter__.return_value = stream_resp
        stream_cm.__aexit__.return_value = False
        http_client = MagicMock()
        http_client.stream.return_value = stream_cm
        client_cm = AsyncMock()
        client_cm.__aenter__.return_value = http_client
        client_cm.__aexit__.return_value = False
        return client_cm

    gemini_models = {
        "models": [
            {
                "name": "models/gemini-2.5-flash",
                "supportedGenerationMethods": ["generateContent"],
                "inputTokenLimit": 1048576,
            }
        ]
    }
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream(200, json.dumps(gemini_models).encode("utf-8")),
    ):
        # Clicking "Add key" directly on the stale "gemini-api" card heals it to "gemini"
        resp = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "Healed Gemini Key",
                "provider": "gemini-api",
                "api_key": "AQ.Ab8MockedHealedToken123456",
                "capabilities": ["chat"],
            },
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()["provider"] == "gemini"
    assert resp.json()["integration_status"] == "connected"
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "gemini-api").first() is None

    # Revoking the last key of an unintegrated custom provider removes the orphaned provider row
    unk = client.post(
        "/api/v1/api-keys",
        headers=headers,
        json={
            "label": "Temp Unknown",
            "provider": "custom",
            "custom_provider_name": "TempMysteryAI",
            "api_key": "tmp_mystery_key_12345678",
        },
    )
    assert unk.status_code == 201
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "tempmysteryai").first() is not None
    del_resp = client.delete(f"/api/v1/api-keys/{unk.json()['id']}", headers=headers)
    assert del_resp.status_code == 204
    assert db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "tempmysteryai").first() is None

    # Direct provider="openai" (e.g. from dropdown) before openai row exists auto-integrates via catalog
    openai_models = {"data": [{"id": "gpt-4o-mini"}, {"id": "text-embedding-3-small"}]}
    with patch(
        "app.integrations.provider_catalog.httpx.AsyncClient",
        return_value=_mock_stream(200, json.dumps(openai_models).encode("utf-8")),
    ):
        oai_resp = client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={
                "label": "OpenAI Direct",
                "provider": "openai",
                "api_key": "sk-mocked-openai-direct-key-123456",
            },
        )
    assert oai_resp.status_code == 201, oai_resp.text
    assert oai_resp.json()["provider"] == "openai"
    assert oai_resp.json()["integration_status"] == "connected"
    assert "sk-mocked-openai-direct-key-123456" not in oai_resp.text
    oai_prov = db_session.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "openai").first()
    assert oai_prov is not None
    assert oai_prov.base_url == "https://api.openai.com/v1"
    assert oai_prov.is_enabled is True
