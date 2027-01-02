import base64
import hashlib
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator, Optional
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session
from app.core.config import get_settings

# Sentinel owner key for legacy system-wide rows that have created_by_user_id=None.
# User-owned keys are NEVER stored under or resolved from this sentinel.
_SYSTEM_USER_ID = "__system__"

# Thread-safe dynamic runtime caches populated from SQLite (`provider_configs` & `provider_api_keys`).
# `_DYNAMIC_KEYS` is strictly isolated by `(user_id, provider)` so one user's key
# can never overwrite, invalidate, or be used by another user.
# Each entry holds an ordered list of active `(key_id, secret, caps)` tuples
# (newest first) to support multi-key pooling & automatic failover per provider.
_CACHE_LOCK = threading.RLock()
_PROVIDER_CONFIGS: dict[str, dict[str, Any]] = {}
_DYNAMIC_KEYS: dict[tuple[str, str], list[tuple[str, str, set[str]]]] = {}
# Per-key cooldown table: `{key_id: (expires_at_epoch, reason)}`
_KEY_COOLDOWNS: dict[str, tuple[float, str]] = {}

# Per-request/async-task user & key scope for provider adapters that call get_effective_api_key(provider)
_CURRENT_USER_ID: ContextVar[Optional[str]] = ContextVar("ascen_api_key_user_id", default=None)
_CURRENT_KEY_ID: ContextVar[Optional[str]] = ContextVar("ascen_api_key_id", default=None)


@contextmanager
def use_api_key_user(user_id: Optional[str]) -> Iterator[None]:
    """Binds the current async/sync execution context to a specific user's API keys."""
    token = _CURRENT_USER_ID.set(user_id)
    try:
        yield
    finally:
        _CURRENT_USER_ID.reset(token)


@contextmanager
def use_api_key_id(key_id: Optional[str]) -> Iterator[None]:
    """Pins the current async/sync execution context to a specific active dynamic key ID."""
    token = _CURRENT_KEY_ID.set(key_id)
    try:
        yield
    finally:
        _CURRENT_KEY_ID.reset(token)


def mark_dynamic_key_cooldown(
    key_id: str,
    duration_seconds: float,
    *,
    reason: str = "rate_limit",
) -> None:
    """Marks a single API key temporarily cooled down so OmniRouter rotates to the next key."""
    if not key_id:
        return
    ttl = min(max(float(duration_seconds or 60.0), 15.0), 86400.0)
    with _CACHE_LOCK:
        _KEY_COOLDOWNS[key_id] = (time.time() + ttl, reason)


def get_dynamic_key_cooldown(key_id: str) -> Optional[tuple[float, str]]:
    """Returns (remaining_seconds, reason) if the given key is currently on cooldown."""
    if not key_id:
        return None
    now = time.time()
    with _CACHE_LOCK:
        entry = _KEY_COOLDOWNS.get(key_id)
        if not entry:
            return None
        expires_at, reason = entry
        remaining = expires_at - now
        if remaining > 0:
            return remaining, reason
        _KEY_COOLDOWNS.pop(key_id, None)
        return None


def clear_dynamic_key_cooldowns() -> None:
    with _CACHE_LOCK:
        _KEY_COOLDOWNS.clear()


def _resolve_owner_id(user_id: Optional[str]) -> Optional[str]:
    if user_id is not None:
        return user_id
    return _CURRENT_USER_ID.get()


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
    with _CACHE_LOCK:
        cfg = _PROVIDER_CONFIGS.get(provider)
    env_var = (cfg or {}).get("env_var_name") or ""
    if not env_var:
        return ""
    settings = get_settings()
    val = getattr(settings, env_var, None)
    if val is None:
        val = os.getenv(env_var, "")
    return str(val or "").strip()


def _get_pool_locked(provider: str, user_id: Optional[str] = None) -> list[tuple[str, str, set[str]]]:
    owner_id = _resolve_owner_id(user_id)
    if owner_id:
        entries = _DYNAMIC_KEYS.get((owner_id, provider))
        if entries:
            return entries
    # Only fall back to legacy system-owned keys (created_by_user_id=None), NEVER another user's key
    return _DYNAMIC_KEYS.get((_SYSTEM_USER_ID, provider), [])


def _is_key_cooled_locked(key_id: str, now: float) -> bool:
    entry = _KEY_COOLDOWNS.get(key_id)
    if not entry:
        return False
    expires_at, _ = entry
    if expires_at > now:
        return True
    _KEY_COOLDOWNS.pop(key_id, None)
    return False


def _lookup_cached_key(
    provider: str,
    user_id: Optional[str] = None,
    *,
    key_id: Optional[str] = None,
) -> Optional[tuple[str, str, set[str]]]:
    target_key_id = key_id if key_id is not None else _CURRENT_KEY_ID.get()
    now = time.time()
    with _CACHE_LOCK:
        pool = _get_pool_locked(provider, user_id=user_id)
        if not pool:
            return None
        if target_key_id:
            for item in pool:
                if item[0] == target_key_id:
                    return item
            return None
        # Prefer the first active non-cooled-down key
        for item in pool:
            if not _is_key_cooled_locked(item[0], now):
                return item
        return pool[0]


def list_active_dynamic_key_ids(
    provider: str,
    user_id: Optional[str] = None,
    *,
    capability: Optional[str] = None,
    include_cooled: bool = False,
) -> list[str]:
    """Returns ordered active dynamic key IDs for `(user_id, provider)` (skipping cooled keys by default)."""
    now = time.time()
    with _CACHE_LOCK:
        pool = list(_get_pool_locked(provider, user_id=user_id))
        out: list[str] = []
        for kid, secret, caps in pool:
            if not secret.strip():
                continue
            if capability is not None and capability not in caps:
                continue
            if not include_cooled and _is_key_cooled_locked(kid, now):
                continue
            out.append(kid)
        return out


def refresh_dynamic_key_cache(db: Session) -> None:
    """Atomically reloads enabled provider definitions and active encrypted keys from SQLite."""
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

    key_rows = (
        db.query(ProviderApiKey)
        .filter(ProviderApiKey.is_active.is_(True))
        .order_by(ProviderApiKey.updated_at.desc(), ProviderApiKey.created_at.desc())
        .all()
    )
    updated: dict[tuple[str, str], list[tuple[str, str, set[str]]]] = {}
    active_ids: set[str] = set()
    for row in key_rows:
        owner_id = row.created_by_user_id or _SYSTEM_USER_ID
        cache_key = (owner_id, row.provider)
        secret = decrypt_secret(row.encrypted_key)
        if secret:
            default_caps = next_configs.get(row.provider, {}).get("capabilities", [])
            caps = set(row.capabilities if row.capabilities else default_caps)
            updated.setdefault(cache_key, []).append((row.id, secret, caps))
            active_ids.add(row.id)

    with _CACHE_LOCK:
        _PROVIDER_CONFIGS.clear()
        _PROVIDER_CONFIGS.update(next_configs)
        _DYNAMIC_KEYS.clear()
        _DYNAMIC_KEYS.update(updated)
        stale_cd = [kid for kid in _KEY_COOLDOWNS if kid not in active_ids]
        for kid in stale_cd:
            _KEY_COOLDOWNS.pop(kid, None)


def refresh_user_provider_keys(
    db: Session,
    user_id: Optional[str],
    provider: Optional[str] = None,
) -> None:
    """Refreshes cached dynamic keys ONLY for the given user (and optional provider).

    Guarantees that creating, updating, or deleting one user's API key never
    invalidates or modifies any other user's cached key entry.
    """
    from app.database.models import ProviderApiKey

    owner_id = user_id or _SYSTEM_USER_ID
    q = db.query(ProviderApiKey).filter(ProviderApiKey.is_active.is_(True))
    if user_id is None:
        q = q.filter(ProviderApiKey.created_by_user_id.is_(None))
    else:
        q = q.filter(ProviderApiKey.created_by_user_id == user_id)
    if provider is not None:
        q = q.filter(ProviderApiKey.provider == provider)

    rows = q.order_by(ProviderApiKey.updated_at.desc(), ProviderApiKey.created_at.desc()).all()

    with _CACHE_LOCK:
        default_caps_map = {slug: list(cfg.get("capabilities", [])) for slug, cfg in _PROVIDER_CONFIGS.items()}
        new_entries: dict[tuple[str, str], list[tuple[str, str, set[str]]]] = {}
        kept_ids: set[str] = set()
        for row in rows:
            cache_key = (owner_id, row.provider)
            secret = decrypt_secret(row.encrypted_key)
            if secret:
                default_caps = default_caps_map.get(row.provider, [])
                caps = set(row.capabilities if row.capabilities else default_caps)
                new_entries.setdefault(cache_key, []).append((row.id, secret, caps))
                kept_ids.add(row.id)

        if provider is not None:
            cache_key = (owner_id, provider)
            old_ids = {kid for kid, _, _ in _DYNAMIC_KEYS.get(cache_key, [])}
            if cache_key in new_entries:
                _DYNAMIC_KEYS[cache_key] = new_entries[cache_key]
            else:
                _DYNAMIC_KEYS.pop(cache_key, None)
            for kid in old_ids - kept_ids:
                _KEY_COOLDOWNS.pop(kid, None)
        else:
            stale_keys = [k for k in _DYNAMIC_KEYS if k[0] == owner_id]
            old_ids = {kid for k in stale_keys for kid, _, _ in _DYNAMIC_KEYS.get(k, [])}
            for k in stale_keys:
                _DYNAMIC_KEYS.pop(k, None)
            _DYNAMIC_KEYS.update(new_entries)
            for kid in old_ids - kept_ids:
                _KEY_COOLDOWNS.pop(kid, None)


def clear_dynamic_key_cache() -> None:
    with _CACHE_LOCK:
        _DYNAMIC_KEYS.clear()
        _PROVIDER_CONFIGS.clear()
        _KEY_COOLDOWNS.clear()


def get_cached_provider_config(provider: str) -> Optional[dict[str, Any]]:
    with _CACHE_LOCK:
        return _PROVIDER_CONFIGS.get(provider)


def get_all_cached_provider_configs() -> dict[str, dict[str, Any]]:
    with _CACHE_LOCK:
        return dict(_PROVIDER_CONFIGS)


def get_provider_base_url(provider: str) -> str:
    with _CACHE_LOCK:
        cfg = _PROVIDER_CONFIGS.get(provider)
    return str((cfg or {}).get("base_url") or "").strip()


def is_provider_enabled(provider: str) -> bool:
    with _CACHE_LOCK:
        cfg = _PROVIDER_CONFIGS.get(provider)
    if cfg is None:
        return True  # Allow directly registered mock providers in isolated tests
    return bool(cfg.get("is_enabled", True))


def get_effective_api_key(provider: str, user_id: Optional[str] = None) -> str:
    """Returns the active dynamic DB key for `(user_id, provider)` or optional env var."""
    cached = _lookup_cached_key(provider, user_id=user_id)
    if cached and cached[1].strip():
        return cached[1].strip()
    return _env_key_for_provider(provider)


def get_effective_key_source(provider: str, user_id: Optional[str] = None) -> str:
    """Returns 'dynamic' | 'environment' | 'none' strictly scoped to the caller."""
    cached = _lookup_cached_key(provider, user_id=user_id)
    if cached and cached[1].strip():
        return "dynamic"
    if _env_key_for_provider(provider):
        return "environment"
    return "none"


def active_dynamic_secret_values() -> list[str]:
    with _CACHE_LOCK:
        return [
            secret
            for pool in _DYNAMIC_KEYS.values()
            for _, secret, _ in pool
            if secret and len(secret) >= 8
        ]


def is_capability_allowed_for_provider(
    provider: str,
    capability: str,
    user_id: Optional[str] = None,
) -> bool:
    """Checks whether any active key or provider configuration permits the capability."""
    with _CACHE_LOCK:
        cfg = _PROVIDER_CONFIGS.get(provider)
        if cfg is not None and not cfg.get("is_enabled", True):
            return False
        pool = list(_get_pool_locked(provider, user_id=user_id))
    if pool:
        return any(capability in caps for _, secret, caps in pool if secret.strip())
    if _env_key_for_provider(provider):
        return capability in (cfg or {}).get("capabilities", [])
    if cfg is not None and not cfg.get("requires_api_key", True) and cfg.get("is_enabled", True):
        return capability in cfg.get("capabilities", [])
    return False


def mark_dynamic_key_used(
    db: Session,
    provider: str,
    user_id: Optional[str] = None,
    key_id: Optional[str] = None,
) -> None:
    """Updates last_used_at ONLY for the calling user's active dynamic key."""
    from app.database.models import ProviderApiKey

    cached = _lookup_cached_key(provider, user_id=user_id, key_id=key_id)
    if cached is None:
        return
    used_id = cached[0]
    row = db.query(ProviderApiKey).filter(ProviderApiKey.id == used_id).first()
    if row:
        row.last_used_at = datetime.now(timezone.utc)
        db.commit()


def has_any_configured_capability(
    capability: str,
    user_id: Optional[str] = None,
    *,
    include_any_user_presence: bool = False,
) -> bool:
    """Dynamically checks if any enabled provider is configured for a given capability.

    When `include_any_user_presence=True` (used ONLY for the boolean health probe),
    returns True if at least one active cached key exists with the capability without
    ever decrypting or exposing any key value.
    """
    with _CACHE_LOCK:
        configs = list(_PROVIDER_CONFIGS.items())
        dynamic_snapshot = list(_DYNAMIC_KEYS.items()) if include_any_user_presence else []

    for slug, cfg in configs:
        if not cfg.get("is_enabled", True):
            continue
        if capability not in (cfg.get("capabilities") or []):
            continue
        if not cfg.get("requires_api_key", True):
            return True
        if get_effective_api_key(slug, user_id=user_id) and is_capability_allowed_for_provider(
            slug, capability, user_id=user_id
        ):
            return True
        if include_any_user_presence:
            for (_, prov_slug), pool in dynamic_snapshot:
                if prov_slug == slug and any(secret.strip() and capability in caps for _, secret, caps in pool):
                    return True
    return False


def has_any_configured_chat_provider(user_id: Optional[str] = None) -> bool:
    if has_any_configured_capability("chat", user_id=user_id):
        return True
    # Fallback when cache hasn't been populated yet (e.g., direct unit tests)
    owner_id = _resolve_owner_id(user_id)
    with _CACHE_LOCK:
        if owner_id:
            return any(
                k[0] in (owner_id, _SYSTEM_USER_ID)
                and any(bool(s.strip()) and ("chat" in c) for _, s, c in pool)
                for k, pool in _DYNAMIC_KEYS.items()
            )
        return any(
            k[0] == _SYSTEM_USER_ID
            and any(bool(s.strip()) and ("chat" in c) for _, s, c in pool)
            for k, pool in _DYNAMIC_KEYS.items()
        )
