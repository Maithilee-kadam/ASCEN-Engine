import pytest
from app.database.models import ModelConfiguration, ProviderApiKey, User
from app.integrations.base import BaseAIProvider, ChatMessage, ProviderChatResponse
from app.integrations.registry import provider_registry
from app.router.omni_router import OmniRouter
from app.security import api_keys as api_keys_sec
from tests.conftest import register_and_login


def _make_admin(db_session, email: str) -> None:
    user = db_session.query(User).filter(User.email == email).first()
    assert user is not None
    user.role = "admin"
    db_session.commit()


def _user_id(client, headers: dict) -> str:
    resp = client.get("/api/v1/auth/me", headers=headers)
    assert resp.status_code == 200
    return resp.json()["id"]


class _KeyCapturingProvider(BaseAIProvider):
    """Test provider that records which effective API key was seen during a call."""

    name = "gemini"

    def __init__(self) -> None:
        self.seen_keys: list[str] = []

    def is_configured(self) -> bool:
        return bool(api_keys_sec.get_effective_api_key(self.name))

    async def generate_chat(
        self,
        messages: list[ChatMessage],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> ProviderChatResponse:
        seen = api_keys_sec.get_effective_api_key(self.name)
        self.seen_keys.append(seen)
        return ProviderChatResponse(
            content=f"ok:{len(seen)}",
            provider=self.name,
            model_id=model_id,
            tokens_in=5,
            tokens_out=5,
            latency_ms=5,
        )


def test_dynamic_api_key_cache_isolated_per_user_and_provider(client, db_session):
    headers_a, _ = register_and_login(client, "cache_a@example.com", "Alice Cache")
    headers_b, _ = register_and_login(client, "cache_b@example.com", "Bob Cache")
    headers_c, _ = register_and_login(client, "cache_c@example.com", "Carol NoKey")

    uid_a = _user_id(client, headers_a)
    uid_b = _user_id(client, headers_b)
    uid_c = _user_id(client, headers_c)

    key_a_1 = "AIzaSyAliceKeyOne1111111111111"
    key_a_2 = "AIzaSyAliceKeyTwo2222222222222"
    key_b_1 = "AIzaSyBobKeyOne333333333333333"

    # User A creates key for gemini
    resp_a = client.post(
        "/api/v1/api-keys",
        headers=headers_a,
        json={"label": "Alice Gemini", "provider": "gemini", "api_key": key_a_1, "is_active": True},
    )
    assert resp_a.status_code == 201
    key_a_id = resp_a.json()["id"]
    assert key_a_1 not in resp_a.text

    # User B creates a different key for the same provider
    resp_b = client.post(
        "/api/v1/api-keys",
        headers=headers_b,
        json={"label": "Bob Gemini", "provider": "gemini", "api_key": key_b_1, "is_active": True},
    )
    assert resp_b.status_code == 201
    key_b_id = resp_b.json()["id"]
    assert key_b_1 not in resp_b.text

    # Cache keys MUST be (user_id, provider) tuples
    assert (uid_a, "gemini") in api_keys_sec._DYNAMIC_KEYS
    assert (uid_b, "gemini") in api_keys_sec._DYNAMIC_KEYS
    assert "gemini" not in api_keys_sec._DYNAMIC_KEYS

    # Each user sees ONLY their own key; User C (no key) sees none
    assert api_keys_sec.get_effective_api_key("gemini", user_id=uid_a) == key_a_1
    assert api_keys_sec.get_effective_api_key("gemini", user_id=uid_b) == key_b_1
    assert api_keys_sec.get_effective_api_key("gemini", user_id=uid_c) == ""
    assert api_keys_sec.get_effective_key_source("gemini", user_id=uid_c) == "none"

    # Unscoped lookup without user_id must NOT leak any user's private key
    assert api_keys_sec.get_effective_api_key("gemini") == ""

    # User C's provider status view must NOT show gemini as configured
    c_overview = client.get("/api/v1/api-keys", headers=headers_c).json()
    c_gemini = next(p for p in c_overview["providers"] if p["provider"] == "gemini")
    assert c_gemini["configured"] is False
    assert c_gemini["source"] == "none"

    # Updating User A's key updates ONLY User A's cache entry
    bob_entry_before = api_keys_sec._DYNAMIC_KEYS[(uid_b, "gemini")]
    upd = client.patch(
        f"/api/v1/api-keys/{key_a_id}",
        headers=headers_a,
        json={"api_key": key_a_2},
    )
    assert upd.status_code == 200
    assert key_a_2 not in upd.text
    assert api_keys_sec.get_effective_api_key("gemini", user_id=uid_a) == key_a_2
    assert api_keys_sec.get_effective_api_key("gemini", user_id=uid_b) == key_b_1
    assert api_keys_sec._DYNAMIC_KEYS[(uid_b, "gemini")] == bob_entry_before

    # Marking User B's key as used touches ONLY User B's row
    api_keys_sec.mark_dynamic_key_used(db_session, "gemini", user_id=uid_b)
    row_a = db_session.query(ProviderApiKey).filter(ProviderApiKey.id == key_a_id).first()
    row_b = db_session.query(ProviderApiKey).filter(ProviderApiKey.id == key_b_id).first()
    assert row_a.last_used_at is None
    assert row_b.last_used_at is not None

    # Deleting User A's key does NOT remove User B's cached key
    assert client.delete(f"/api/v1/api-keys/{key_a_id}", headers=headers_a).status_code == 204
    assert api_keys_sec.get_effective_api_key("gemini", user_id=uid_a) == ""
    assert api_keys_sec.get_effective_key_source("gemini", user_id=uid_a) == "none"
    assert api_keys_sec.get_effective_api_key("gemini", user_id=uid_b) == key_b_1
    assert api_keys_sec.get_effective_key_source("gemini", user_id=uid_b) == "dynamic"


@pytest.mark.asyncio
async def test_omni_router_uses_calling_users_own_api_key(client, db_session, restore_providers):
    headers_a, _ = register_and_login(client, "route_a@example.com", "Alice Route")
    headers_b, _ = register_and_login(client, "route_b@example.com", "Bob Route")
    uid_a = _user_id(client, headers_a)
    uid_b = _user_id(client, headers_b)

    key_a = "AIzaSyRouteAliceKey11111111111"
    key_b = "AIzaSyRouteBobKey2222222222222"

    assert client.post(
        "/api/v1/api-keys",
        headers=headers_a,
        json={"label": "Alice", "provider": "gemini", "api_key": key_a, "is_active": True},
    ).status_code == 201
    assert client.post(
        "/api/v1/api-keys",
        headers=headers_b,
        json={"label": "Bob", "provider": "gemini", "api_key": key_b, "is_active": True},
    ).status_code == 201

    capturing = _KeyCapturingProvider()
    restore_providers.register(capturing)
    router = OmniRouter(registry=restore_providers)

    await router.route_chat(db_session, [ChatMessage(role="user", content="hi")], capability="chat", user_id=uid_a)
    await router.route_chat(db_session, [ChatMessage(role="user", content="hi")], capability="chat", user_id=uid_b)

    assert capturing.seen_keys == [key_a, key_b]


def test_shared_provider_and_model_mutations_require_admin(client, db_session):
    user_headers, _ = register_and_login(client, "member@example.com", "Regular User")
    admin_headers, _ = register_and_login(client, "admin@example.com", "Admin User")
    _make_admin(db_session, "admin@example.com")

    existing_model = db_session.query(ModelConfiguration).first()
    assert existing_model is not None

    # 1. Unauthenticated -> 401
    assert client.post(
        "/api/v1/api-keys/providers",
        json={"slug": "unauthgw", "display_name": "Unauth", "base_url": "https://api.example.com/v1"},
    ).status_code == 401
    assert client.patch(
        "/api/v1/api-keys/providers/gemini",
        json={"is_enabled": False},
    ).status_code == 401
    assert client.post(
        "/api/v1/api-keys/models",
        json={"provider": "gemini", "model_id": "test-model", "capability": "chat", "tier": "free", "priority": 9},
    ).status_code == 401
    assert client.patch(
        f"/api/v1/api-keys/models/{existing_model.id}",
        json={"is_enabled": False},
    ).status_code == 401
    assert client.delete(f"/api/v1/api-keys/models/{existing_model.id}").status_code == 401

    # 2. Authenticated non-admin -> 403 on all shared config mutations
    assert client.post(
        "/api/v1/api-keys/providers",
        headers=user_headers,
        json={"slug": "usergw", "display_name": "User GW", "base_url": "https://api.example.com/v1"},
    ).status_code == 403
    assert client.patch(
        "/api/v1/api-keys/providers/gemini",
        headers=user_headers,
        json={"is_enabled": False},
    ).status_code == 403
    assert client.post(
        "/api/v1/api-keys/models",
        headers=user_headers,
        json={"provider": "gemini", "model_id": "user-model", "capability": "chat", "tier": "free", "priority": 9},
    ).status_code == 403
    assert client.patch(
        f"/api/v1/api-keys/models/{existing_model.id}",
        headers=user_headers,
        json={"is_enabled": False},
    ).status_code == 403
    assert client.delete(
        f"/api/v1/api-keys/models/{existing_model.id}",
        headers=user_headers,
    ).status_code == 403

    # 3. Normal user still retains read-only access and own API-key management
    assert client.get("/api/v1/api-keys", headers=user_headers).status_code == 200
    assert client.get("/api/v1/api-keys/models", headers=user_headers).status_code == 200
    own_key = client.post(
        "/api/v1/api-keys",
        headers=user_headers,
        json={"label": "Own Key", "provider": "gemini", "api_key": "AIzaSyRegularUserKey123456789", "is_active": True},
    )
    assert own_key.status_code == 201
    own_key_id = own_key.json()["id"]
    assert client.patch(f"/api/v1/api-keys/{own_key_id}", headers=user_headers, json={"label": "Renamed"}).status_code == 200
    assert client.delete(f"/api/v1/api-keys/{own_key_id}", headers=user_headers).status_code == 204

    # 4. Admin can create/update shared provider and create/update/delete shared model
    p_create = client.post(
        "/api/v1/api-keys/providers",
        headers=admin_headers,
        json={
            "slug": "admingateway",
            "display_name": "Admin Gateway",
            "adapter_type": "openai_compatible",
            "base_url": "https://api.admingateway.example/v1",
            "capabilities": ["chat"],
            "requires_api_key": True,
        },
    )
    assert p_create.status_code == 201
    p_update = client.patch(
        "/api/v1/api-keys/providers/admingateway",
        headers=admin_headers,
        json={"is_enabled": False},
    )
    assert p_update.status_code == 200
    assert p_update.json()["is_enabled"] is False

    m_create = client.post(
        "/api/v1/api-keys/models",
        headers=admin_headers,
        json={"provider": "admingateway", "model_id": "admin-model", "capability": "chat", "tier": "free", "priority": 5},
    )
    assert m_create.status_code == 201
    model_id = m_create.json()["id"]
    m_update = client.patch(
        f"/api/v1/api-keys/models/{model_id}",
        headers=admin_headers,
        json={"priority": 2, "is_enabled": False},
    )
    assert m_update.status_code == 200
    assert m_update.json()["priority"] == 2
    assert m_update.json()["is_enabled"] is False
    assert client.delete(f"/api/v1/api-keys/models/{model_id}", headers=admin_headers).status_code == 204
