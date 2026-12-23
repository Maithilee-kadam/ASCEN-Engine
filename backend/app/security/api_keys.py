import base64
import hashlib
import os
from datetime import datetime, timezone
from typing import Any, Optional
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session
from app.core.config import get_settings

# Dynamic runtime caches populated from SQLite (`provider_configs` & `provider_api_keys`).
# No provider names, base URLs, or model IDs are hardcoded in runtime vault logic.
_PROVIDER_CONFIGS: dict[str, dict[str, Any]] = {}
_DYNAMIC_KEYS: dict[str, tuple[str, str, set[str]]] = {}


def _get_fernet() -> Fernet:
    raw = get_settings().JWT_SECRET_KEY.encode("utf-8")
    derived = hashlib.sha256(b"ascen-api-key-vault:" + raw).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt_secret(plaintext: str) -> str:
    return _get_fernet().encrypt(plaintext.strip().encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> Optional[str]:
    try:
        return _get_fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, Exception):
        return None


def mask_secret(plaintext: str) -> str:
    clean = (plaintext or "").strip()
    if len(clean) <= 8:
        return "•" * max(len(clean), 6)
    prefix = clean[:6] if len(clean) >= 14 else clean[:3]
    suffix = clean[-4:]
    return f"{prefix}{'•' * 8}{suffix}"


def _env_key_for_provider(provider: str) -> str:
    cfg = _PROVIDER_CONFIGS.get(provider)
    env_var = (cfg or {}).get("env_var_name") or ""
    if not env_var:
        return ""
    settings = get_settings()
    val = getattr(settings, env_var, None)
    if val is None:
        val = os.getenv(env_var, "")
    return str(val or "").strip()


def refresh_dynamic_key_cache(db: Session) -> None:
    """Reloads enabled provider definitions and active encrypted keys from SQLite."""
    from app.database.models import ProviderApiKey, ProviderConfiguration

    cfg_rows = db.query(ProviderConfiguration).all()
    next_configs: dict[str, dict[str, Any]] = {}
    for c in cfg_rows:
        next_configs[c.slug] = {
            "id": c.id,
            "slug": c.slug,
            "display_name": c.display_name,
            "adapter_type": c.adapter_type,
            "base_url": c.base_url,
            "capabilities": list(c.capabilities or []),
            "requires_api_key": bool(c.requires_api_key),
            "docs_url": c.docs_url,
            "placeholder": c.placeholder,
            "env_var_name": c.env_var_name,
            "is_enabled": bool(c.is_enabled),
        }
    _PROVIDER_CONFIGS.clear()
    _PROVIDER_CONFIGS.update(next_configs)

    key_rows = (
        db.query(ProviderApiKey)
        .filter(ProviderApiKey.is_active.is_(True))
        .order_by(ProviderApiKey.updated_at.desc(), ProviderApiKey.created_at.desc())
        .all()
    )
    updated: dict[str, tuple[str, str, set[str]]] = {}
    for row in key_rows:
        if row.provider in updated:
            continue
        secret = decrypt_secret(row.encrypted_key)
        if secret:
            default_caps = next_configs.get(row.provider, {}).get("capabilities", [])
            caps = set(row.capabilities if row.capabilities else default_caps)
            updated[row.provider] = (row.id, secret, caps)

    _DYNAMIC_KEYS.clear()
    _DYNAMIC_KEYS.update(updated)


def clear_dynamic_key_cache() -> None:
    _DYNAMIC_KEYS.clear()
    _PROVIDER_CONFIGS.clear()


def get_cached_provider_config(provider: str) -> Optional[dict[str, Any]]:
    return _PROVIDER_CONFIGS.get(provider)


def get_all_cached_provider_configs() -> dict[str, dict[str, Any]]:
    return dict(_PROVIDER_CONFIGS)


def get_provider_base_url(provider: str) -> str:
    cfg = _PROVIDER_CONFIGS.get(provider)
    return str((cfg or {}).get("base_url") or "").strip()


def is_provider_enabled(provider: str) -> bool:
    cfg = _PROVIDER_CONFIGS.get(provider)
    if cfg is None:
        return True  # Allow directly registered mock providers in isolated tests
    return bool(cfg.get("is_enabled", True))


def get_effective_api_key(provider: str) -> str:
    """Returns active dynamic DB key if present, otherwise falls back to optional env var."""
    cached = _DYNAMIC_KEYS.get(provider)
    if cached and cached[1].strip():
        return cached[1].strip()
    return _env_key_for_provider(provider)


def get_effective_key_source(provider: str) -> str:
    """Returns 'dynamic' | 'environment' | 'none'."""
    if provider in _DYNAMIC_KEYS and _DYNAMIC_KEYS[provider][1].strip():
        return "dynamic"
    if _env_key_for_provider(provider):
        return "environment"
    return "none"


def active_dynamic_secret_values() -> list[str]:
    return [secret for _, secret, _ in _DYNAMIC_KEYS.values() if secret and len(secret) >= 8]


def is_capability_allowed_for_provider(provider: str, capability: str) -> bool:
    """Checks whether the active key or provider configuration permits the capability."""
    cfg = _PROVIDER_CONFIGS.get(provider)
    if cfg is not None and not cfg.get("is_enabled", True):
        return False
    cached = _DYNAMIC_KEYS.get(provider)
    if cached is not None:
        return capability in cached[2]
    if _env_key_for_provider(provider):
        return capability in (cfg or {}).get("capabilities", [])
    if cfg is not None and not cfg.get("requires_api_key", True) and cfg.get("is_enabled", True):
        return capability in cfg.get("capabilities", [])
    return False


def mark_dynamic_key_used(db: Session, provider: str) -> None:
    """Updates last_used_at ONLY when an actual API request executes using a dynamic key."""
    from app.database.models import ProviderApiKey

    cached = _DYNAMIC_KEYS.get(provider)
    if cached is None:
        return
    key_id = cached[0]
    row = db.query(ProviderApiKey).filter(ProviderApiKey.id == key_id).first()
    if row:
        row.last_used_at = datetime.now(timezone.utc)
        db.commit()


def has_any_configured_capability(capability: str) -> bool:
    """Dynamically checks if any enabled provider is configured for a given capability."""
    for slug, cfg in _PROVIDER_CONFIGS.items():
        if not cfg.get("is_enabled", True):
            continue
        if capability not in (cfg.get("capabilities") or []):
            continue
        if not cfg.get("requires_api_key", True):
            return True
        if get_effective_api_key(slug) and is_capability_allowed_for_provider(slug, capability):
            return True
    return False


def has_any_configured_chat_provider() -> bool:
    if has_any_configured_capability("chat"):
        return True
    # Fallback when cache hasn't been populated yet (e.g., direct unit tests)
    return any(bool(get_effective_api_key(slug)) for slug in _DYNAMIC_KEYS)
