from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Optional
import httpx
from app.core.exceptions import (
    ConfigurationError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)


@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    thought_signature: Optional[str] = None
    raw_provider: Optional[str] = None
    raw_model_id: Optional[str] = None


@dataclass
class ToolResult:
    call_id: str
    name: str
    content: Any
    is_error: bool = False


@dataclass
class ChatMessage:
    role: str  # system | user | assistant | tool
    content: str
    image_base64: Optional[str] = None
    image_mime: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)
    provider_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderChatResponse:
    content: str
    provider: str
    model_id: str
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    tokens_thinking: Optional[int] = None
    tokens_cached: Optional[int] = None
    total_tokens: Optional[int] = None
    latency_ms: int = 0
    tool_calls: list[ToolCall] = field(default_factory=list)
    provider_metadata: dict[str, Any] = field(default_factory=dict)
    raw_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderImageResponse:
    image_bytes: bytes
    mime_type: str
    provider: str
    model_id: str
    latency_ms: int = 0


@dataclass
class ProviderEmbeddingResponse:
    embeddings: list[list[float]]
    provider: str
    model_id: str
    latency_ms: int = 0


@dataclass
class ProviderRerankResult:
    index: int
    relevance_score: float
    document: str


@dataclass
class ProviderRerankResponse:
    results: list[ProviderRerankResult]
    provider: str
    model_id: str
    latency_ms: int = 0


class BaseAIProvider(ABC):
    """Abstract base class for all hosted online AI API providers."""

    name: str = "base"
    supports_tools: bool = False
    supports_streaming: bool = False
    supports_image_edit: bool = False
    requires_community_consent: bool = False

    @abstractmethod
    def is_configured(self) -> bool:
        """Returns True if required API credentials are configured in environment."""

    def _require_configured(self) -> None:
        if not self.is_configured():
            raise ConfigurationError(
                internal_detail=f"Provider '{self.name}' API key is not configured."
            )

    def _safe_error_text(self, value: object) -> str:
        import re

        text = str(value or "")
        text = re.sub(r"([?&](?:key|api_key|token)=)[^&\s\"']+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
        text = re.sub(r"(sk-[A-Za-z0-9\-_]{10,}|hf_[A-Za-z0-9]{10,}|AIza[A-Za-z0-9\-_]{15,}|AQ\.[A-Za-z0-9\-_]{10,})", "[REDACTED_KEY]", text)
        return text[:300]

    def _map_http_error(self, exc: Exception, model_id: str) -> ProviderError:
        if isinstance(exc, httpx.TimeoutException):
            return ProviderTimeoutError(
                internal_detail=f"{self.name}/{model_id} timed out: {self._safe_error_text(exc)}"
            )
        if isinstance(exc, httpx.HTTPStatusError):
            code = exc.response.status_code
            body_preview = self._safe_error_text(exc.response.text[:300])
            if code == 429:
                return self._parse_rate_limit_error(exc.response, model_id)
            if code == 402:
                return ProviderError(
                    message="This AI service requires account billing or credit activation.",
                    status_code=503,
                    error_code="provider_billing_required",
                    internal_detail=f"{self.name}/{model_id} billing required (402): {body_preview}",
                    retryable=False,
                )
            if code in (401, 403):
                return ProviderError(
                    message="The AI service could not verify access credentials.",
                    status_code=503,
                    error_code="provider_auth_error",
                    internal_detail=f"{self.name}/{model_id} auth error ({code}): {body_preview}",
                    retryable=False,
                )
            if code in (404, 410) or (code == 400 and "model_not_supported" in body_preview.lower()):
                return ProviderError(
                    message="The selected AI model is currently unavailable.",
                    status_code=503,
                    error_code="unsupported_model",
                    internal_detail=f"{self.name}/{model_id} unsupported/deprecated ({code}): {body_preview}",
                    retryable=False,
                )
            return ProviderError(
                internal_detail=f"{self.name}/{model_id} HTTP {code}: {body_preview}",
                retryable=code >= 500,
            )
        return ProviderError(
            internal_detail=f"{self.name}/{model_id} request error: {self._safe_error_text(exc)}",
            retryable=True,
        )

    def _parse_rate_limit_error(
        self, response: httpx.Response, model_id: str
    ) -> ProviderRateLimitError:
        """Parses HTTP 429 headers and JSON error body to distinguish daily quota
        exhaustion (e.g., OpenRouter free-models-per-day) from temporary rate limits.
        """
        now_ts = datetime.now(timezone.utc).timestamp()
        headers = {k.lower(): v for k, v in (response.headers or {}).items()}
        body_text = response.text or ""
        body_low = body_text.lower()

        # Also inspect nested metadata headers if returned inside JSON (OpenRouter format)
        err_meta_headers: dict[str, str] = {}
        try:
            payload = response.json()
            if isinstance(payload, dict):
                err_obj = payload.get("error") or {}
                if isinstance(err_obj, dict):
                    meta = err_obj.get("metadata") or {}
                    if isinstance(meta, dict) and isinstance(meta.get("headers"), dict):
                        err_meta_headers = {
                            str(k).lower(): str(v) for k, v in meta["headers"].items()
                        }
        except Exception:
            pass

        def _hdr(name: str) -> Optional[str]:
            return headers.get(name) or err_meta_headers.get(name)

        limit_val: Optional[int] = None
        remaining_val: Optional[int] = None
        try:
            raw_lim = _hdr("x-ratelimit-limit")
            if raw_lim is not None:
                limit_val = int(float(raw_lim))
        except ValueError:
            pass
        try:
            raw_rem = _hdr("x-ratelimit-remaining")
            if raw_rem is not None:
                remaining_val = int(float(raw_rem))
        except ValueError:
            pass

        # Parse reset duration from Retry-After, X-RateLimit-Reset, JSON retryDelay,
        # or Gemini's inline "Please retry in 20h56m17.6s." text.
        reset_after: Optional[float] = None
        retry_after_raw = _hdr("retry-after")
        reset_raw = _hdr("x-ratelimit-reset")
        if retry_after_raw:
            try:
                reset_after = float(retry_after_raw)
            except ValueError:
                pass
        if reset_after is None and reset_raw:
            try:
                rv = float(reset_raw)
                # Epoch milliseconds (e.g., OpenRouter) vs epoch seconds vs relative seconds
                if rv > 1_000_000_000_000:
                    reset_after = max(rv / 1000.0 - now_ts, 1.0)
                elif rv > 1_000_000_000:
                    reset_after = max(rv - now_ts, 1.0)
                else:
                    reset_after = max(rv, 1.0)
            except ValueError:
                pass
        if reset_after is None:
            import re

            # Gemini RetryInfo detail: {"retryDelay": "3600s"}
            try:
                err_details = (response.json().get("error") or {}).get("details") or []
                for det in err_details:
                    delay_str = det.get("retryDelay") if isinstance(det, dict) else None
                    if isinstance(delay_str, str):
                        m_delay = re.match(r"^\s*(\d+(?:\.\d+)?)s\s*$", delay_str)
                        if m_delay:
                            reset_after = max(float(m_delay.group(1)), 1.0)
                            break
            except Exception:
                pass
        if reset_after is None:
            import re

            m_retry = re.search(
                r"retry in\s+(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s",
                body_low,
            )
            if m_retry:
                hrs = float(m_retry.group(1) or 0)
                mins = float(m_retry.group(2) or 0)
                secs = float(m_retry.group(3) or 0)
                total_s = hrs * 3600.0 + mins * 60.0 + secs
                if total_s > 0:
                    reset_after = total_s

        # Detect daily quota exhaustion separately from short-lived RPM throttling
        daily_markers = (
            "free-models-per-day",
            "per-day",
            "per day",
            "daily quota",
            "daily limit",
            "daily free allocation",
            "10,000 neurons",
            "generate_content_free_tier_requests",
            "free_tier_requests",
        )
        is_daily = any(marker in body_low for marker in daily_markers) or (
            remaining_val == 0 and reset_after is not None and reset_after >= 300.0
        )

        # OpenRouter's free-models-per-day applies to the entire free pool for that provider
        scope_provider = "free-models-per-day" in body_low

        if reset_after is None:
            if is_daily:
                now_dt = datetime.now(timezone.utc)
                next_midnight = (now_dt + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                reset_after = max((next_midnight - now_dt).total_seconds(), 60.0)
            else:
                reset_after = 60.0

        # Bound cooldown safely between 15s and 24h
        reset_after = min(max(reset_after, 15.0), 86400.0)

        kind = "daily quota exhausted" if is_daily else "rate limited"
        safe_detail = (
            f"{self.name}/{model_id} {kind} (429, "
            f"limit={limit_val}, remaining={remaining_val}, "
            f"cooldown={int(reset_after)}s, scope={'provider' if scope_provider else 'model'}): "
            f"{body_text[:260]}"
        )
        return ProviderRateLimitError(
            internal_detail=safe_detail,
            is_daily_quota=is_daily,
            reset_after_seconds=reset_after,
            scope_provider=scope_provider,
            limit=limit_val,
            remaining=remaining_val,
        )

    async def generate_chat(
        self,
        messages: list[ChatMessage],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> ProviderChatResponse:
        raise NotImplementedError(f"{self.name} does not support chat.")

    async def generate_with_tools(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.2,
        max_tokens: int = 2048,
    ) -> ProviderChatResponse:
        raise ProviderError(
            message="This AI service does not support structured tool calling.",
            status_code=501,
            error_code="tools_not_supported",
            internal_detail=f"{self.name}/{model_id} does not implement generate_with_tools.",
            retryable=False,
        )

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> AsyncIterator[dict[str, Any]]:
        """Optional progressive streaming interface.

        Default implementation wraps `generate_chat()` so providers without native
        streaming fall back seamlessly without duplicating router logic.
        Yields:
          - `{"type": "chunk", "text": "<delta>"}`
          - `{"type": "done", "response": ProviderChatResponse}`
        """
        response = await self.generate_chat(
            messages=messages,
            model_id=model_id,
            timeout_seconds=timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if response.content:
            yield {"type": "chunk", "text": response.content}
        yield {"type": "done", "response": response}

    async def generate_image(
        self,
        prompt: str,
        model_id: str,
        width: int = 768,
        height: int = 768,
        timeout_seconds: float = 60.0,
    ) -> ProviderImageResponse:
        raise NotImplementedError(f"{self.name} does not support image generation.")

    async def edit_image(
        self,
        prompt: str,
        reference_image_bytes: bytes,
        reference_mime_type: str,
        model_id: str,
        width: int = 768,
        height: int = 768,
        strength: float = 0.55,
        timeout_seconds: float = 90.0,
    ) -> ProviderImageResponse:
        raise NotImplementedError(f"{self.name} does not support reference-image transformation.")

    async def transcribe_audio(
        self,
        audio_bytes: bytes,
        mime_type: str,
        model_id: str,
        timeout_seconds: float = 60.0,
        language: Optional[str] = None,
    ) -> ProviderChatResponse:
        raise NotImplementedError(f"{self.name} does not support speech-to-text.")

    async def synthesize_speech(
        self,
        text: str,
        model_id: str,
        timeout_seconds: float = 60.0,
        voice_name: Optional[str] = None,
        language: Optional[str] = None,
    ) -> tuple[bytes, str]:
        raise NotImplementedError(f"{self.name} does not support text-to-speech.")

    async def create_embeddings(
        self,
        texts: list[str],
        model_id: str,
        timeout_seconds: float = 30.0,
    ) -> ProviderEmbeddingResponse:
        raise NotImplementedError(f"{self.name} does not support embeddings.")

    async def rerank(
        self,
        query: str,
        documents: list[str],
        model_id: str,
        top_n: int = 5,
        timeout_seconds: float = 30.0,
    ) -> ProviderRerankResponse:
        raise NotImplementedError(f"{self.name} does not support reranking.")
