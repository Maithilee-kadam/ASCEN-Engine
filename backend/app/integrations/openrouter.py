import asyncio
import time
import httpx
from app.core.config import get_settings
from app.core.exceptions import ProviderError
from app.security.api_keys import get_effective_api_key, get_provider_base_url
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
)


class OpenRouterProvider(BaseAIProvider):
    """Hosted OpenRouter integration targeting open-weight free-tier models."""

    name = "openrouter"

    def is_configured(self) -> bool:
        return bool(get_effective_api_key(self.name))

    def _headers(self) -> dict[str, str]:
        settings = get_settings()
        return {
            "Authorization": f"Bearer {get_effective_api_key(self.name)}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://ascen-engine.local",
            "X-Title": settings.APP_NAME,
        }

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
        settings = get_settings()
        base = get_provider_base_url(self.name) or settings.OPENROUTER_BASE_URL
        url = f"{base.rstrip('/')}/chat/completions"
        payload = {
            "model": model_id,
            "messages": self._format_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        start = time.perf_counter()
        try:
            http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)
            async with httpx.AsyncClient(timeout=http_timeout) as client:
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
                internal_detail=f"OpenRouter returned empty choices for {model_id}.",
                retryable=False,
            )

        choice0 = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = choice0.get("finish_reason")
        msg_obj = choice0.get("message") or {}
        usage = data.get("usage") or {}
        comp_details = usage.get("completion_tokens_details") or {}
        reasoning_tokens = int(comp_details.get("reasoning_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)

        raw_content = msg_obj.get("content")
        if isinstance(raw_content, list):
            parts = []
            for item in raw_content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item, str):
                    parts.append(item)
            content = "".join(parts)
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            content = ""

        if not content.strip():
            # Never convert None into "None". Log only non-sensitive metadata and
            # mark non-retryable so OmniRouter immediately fails over to a backup model.
            raise ProviderError(
                error_code="empty_content",
                internal_detail=(
                    f"OpenRouter returned empty content for {model_id} "
                    f"(finish_reason={finish_reason}, completion_tokens={completion_tokens}, "
                    f"reasoning_tokens={reasoning_tokens}, "
                    f"has_reasoning={bool(msg_obj.get('reasoning'))}, "
                    f"has_tool_calls={bool(msg_obj.get('tool_calls'))})."
                ),
                retryable=False,
            )

        prompt_tok = usage.get("prompt_tokens")
        comp_tok = usage.get("completion_tokens")
        tot_tok = usage.get("total_tokens")
        prompt_details = usage.get("prompt_tokens_details") or {}
        raw_think = comp_details.get("reasoning_tokens")
        raw_cached = prompt_details.get("cached_tokens")
        return ProviderChatResponse(
            content=content.strip(),
            provider=self.name,
            model_id=model_id,
            tokens_in=int(prompt_tok) if isinstance(prompt_tok, (int, float)) and not isinstance(prompt_tok, bool) else None,
            tokens_out=int(comp_tok) if isinstance(comp_tok, (int, float)) and not isinstance(comp_tok, bool) else None,
            tokens_thinking=int(raw_think) if isinstance(raw_think, (int, float)) and not isinstance(raw_think, bool) else None,
            tokens_cached=int(raw_cached) if isinstance(raw_cached, (int, float)) and not isinstance(raw_cached, bool) else None,
            total_tokens=int(tot_tok) if isinstance(tot_tok, (int, float)) and not isinstance(tot_tok, bool) else None,
            latency_ms=latency_ms,
        )
