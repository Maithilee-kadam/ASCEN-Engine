import asyncio
import json
import time
import httpx
from app.core.config import get_settings
from app.core.exceptions import ProviderError
from app.security.api_keys import get_effective_api_key, get_provider_base_url
from typing import Any, AsyncIterator
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
    ToolCall,
    ToolDefinition,
)


class OpenRouterProvider(BaseAIProvider):
    """Hosted OpenRouter integration targeting open-weight free-tier models."""

    name = "openrouter"
    supports_tools = True
    supports_streaming = True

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
            raw_metadata={
                "finish_reason": finish_reason,
                "truncated": str(finish_reason or "").lower() in ("length", "max_tokens"),
            },
        )

    def _format_tool_messages(self, messages: list[ChatMessage]) -> list[dict]:
        """Converts normalized messages to OpenAI tool format.

        Intentionally strips provider-specific metadata (e.g. Gemini thought signatures).
        """
        formatted: list[dict] = []
        for msg in messages:
            if msg.role == "assistant" and msg.tool_calls:
                formatted.append(
                    {
                        "role": "assistant",
                        "content": msg.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments if isinstance(tc.arguments, dict) else {}),
                                },
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )
            elif msg.role == "tool" or msg.tool_results:
                for tr in msg.tool_results:
                    payload = tr.content if isinstance(tr.content, str) else json.dumps(tr.content)
                    formatted.append(
                        {
                            "role": "tool",
                            "tool_call_id": tr.call_id,
                            "name": tr.name,
                            "content": payload,
                        }
                    )
            elif msg.image_base64 and msg.image_mime:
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

    async def generate_with_tools(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.2,
        max_tokens: int = 2048,
    ) -> ProviderChatResponse:
        self._require_configured()
        settings = get_settings()
        base = get_provider_base_url(self.name) or settings.OPENROUTER_BASE_URL
        url = f"{base.rstrip('/')}/chat/completions"
        payload: dict = {
            "model": model_id,
            "messages": self._format_tool_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
            payload["tool_choice"] = "auto"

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
        except httpx.HTTPStatusError as exc:
            body_low = (exc.response.text or "").lower()
            if exc.response.status_code in (400, 404, 422) and (
                "tool" in body_low and ("not support" in body_low or "no endpoints" in body_low or "unsupported" in body_low)
            ):
                raise ProviderError(
                    message="This model does not support structured tool calling.",
                    status_code=501,
                    error_code="tools_not_supported",
                    internal_detail=f"openrouter/{model_id} lacks tool support: {self._safe_error_text(body_low)}",
                    retryable=False,
                )
            raise self._map_http_error(exc, model_id)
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
        msg_obj = choice0.get("message") or {}
        raw_content = msg_obj.get("content")
        if isinstance(raw_content, list):
            content = "".join(
                item.get("text", "") if isinstance(item, dict) else (item if isinstance(item, str) else "")
                for item in raw_content
            ).strip()
        elif isinstance(raw_content, str):
            content = raw_content.strip()
        else:
            content = ""

        parsed_calls: list[ToolCall] = []
        for idx, tc in enumerate(msg_obj.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            raw_args = fn.get("arguments")
            if isinstance(raw_args, dict):
                args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    decoded = json.loads(raw_args)
                    args = decoded if isinstance(decoded, dict) else {}
                except Exception:
                    raise ProviderError(
                        error_code="malformed_tool_call",
                        internal_detail=f"OpenRouter/{model_id} returned invalid JSON arguments for tool '{name}'.",
                        retryable=False,
                    )
            else:
                args = {}
            parsed_calls.append(
                ToolCall(
                    id=str(tc.get("id") or f"or_call_{idx}"),
                    name=name,
                    arguments=args,
                    thought_signature=None,
                    raw_provider=self.name,
                    raw_model_id=model_id,
                )
            )

        if not content and not parsed_calls:
            raise ProviderError(
                error_code="empty_content",
                internal_detail=f"OpenRouter returned empty text and no tool calls for {model_id}.",
                retryable=False,
            )

        usage = data.get("usage") or {}
        comp_details = usage.get("completion_tokens_details") or {}
        prompt_details = usage.get("prompt_tokens_details") or {}
        prompt_tok = usage.get("prompt_tokens")
        comp_tok = usage.get("completion_tokens")
        tot_tok = usage.get("total_tokens")
        raw_think = comp_details.get("reasoning_tokens")
        raw_cached = prompt_details.get("cached_tokens")
        return ProviderChatResponse(
            content=content,
            provider=self.name,
            model_id=model_id,
            tokens_in=int(prompt_tok) if isinstance(prompt_tok, (int, float)) and not isinstance(prompt_tok, bool) else None,
            tokens_out=int(comp_tok) if isinstance(comp_tok, (int, float)) and not isinstance(comp_tok, bool) else None,
            tokens_thinking=int(raw_think) if isinstance(raw_think, (int, float)) and not isinstance(raw_think, bool) else None,
            tokens_cached=int(raw_cached) if isinstance(raw_cached, (int, float)) and not isinstance(raw_cached, bool) else None,
            total_tokens=int(tot_tok) if isinstance(tot_tok, (int, float)) and not isinstance(tot_tok, bool) else None,
            latency_ms=latency_ms,
            tool_calls=parsed_calls,
            provider_metadata={
                "provider": self.name,
                "model_id": model_id,
                "finish_reason": choice0.get("finish_reason"),
            },
        )

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams OpenRouter OpenAI-compatible SSE text deltas with optional usage."""
        self._require_configured()
        settings = get_settings()
        base = get_provider_base_url(self.name) or settings.OPENROUTER_BASE_URL
        url = f"{base.rstrip('/')}/chat/completions"
        payload = {
            "model": model_id,
            "messages": self._format_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        start = time.perf_counter()
        chunks: list[str] = []
        usage: dict = {}
        finish_reason = None
        http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)

        try:
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                async with client.stream("POST", url, headers=self._headers(), json=payload) as resp:
                    if resp.status_code >= 400:
                        await resp.aread()
                        resp.raise_for_status()
                    async for raw_line in resp.aiter_lines():
                        line = (raw_line or "").strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            break
                        try:
                            event = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event.get("usage"), dict):
                            usage = event["usage"]
                        choices = event.get("choices") or []
                        if not choices:
                            continue
                        choice0 = choices[0] if isinstance(choices[0], dict) else {}
                        if choice0.get("finish_reason"):
                            finish_reason = choice0.get("finish_reason")
                        delta = (choice0.get("delta") or {}).get("content")
                        if isinstance(delta, str) and delta:
                            chunks.append(delta)
                            yield {"type": "chunk", "text": delta}
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = httpx.ReadTimeout(f"Hard timeout after {timeout_seconds}s")
            raise self._map_http_error(exc, model_id)

        full_text = "".join(chunks).strip()
        if not full_text:
            raise ProviderError(
                error_code="empty_content",
                internal_detail=f"OpenRouter stream returned empty content for {model_id}.",
                retryable=False,
            )

        latency_ms = int((time.perf_counter() - start) * 1000)
        comp_details = usage.get("completion_tokens_details") or {}
        prompt_details = usage.get("prompt_tokens_details") or {}
        prompt_tok = usage.get("prompt_tokens")
        comp_tok = usage.get("completion_tokens")
        tot_tok = usage.get("total_tokens")
        raw_think = comp_details.get("reasoning_tokens")
        raw_cached = prompt_details.get("cached_tokens")
        yield {
            "type": "done",
            "response": ProviderChatResponse(
                content=full_text,
                provider=self.name,
                model_id=model_id,
                tokens_in=int(prompt_tok) if isinstance(prompt_tok, (int, float)) and not isinstance(prompt_tok, bool) else None,
                tokens_out=int(comp_tok) if isinstance(comp_tok, (int, float)) and not isinstance(comp_tok, bool) else None,
                tokens_thinking=int(raw_think) if isinstance(raw_think, (int, float)) and not isinstance(raw_think, bool) else None,
                tokens_cached=int(raw_cached) if isinstance(raw_cached, (int, float)) and not isinstance(raw_cached, bool) else None,
                total_tokens=int(tot_tok) if isinstance(tot_tok, (int, float)) and not isinstance(tot_tok, bool) else None,
                latency_ms=latency_ms,
                raw_metadata={
                    "finish_reason": finish_reason,
                    "truncated": str(finish_reason or "").lower() == "length",
                    "streamed": True,
                },
            ),
        }
