import ipaddress
import re
from datetime import datetime
from typing import Any, Literal, Optional
from urllib.parse import urlparse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
ALL_KNOWN_CAPABILITIES = frozenset(
    {
        "chat",
        "reasoning",
        "code",
        "vision",
        "image_generation",
        "stt",
        "tts",
        "embedding",
        "rerank",
    }
)
RESERVED_CUSTOM_SLUGS = frozenset({"custom", "grok", "xai"})


def normalize_custom_provider_name(raw_name: str) -> tuple[str, str]:
    """Validates and normalizes a custom provider name into `(display_name, slug)`.

    Rejects empty names, names without usable alphanumeric characters, oversized
    names, and policy-blocked/reserved identifiers.
    """
    display = re.sub(r"\s+", " ", (raw_name or "").strip())
    if len(display) < 2:
        raise ValueError("Provider Name must be at least 2 characters.")
    if len(display) > 120:
        raise ValueError("Provider Name must be 120 characters or fewer.")
    slug = re.sub(r"[^a-z0-9_-]+", "-", display.lower()).strip("-_")
    slug = re.sub(r"-{2,}", "-", slug)[:48].strip("-_")
    if not SLUG_RE.match(slug):
        raise ValueError("Provider Name must contain at least 2 letters or digits.")
    if slug in RESERVED_CUSTOM_SLUGS:
        if slug in ("grok", "xai"):
            raise ValueError("This provider is disabled by workspace policy.")
        raise ValueError("Please choose a specific provider name instead of 'custom'.")
    return display, slug


def validate_safe_provider_url(url: str) -> str:
    """Rejects non-HTTPS, credential-bearing, loopback, private, and metadata URLs (SSRF guard)."""
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme != "https":
        raise ValueError("Provider base URL must use HTTPS.")
    if parsed.username or parsed.password:
        raise ValueError("Provider base URL must not contain embedded credentials.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Provider base URL must include a valid hostname.")
    if host in ("localhost", "metadata.google.internal") or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Provider base URL cannot target internal or local hosts.")
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValueError("Provider base URL cannot target private or loopback IP addresses.")
    except ValueError as exc:
        if "cannot target" in str(exc):
            raise
    return clean


class ApiKeyCreateRequest(BaseModel):
    label: str = Field(min_length=2, max_length=120)
    provider: str = Field(min_length=2, max_length=48)
    custom_provider_name: Optional[str] = Field(default=None, max_length=120)
    api_key: str = Field(min_length=8, max_length=512)
    capabilities: Optional[list[str]] = None
    is_active: bool = True

    @field_validator("provider")
    @classmethod
    def clean_provider(cls, v: str) -> str:
        val = v.strip().lower()
        if not SLUG_RE.match(val):
            raise ValueError("Invalid provider identifier.")
        return val

    @model_validator(mode="after")
    def validate_custom_provider(self) -> "ApiKeyCreateRequest":
        if self.provider == "custom":
            display, _ = normalize_custom_provider_name(self.custom_provider_name or "")
            self.custom_provider_name = display
        elif self.custom_provider_name is not None:
            cleaned = self.custom_provider_name.strip()
            self.custom_provider_name = cleaned or None
        return self


class ApiKeyUpdateRequest(BaseModel):
    label: Optional[str] = Field(default=None, min_length=2, max_length=120)
    api_key: Optional[str] = Field(default=None, min_length=8, max_length=512)
    capabilities: Optional[list[str]] = None
    is_active: Optional[bool] = None


class ApiKeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    label: str
    provider: str
    provider_display_name: str
    key_mask: str
    capabilities: list[str]
    is_active: bool
    last_used_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    integration_status: Optional[str] = None
    integration_message: Optional[str] = None
    discovered_models_count: int = 0
    discovered_models: list[str] = Field(default_factory=list)


class ProviderCreateRequest(BaseModel):
    slug: str = Field(min_length=2, max_length=48)
    display_name: str = Field(min_length=2, max_length=120)
    adapter_type: Literal[
        "openai_compatible", "openrouter", "gemini", "huggingface", "cohere", "pollinations"
    ] = "openai_compatible"
    base_url: str = Field(min_length=8, max_length=255)
    capabilities: list[str] = Field(default_factory=lambda: ["chat"])
    requires_api_key: bool = True
    docs_url: str = Field(default="", max_length=255)
    placeholder: str = Field(default="", max_length=120)
    is_enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, v: str) -> str:
        return validate_safe_provider_url(v)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str) -> str:
        val = v.strip().lower()
        if not SLUG_RE.match(val):
            raise ValueError("Slug must contain lowercase letters, digits, hyphens, or underscores.")
        if val in ("grok", "xai"):
            raise ValueError("This provider is disabled by workspace policy.")
        return val


class ProviderUpdateRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    base_url: Optional[str] = Field(default=None, min_length=8, max_length=255)
    capabilities: Optional[list[str]] = None
    requires_api_key: Optional[bool] = None
    is_enabled: Optional[bool] = None

    @field_validator("base_url")
    @classmethod
    def check_optional_base_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return validate_safe_provider_url(v)


class ProviderStatusItem(BaseModel):
    provider: str
    display_name: str
    adapter_type: str
    base_url: str
    capabilities: list[str]
    requires_api_key: bool
    is_enabled: bool
    configured: bool
    source: str  # dynamic | environment | keyless | none
    env_var: str
    docs_url: str
    placeholder: str


class ModelConfigCreateRequest(BaseModel):
    provider: str = Field(min_length=2, max_length=48)
    model_id: str = Field(min_length=2, max_length=160)
    capability: str = Field(min_length=2, max_length=48)
    tier: Literal["free", "paid"] = "free"
    priority: int = Field(default=10, ge=1, le=100)
    daily_limit: int = Field(default=100, ge=1, le=100000)
    timeout_seconds: float = Field(default=45.0, ge=5.0, le=180.0)
    is_enabled: bool = True


class ModelConfigUpdateRequest(BaseModel):
    priority: Optional[int] = Field(default=None, ge=1, le=100)
    daily_limit: Optional[int] = Field(default=None, ge=1, le=100000)
    timeout_seconds: Optional[float] = Field(default=None, ge=5.0, le=180.0)
    tier: Optional[Literal["free", "paid"]] = None
    is_enabled: Optional[bool] = None


class ModelConfigResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    provider: str
    model_id: str
    capability: str
    tier: str
    priority: int
    daily_limit: int
    timeout_seconds: float
    is_enabled: bool
    context_limit: Optional[int] = None
    used_tokens: Optional[int] = None
    remaining_tokens: Optional[int] = None
    usage_percent: Optional[float] = None
    usage_source: str = "empty"
    is_currently_using: bool = False
    availability_status: str = "unknown"  # using | ready | unavailable | unknown
    availability_reason: Optional[str] = None
    cooldown_remaining_seconds: Optional[int] = None


class ApiKeysOverviewResponse(BaseModel):
    keys: list[ApiKeyResponse]
    providers: list[ProviderStatusItem]
    models: list[ModelConfigResponse] = Field(default_factory=list)
    active_count: int
    conversation_id: Optional[str] = None
    active_model: Optional[dict[str, Any]] = None
