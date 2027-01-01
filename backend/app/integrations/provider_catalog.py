"""Verified internal integration catalog and safe model/capability discovery.

Design rules:
- Only includes verified official provider endpoints and auth formats.
- Never invents endpoints, model IDs, pricing, or unsupported capabilities.
- Enforces HTTPS, SSRF checks, disabled redirects, timeouts, and response-size caps.
- Never logs, echoes, or includes API keys in error messages.
- Reuses existing adapters (`OpenAICompatibleProvider`, etc.) via `ProviderRegistry`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from app.core.exceptions import ValidationError
from app.schemas.api_key import ALL_KNOWN_CAPABILITIES, validate_safe_provider_url

MAX_DISCOVERY_RESPONSE_BYTES = 1_048_576  # 1 MB hard cap
DEFAULT_DISCOVERY_TIMEOUT_SECONDS = 12.0
MAX_AUTO_REGISTERED_MODELS = 12

# Capabilities genuinely implemented by `OpenAICompatibleProvider`
OPENAI_COMPAT_ADAPTER_CAPABILITIES: frozenset[str] = frozenset(
    {"chat", "reasoning", "code", "vision", "embedding"}
)


@dataclass(frozen=True)
class ProviderCatalogEntry:
    """Verified definition for a supported custom provider integration."""

    slug: str
    display_name: str
    aliases: tuple[str, ...]
    adapter_type: str
    base_url: str
    docs_url: str
    placeholder: str
    auth_scheme: str = "bearer"
    models_path: str = "/models"
    adapter_capabilities: frozenset[str] = field(
        default_factory=lambda: OPENAI_COMPAT_ADAPTER_CAPABILITIES
    )


@dataclass(frozen=True)
class DiscoveredModel:
    """Verified model returned by a provider's official models API."""

    model_id: str
    capabilities: tuple[str, ...]
    context_limit: Optional[int] = None
    tier: str = "free"  # Only set to "paid" when API explicitly reports non-zero pricing


@dataclass(frozen=True)
class ProviderDiscoveryResult:
    """Result of authenticating an API key and discovering live models."""

    models: list[DiscoveredModel]
    supported_capabilities: list[str]
    model_count_total: int


# Verified official endpoints (checked against official provider docs).
# Grok (xAI) is intentionally excluded by workspace policy.
PROVIDER_INTEGRATION_CATALOG: dict[str, ProviderCatalogEntry] = {
    "openai": ProviderCatalogEntry(
        slug="openai",
        display_name="OpenAI",
        aliases=("openai", "open-ai", "openai-api", "chatgpt"),
        adapter_type="openai_compatible",
        base_url="https://api.openai.com/v1",
        docs_url="https://platform.openai.com/api-keys",
        placeholder="sk-...",
    ),
    "groq": ProviderCatalogEntry(
        slug="groq",
        display_name="Groq",
        aliases=("groq", "groq-cloud", "groqcloud"),
        adapter_type="openai_compatible",
        base_url="https://api.groq.com/openai/v1",
        docs_url="https://console.groq.com/keys",
        placeholder="gsk_...",
    ),
    "deepseek": ProviderCatalogEntry(
        slug="deepseek",
        display_name="DeepSeek",
        aliases=("deepseek", "deep-seek", "deepseek-ai"),
        adapter_type="openai_compatible",
        base_url="https://api.deepseek.com",
        docs_url="https://platform.deepseek.com/api_keys",
        placeholder="sk-...",
    ),
    "mistral": ProviderCatalogEntry(
        slug="mistral",
        display_name="Mistral",
        aliases=("mistral", "mistral-ai", "mistralai"),
        adapter_type="openai_compatible",
        base_url="https://api.mistral.ai/v1",
        docs_url="https://console.mistral.ai/api-keys",
        placeholder="Paste Mistral API key...",
    ),
    "together": ProviderCatalogEntry(
        slug="together",
        display_name="Together AI",
        aliases=("together", "together-ai", "togetherai"),
        adapter_type="openai_compatible",
        base_url="https://api.together.xyz/v1",
        docs_url="https://api.together.ai/settings/api-keys",
        placeholder="Paste Together AI API key...",
    ),
    "fireworks": ProviderCatalogEntry(
        slug="fireworks",
        display_name="Fireworks AI",
        aliases=("fireworks", "fireworks-ai", "fireworksai"),
        adapter_type="openai_compatible",
        base_url="https://api.fireworks.ai/inference/v1",
        docs_url="https://fireworks.ai/account/api-keys",
        placeholder="fw_...",
    ),
    "cerebras": ProviderCatalogEntry(
        slug="cerebras",
        display_name="Cerebras",
        aliases=("cerebras", "cerebras-ai", "cerebrasai"),
        adapter_type="openai_compatible",
        base_url="https://api.cerebras.ai/v1",
        docs_url="https://cloud.cerebras.ai/",
        placeholder="csk-...",
    ),
}

_ALIAS_INDEX: dict[str, ProviderCatalogEntry] = {}
for _entry in PROVIDER_INTEGRATION_CATALOG.values():
    _ALIAS_INDEX[_entry.slug] = _entry
    for _alias in _entry.aliases:
        _ALIAS_INDEX[_alias] = _entry


def _normalize_lookup_key(raw_name: str) -> str:
    cleaned = re.sub(r"\s+", " ", (raw_name or "").strip()).lower()
    return re.sub(r"[^a-z0-9_-]+", "-", cleaned).strip("-_")


# Aliases for existing built-in providers so entering e.g. "Gemini API" under
# Custom never creates a bogus unintegrated duplicate provider record.
BUILTIN_PROVIDER_ALIASES: dict[str, tuple[str, ...]] = {
    "gemini": (
        "gemini",
        "google-gemini",
        "gemini-api",
        "google-gemini-api",
        "google-ai",
        "google-ai-studio",
        "google-generative-ai",
        "google",
    ),
    "openrouter": ("openrouter", "open-router", "openrouter-api"),
    "huggingface": ("huggingface", "hugging-face", "hf", "huggingface-api", "hugging-face-api"),
    "cohere": ("cohere", "cohere-api", "cohere-ai"),
    "pollinations": ("pollinations", "pollinations-ai", "pollinationsai"),
    "aihorde": ("aihorde", "ai-horde", "horde"),
    "cloudflare": ("cloudflare", "cloudflare-ai", "cloudflare-workers-ai", "workers-ai", "cf-ai"),
}

_BUILTIN_ALIAS_INDEX: dict[str, str] = {}
for _builtin_slug, _aliases in BUILTIN_PROVIDER_ALIASES.items():
    for _a in _aliases:
        _BUILTIN_ALIAS_INDEX[_a] = _builtin_slug


# Unambiguous official API key prefixes used ONLY as a safe single-target hint
# when a user enters a custom nickname (e.g., "Gem" with a real Gemini key).
# Never includes ambiguous prefixes (such as bare "sk-"), and never sprays a
# key across multiple providers.
_KEY_PREFIX_TO_PROVIDER: tuple[tuple[str, int, str], ...] = (
    ("sk-or-v1-", 20, "openrouter"),
    ("AIza", 25, "gemini"),
    ("AQ.", 16, "gemini"),
    ("gsk_", 16, "groq"),
    ("hf_", 16, "huggingface"),
    ("csk-", 16, "cerebras"),
    ("fw_", 16, "fireworks"),
    ("co-", 16, "cohere"),
)


def detect_provider_by_api_key(api_key: str) -> Optional[str]:
    """Identifies a single trusted provider slug from an unambiguous API key prefix."""
    clean = (api_key or "").strip()
    if not clean:
        return None
    for prefix, min_len, slug in _KEY_PREFIX_TO_PROVIDER:
        if clean.startswith(prefix) and len(clean) >= min_len:
            return slug
    return None


def resolve_builtin_provider_slug(raw_name: str) -> Optional[str]:
    """Maps a provider name/alias to an existing built-in provider slug, if any."""
    norm = _normalize_lookup_key(raw_name)
    if not norm:
        return None
    if norm in _BUILTIN_ALIAS_INDEX:
        return _BUILTIN_ALIAS_INDEX[norm]
    compact = norm.replace("-", "").replace("_", "")
    for key, slug in _BUILTIN_ALIAS_INDEX.items():
        if key.replace("-", "").replace("_", "") == compact:
            return slug
    return None


def lookup_catalog_provider(raw_name: str) -> Optional[ProviderCatalogEntry]:
    """Resolves a user-supplied custom provider name to a verified catalog entry."""
    norm = _normalize_lookup_key(raw_name)
    if not norm or norm in ("grok", "xai", "custom"):
        return None
    if norm in _ALIAS_INDEX:
        return _ALIAS_INDEX[norm]
    compact = norm.replace("-", "").replace("_", "")
    for key, entry in _ALIAS_INDEX.items():
        if key.replace("-", "").replace("_", "") == compact:
            return entry
    return None


def _extract_context_limit(item: dict[str, Any]) -> Optional[int]:
    for field_name in ("context_window", "context_length", "max_context_length", "inputTokenLimit"):
        val = item.get(field_name)
        if isinstance(val, int) and val > 0:
            return val
    return None


def _infer_tier_from_metadata(item: dict[str, Any]) -> str:
    pricing = item.get("pricing")
    if isinstance(pricing, dict):
        for k in ("prompt", "completion", "input", "output"):
            raw = pricing.get(k)
            try:
                if raw is not None and float(raw) > 0:
                    return "paid"
            except (TypeError, ValueError):
                continue
    return "free"


def _detect_model_capabilities(
    item: dict[str, Any],
    model_id: str,
    adapter_capabilities: frozenset[str],
) -> list[str]:
    """Determines capabilities conservatively from model metadata & model family name.

    Strictly intersected with `adapter_capabilities` so ASCEN never advertises a
    capability the adapter cannot actually execute.
    """
    low_id = model_id.lower()
    item_type = str(item.get("type") or "").strip().lower()

    # Non-chat specialized models we must NOT register as chat models
    if any(tok in low_id for tok in ("whisper", "distil-whisper", "transcribe", "tts", "playai-tts", "orpheus", "guard", "safeguard", "rerank", "moderation")):
        return []
    if item_type in ("image", "audio", "moderation", "rerank"):
        return []

    caps: list[str] = []

    def _add(cap: str) -> None:
        if cap in adapter_capabilities and cap in ALL_KNOWN_CAPABILITIES and cap not in caps:
            caps.append(cap)

    # Check explicit metadata capability objects if present (e.g., Mistral returns `capabilities` dict)
    meta_caps = item.get("capabilities")
    if isinstance(meta_caps, dict):
        if meta_caps.get("completion_chat") is True:
            _add("chat")
        if meta_caps.get("vision") is True:
            _add("vision")
        if meta_caps.get("function_calling") is True and "chat" in caps:
            _add("code")
    elif isinstance(meta_caps, list):
        for raw_cap in meta_caps:
            c = str(raw_cap).strip().lower()
            if c in ALL_KNOWN_CAPABILITIES:
                _add(c)

    # Embedding models
    if item_type == "embedding" or any(tok in low_id for tok in ("embed", "bge-", "e5-", "voyage")):
        _add("embedding")
        return caps

    # Image generation models (unsupported by OpenAI-compatible chat/embed adapter)
    if any(tok in low_id for tok in ("flux", "stable-diffusion", "sdxl", "imagen", "dall-e")):
        return []

    # Chat / text generation models
    _add("chat")

    # Vision indicators
    modalities = item.get("input_modalities") or (
        (item.get("architecture") or {}).get("input_modalities")
        if isinstance(item.get("architecture"), dict)
        else None
    )
    if isinstance(modalities, list) and any(str(m).lower() == "image" for m in modalities):
        _add("vision")
    elif any(tok in low_id for tok in ("vision", "pixtral", "-vl-", "-vl", "llava", "scout", "maverick")):
        _add("vision")

    # Reasoning indicators
    if any(tok in low_id for tok in ("reasoner", "deepseek-r1", "-r1-", "/r1", "qwq", "thinking", "o1-", "o3-")):
        _add("reasoning")

    # Code indicators
    if any(tok in low_id for tok in ("coder", "codestral", "devstral", "starcoder", "codellama", "qwen2.5-coder")):
        _add("code")

    return caps


def _build_auth_headers(entry: ProviderCatalogEntry, api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if entry.auth_scheme == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _parse_models_payload(
    payload: Any,
    entry: ProviderCatalogEntry,
) -> ProviderDiscoveryResult:
    raw_items: list[Any]
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        raw_items = payload["data"]
    elif isinstance(payload, list):
        # Some compatible providers (e.g., Together AI) return a top-level JSON list
        raw_items = payload
    else:
        raise ValidationError(
            f"Provider '{entry.display_name}' returned an unexpected model list format."
        )

    discovered: list[DiscoveredModel] = []
    seen_ids: set[str] = set()
    supported_caps: list[str] = []

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if item.get("active") is False:
            continue
        model_id = str(item.get("id") or item.get("name") or "").strip()
        if not model_id or len(model_id) > 160 or model_id in seen_ids:
            continue
        caps = _detect_model_capabilities(item, model_id, entry.adapter_capabilities)
        if not caps:
            continue
        seen_ids.add(model_id)
        for c in caps:
            if c not in supported_caps:
                supported_caps.append(c)
        discovered.append(
            DiscoveredModel(
                model_id=model_id,
                capabilities=tuple(caps),
                context_limit=_extract_context_limit(item),
                tier=_infer_tier_from_metadata(item),
            )
        )

    if not discovered:
        raise ValidationError(
            f"Connected to '{entry.display_name}', but no compatible models were discovered. "
            "The provider cannot be marked Connected yet."
        )

    # Prefer general chat models first when selecting the auto-registered subset
    discovered.sort(
        key=lambda m: (
            0 if "chat" in m.capabilities else 1,
            0 if m.tier == "free" else 1,
            m.model_id.lower(),
        )
    )
    return ProviderDiscoveryResult(
        models=discovered[:MAX_AUTO_REGISTERED_MODELS],
        supported_capabilities=supported_caps,
        model_count_total=len(discovered),
    )


async def discover_and_validate_provider(
    entry: ProviderCatalogEntry,
    api_key: str,
    *,
    timeout_seconds: float = DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
    max_response_bytes: int = MAX_DISCOVERY_RESPONSE_BYTES,
) -> ProviderDiscoveryResult:
    """Authenticates a key and discovers live models using a verified catalog entry.

    Security guarantees:
    - Re-validates the HTTPS base URL against SSRF rules.
    - Disables HTTP redirects (`follow_redirects=False`).
    - Applies strict request timeout and streaming response-size limit.
    - Never echoes or logs the API key.
    """
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValidationError("API key is required.")

    try:
        safe_base = validate_safe_provider_url(entry.base_url).rstrip("/")
    except ValueError as exc:
        raise ValidationError(f"Blocked unsafe provider endpoint: {exc}")

    url = f"{safe_base}{entry.models_path}"
    headers = _build_auth_headers(entry, clean_key)
    timeout = httpx.Timeout(timeout_seconds, connect=6.0, read=timeout_seconds)

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if 300 <= resp.status_code < 400:
                    raise ValidationError(
                        f"Provider '{entry.display_name}' returned an unsafe redirect (HTTP {resp.status_code})."
                    )
                if resp.status_code in (401, 403):
                    raise ValidationError(
                        f"Authentication failed for '{entry.display_name}' (HTTP {resp.status_code}). "
                        "Please verify your API key."
                    )
                if resp.status_code == 429:
                    raise ValidationError(
                        f"Provider '{entry.display_name}' rate-limited the validation request (HTTP 429). "
                        "Please try again shortly."
                    )
                if resp.status_code >= 400:
                    raise ValidationError(
                        f"Provider '{entry.display_name}' validation failed (HTTP {resp.status_code})."
                    )

                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in resp.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > max_response_bytes:
                        raise ValidationError(
                            f"Provider '{entry.display_name}' model response exceeded the safe size limit."
                        )
                    chunks.append(chunk)
                raw_body = b"".join(chunks)
    except ValidationError:
        raise
    except httpx.TimeoutException:
        raise ValidationError(
            f"Connection to '{entry.display_name}' timed out during API key validation."
        )
    except httpx.HTTPError:
        raise ValidationError(
            f"Could not reach '{entry.display_name}' to validate the API key."
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValidationError(
            f"Provider '{entry.display_name}' returned invalid JSON during model discovery."
        )

    return _parse_models_payload(payload, entry)


GEMINI_ADAPTER_CAPABILITIES: frozenset[str] = frozenset(
    {"chat", "reasoning", "vision", "embedding", "stt", "tts"}
)

_NON_TEXT_MODEL_RE = re.compile(
    r"(?:^|[-_/:.])(?:image|imagen|computer-use|robotics|tts|transcribe|whisper|embedding|embed|live|audio|veo)(?:$|[-_/:.])",
    re.IGNORECASE,
)


def is_non_text_generation_model(model_id: str) -> bool:
    """True for image-gen, computer-use, audio/TTS/STT, embedding, live, or video models
    that must never be selected for ordinary chat, code, reasoning, or vision text routing.
    """
    raw = (model_id or "").strip()
    if not raw:
        return False
    return bool(_NON_TEXT_MODEL_RE.search(raw))


def _parse_gemini_models_payload(payload: Any) -> ProviderDiscoveryResult:
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise ValidationError(
            "Google Gemini returned an unexpected model list format."
        )

    discovered: list[DiscoveredModel] = []
    seen_ids: set[str] = set()
    supported_caps: list[str] = []

    for item in payload["models"]:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        model_id = raw_name[len("models/"):] if raw_name.startswith("models/") else raw_name
        if not model_id or len(model_id) > 160 or model_id in seen_ids:
            continue
        methods = item.get("supportedGenerationMethods") or []
        method_set = {str(m) for m in methods if isinstance(m, str)}
        low_id = model_id.lower()
        caps: list[str] = []
        if "generateContent" in method_set:
            if "gemini" in low_id and not is_non_text_generation_model(model_id):
                caps.append("chat")
                if "pro" in low_id or "flash" in low_id or "thinking" in low_id:
                    caps.append("vision")
                if "thinking" in low_id or "pro" in low_id:
                    caps.append("reasoning")
            elif "tts" in low_id:
                caps.append("tts")
        if "embedContent" in method_set:
            caps.append("embedding")
        if not caps:
            continue
        caps = [c for c in caps if c in GEMINI_ADAPTER_CAPABILITIES]
        if not caps:
            continue
        seen_ids.add(model_id)
        for c in caps:
            if c not in supported_caps:
                supported_caps.append(c)
        ctx_val = item.get("inputTokenLimit")
        ctx_limit = ctx_val if isinstance(ctx_val, int) and ctx_val > 0 else None
        discovered.append(
            DiscoveredModel(
                model_id=model_id,
                capabilities=tuple(caps),
                context_limit=ctx_limit,
                tier="free",
            )
        )

    if not discovered:
        raise ValidationError(
            "Connected to Google Gemini, but no compatible models were discovered. "
            "Gemini cannot be marked Connected yet."
        )

    discovered.sort(
        key=lambda m: (
            0 if "chat" in m.capabilities else 1,
            m.model_id.lower(),
        )
    )
    return ProviderDiscoveryResult(
        models=discovered[:MAX_AUTO_REGISTERED_MODELS],
        supported_capabilities=supported_caps,
        model_count_total=len(discovered),
    )


async def discover_gemini_models(
    base_url: str,
    api_key: str,
    *,
    timeout_seconds: float = DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
    max_response_bytes: int = MAX_DISCOVERY_RESPONSE_BYTES,
) -> ProviderDiscoveryResult:
    """Validates a Google Gemini API key and discovers supported models securely.

    Uses the `x-goog-api-key` header (never query strings) so credentials cannot
    leak into URLs or access logs. Enforces SSRF check, disabled redirects,
    strict timeout, and streaming response-size cap.
    """
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValidationError("API key is required.")

    try:
        safe_base = validate_safe_provider_url(base_url).rstrip("/")
    except ValueError as exc:
        raise ValidationError(f"Blocked unsafe provider endpoint: {exc}")

    url = f"{safe_base}/models"
    headers = {"Accept": "application/json", "x-goog-api-key": clean_key}
    timeout = httpx.Timeout(timeout_seconds, connect=6.0, read=timeout_seconds)

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if 300 <= resp.status_code < 400:
                    raise ValidationError(
                        f"Google Gemini returned an unsafe redirect (HTTP {resp.status_code})."
                    )
                if resp.status_code in (401, 403):
                    raise ValidationError(
                        f"Authentication failed for 'Google Gemini' (HTTP {resp.status_code}). "
                        "Please verify your API key."
                    )
                if resp.status_code == 429:
                    raise ValidationError(
                        "Google Gemini rate-limited the validation request (HTTP 429). "
                        "Please try again shortly."
                    )

                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in resp.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > max_response_bytes:
                        raise ValidationError(
                            "Google Gemini model response exceeded the safe size limit."
                        )
                    chunks.append(chunk)
                raw_body = b"".join(chunks)
                if resp.status_code >= 400:
                    text_low = raw_body.decode("utf-8", errors="ignore").lower()
                    if resp.status_code == 400 and ("api_key_invalid" in text_low or "api key not valid" in text_low):
                        raise ValidationError(
                            "Authentication failed for 'Google Gemini': invalid API key."
                        )
                    raise ValidationError(
                        f"Google Gemini validation failed (HTTP {resp.status_code})."
                    )
    except ValidationError:
        raise
    except httpx.TimeoutException:
        raise ValidationError(
            "Connection to 'Google Gemini' timed out during API key validation."
        )
    except httpx.HTTPError:
        raise ValidationError(
            "Could not reach 'Google Gemini' to validate the API key."
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValidationError(
            "Google Gemini returned invalid JSON during model discovery."
        )

    return _parse_gemini_models_payload(payload)
