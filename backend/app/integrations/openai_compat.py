import asyncio
import time
from typing import Optional
import httpx
from app.core.exceptions import ProviderError
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
    ProviderEmbeddingResponse,
)
from app.schemas.api_key import validate_safe_provider_url
from app.security.api_keys import get_effective_api_key, get_provider_base_url


class OpenAICompatibleProvider(BaseAIProvider):
    """Generic reusable adapter for any OpenAI-compatible hosted API provider.

    Enables adding new providers (e.g., Groq, Mistral, Together, Fireworks,
    DeepInfra, or self-hosted gateways) dynamically via the database with zero
    code changes to Omni Router.
    """

    def __init__(self, slug: str, default_base_url: str = "", requires_key: bool = True) -> None:
        self.name = slug
        self._default_base_url = default_base_url
        self._requires_key = requires_key

    def _base_url(self) -> str:
        raw = (get_provider_base_url(self.name) or self._default_base_url).rstrip("/")
        if not raw:
            return ""
        try:
            return validate_safe_provider_url(raw).rstrip("/")
        except ValueError:
            return ""

    def is_configured(self) -> bool:
        if not self._base_url():
            return False
        if not self._requires_key:
            return True
        return bool(get_effective_api_key(self.name))

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = get_effective_api_key(self.name)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _format_messages(self, messages: list[ChatMessage]) -> list[dict]:
        formatted: list[dict] = []
        for msg in messages:
            if msg.image_base64 and msg.image_mime:
                formatted.append(
                    {
                        "role": msg.role,
                        "content": [
                            {"type": "text", "text": msg.content},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{msg.image_mime};base64,{msg.image_base64}"
                                },
                            },
                        ],
                    }
                )
            else:
                formatted.append({"role": msg.role, "content": msg.content})
        return formatted

    async def generate_chat(
        self,
        messages: list[ChatMessage],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> ProviderChatResponse:
        self._require_configured()
        url = f"{self._base_url()}/chat/completions"
        payload = {
            "model": model_id,
            "messages": self._format_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        start = time.perf_counter()
        try:
            http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)
            async with httpx.AsyncClient(timeout=http_timeout, follow_redirects=False) as client:
                resp = await asyncio.wait_for(
                    client.post(url, headers=self._headers(), json=payload),
                    timeout=timeout_seconds + 2.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = httpx.ReadTimeout(f"Hard timeout after {timeout_seconds}s")
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(
                error_code="empty_content",
                internal_detail=f"{self.name} returned empty choices for {model_id}.",
                retryable=False,
            )
        choice0 = choices[0] if isinstance(choices[0], dict) else {}
        msg_obj = choice0.get("message") or {}
        raw_content = msg_obj.get("content")
        if isinstance(raw_content, list):
            content = "".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in raw_content
            )
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            content = ""

        if not content.strip():
            raise ProviderError(
                error_code="empty_content",
                internal_detail=(
                    f"{self.name} returned empty content for {model_id} "
                    f"(finish_reason={choice0.get('finish_reason')})."
                ),
                retryable=False,
            )

        finish_reason = choice0.get("finish_reason")
        usage = data.get("usage") or {}
        return ProviderChatResponse(
            content=content.strip(),
            provider=self.name,
            model_id=model_id,
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
            latency_ms=latency_ms,
            raw_metadata={
                "finish_reason": finish_reason,
                "truncated": str(finish_reason or "").lower() in ("length", "max_tokens"),
            },
        )

    async def create_embeddings(
        self,
        texts: list[str],
        model_id: str,
        timeout_seconds: float = 30.0,
    ) -> ProviderEmbeddingResponse:
        self._require_configured()
        url = f"{self._base_url()}/embeddings"
        payload = {"model": model_id, "input": texts}
        start = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=False) as client:
                resp = await client.post(url, headers=self._headers(), json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        items = data.get("data") or []
        vectors = [item.get("embedding", []) for item in items]
        return ProviderEmbeddingResponse(
            embeddings=vectors,
            provider=self.name,
            model_id=model_id,
            latency_ms=latency_ms,
        )
