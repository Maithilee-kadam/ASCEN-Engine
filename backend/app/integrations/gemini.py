import asyncio
import base64
import copy
import io
import json
import time
import wave
import httpx
from app.core.config import get_settings
from app.core.exceptions import ProviderError
from app.security.api_keys import get_effective_api_key, get_provider_base_url
from typing import Any, AsyncIterator
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
    ProviderEmbeddingResponse,
    ToolCall,
    ToolDefinition,
)


def _parse_int_field(usage: dict, key: str) -> int | None:
    val = usage.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    ival = int(val)
    return ival if ival >= 0 else None


def _parse_gemini_usage(usage: dict | None) -> tuple[int | None, int | None, int | None, int | None, int | None]:
    """Parses Gemini usageMetadata honestly without inventing missing counts.

    Returns (prompt_tokens, candidate_tokens, thinking_tokens, cached_tokens, total_tokens).
    Note: cachedContentTokenCount is a subset of promptTokenCount in Gemini API responses.
    """
    if not isinstance(usage, dict) or not usage:
        return None, None, None, None, None
    return (
        _parse_int_field(usage, "promptTokenCount"),
        _parse_int_field(usage, "candidatesTokenCount"),
        _parse_int_field(usage, "thoughtsTokenCount"),
        _parse_int_field(usage, "cachedContentTokenCount"),
        _parse_int_field(usage, "totalTokenCount"),
    )


class GeminiProvider(BaseAIProvider):
    """Hosted Google Gemini API integration (free-tier capable via AI Studio)."""

    name = "gemini"
    supports_tools = True
    supports_streaming = True

    def is_configured(self) -> bool:
        return bool(get_effective_api_key(self.name))

    def _build_payload(
        self,
        messages: list[ChatMessage],
        temperature: float,
        max_tokens: int,
    ) -> dict:
        system_texts: list[str] = []
        contents: list[dict] = []

        for msg in messages:
            if msg.role == "system":
                system_texts.append(msg.content)
                continue
            role = "model" if msg.role == "assistant" else "user"
            parts: list[dict] = [{"text": msg.content}]
            if msg.image_base64 and msg.image_mime:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": msg.image_mime,
                            "data": msg.image_base64,
                        }
                    }
                )
            contents.append({"role": role, "parts": parts})

        if not contents:
            contents = [{"role": "user", "parts": [{"text": "Hello"}]}]

        payload: dict = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            },
        }
        if system_texts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_texts)}]
            }
        return payload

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
        base = (get_provider_base_url(self.name) or settings.GEMINI_BASE_URL).rstrip("/")
        url = f"{base}/models/{model_id}:generateContent"
        params = {"key": get_effective_api_key(self.name)}
        payload = self._build_payload(messages, temperature, max_tokens)

        start = time.perf_counter()
        try:
            http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                resp = await asyncio.wait_for(
                    client.post(url, params=params, json=payload),
                    timeout=timeout_seconds + 2.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = httpx.ReadTimeout(f"Hard timeout after {timeout_seconds}s")
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError(
                internal_detail=f"Gemini returned no candidates for {model_id}."
            )
        cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
        finish_reason = cand0.get("finishReason")
        parts = cand0.get("content", {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise ProviderError(
                error_code="empty_content",
                internal_detail=(
                    f"Gemini returned empty text for {model_id} "
                    f"(finishReason={finish_reason})."
                ),
                retryable=False,
            )
        usage = data.get("usageMetadata") or {}
        prompt_tok, cand_tok, think_tok, cached_tok, total_tok = _parse_gemini_usage(usage)
        return ProviderChatResponse(
            content=text,
            provider=self.name,
            model_id=model_id,
            tokens_in=prompt_tok,
            tokens_out=cand_tok,
            tokens_thinking=think_tok,
            tokens_cached=cached_tok,
            total_tokens=total_tok,
            latency_ms=latency_ms,
            raw_metadata={
                "finish_reason": finish_reason,
                "truncated": str(finish_reason or "").upper() == "MAX_TOKENS",
            },
        )

    def _append_text_turn(self, contents: list[dict], role: str, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        if contents and contents[-1].get("role") == role:
            prev_parts = contents[-1].get("parts") or []
            if prev_parts and all("text" in p and len(p) == 1 for p in prev_parts if isinstance(p, dict)):
                prev_parts.append({"text": clean})
                return
        contents.append({"role": role, "parts": [{"text": clean}]})

    def _build_tool_contents(
        self,
        messages: list[ChatMessage],
        model_id: str,
    ) -> tuple[list[str], list[dict]]:
        system_texts: list[str] = []
        contents: list[dict] = []
        converted_foreign_tool_turn = False

        for msg in messages:
            if msg.role == "system":
                system_texts.append(msg.content)
                continue

            if msg.role == "assistant":
                converted_foreign_tool_turn = False
                meta = msg.provider_metadata or {}
                same_gemini_model = (
                    meta.get("provider") == self.name
                    and meta.get("model_id") == model_id
                )
                # Preserve exact Gemini parts (including thought parts & thoughtSignature)
                # ONLY when continuing on the exact same Gemini model.
                raw_parts = meta.get("raw_parts")
                if same_gemini_model and isinstance(raw_parts, list) and raw_parts:
                    contents.append({"role": "model", "parts": copy.deepcopy(raw_parts)})
                    continue

                if msg.tool_calls:
                    all_signed_for_model = all(
                        tc.thought_signature
                        and tc.raw_provider == self.name
                        and tc.raw_model_id == model_id
                        for tc in msg.tool_calls
                    )
                    if not all_signed_for_model:
                        # Cross-provider/cross-model tool calls lack a valid thoughtSignature
                        # for this Gemini model; convert to plain text context to prevent HTTP 400.
                        lines: list[str] = []
                        if msg.content:
                            lines.append(msg.content)
                        for tc in msg.tool_calls:
                            args_json = json.dumps(tc.arguments if isinstance(tc.arguments, dict) else {}, default=str)
                            lines.append(f"[Prior tool call: {tc.name}({args_json[:600]})]")
                        self._append_text_turn(contents, "model", "\n".join(lines))
                        converted_foreign_tool_turn = True
                        continue

                parts: list[dict] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    part: dict = {
                        "functionCall": {
                            "name": tc.name,
                            "args": tc.arguments if isinstance(tc.arguments, dict) else {},
                        }
                    }
                    # Never forward incompatible thought signatures across providers/models
                    if (
                        tc.thought_signature
                        and tc.raw_provider == self.name
                        and tc.raw_model_id == model_id
                    ):
                        part["thoughtSignature"] = tc.thought_signature
                    parts.append(part)
                if parts:
                    contents.append({"role": "model", "parts": parts})
                continue

            if msg.role == "tool" or msg.tool_results:
                if converted_foreign_tool_turn:
                    result_lines: list[str] = []
                    for tr in msg.tool_results:
                        raw_res = json.dumps(tr.content, default=str) if not isinstance(tr.content, str) else tr.content
                        status_tag = "ERROR" if tr.is_error else "OK"
                        result_lines.append(f"[Prior tool result {tr.name} ({status_tag}): {raw_res[:4000]}]")
                    self._append_text_turn(contents, "user", "\n".join(result_lines))
                    converted_foreign_tool_turn = False
                    continue

                parts = []
                for tr in msg.tool_results:
                    resp_obj = tr.content if isinstance(tr.content, dict) else {"result": tr.content}
                    if tr.is_error and "error" not in resp_obj:
                        resp_obj = {"error": str(tr.content), **resp_obj} if isinstance(tr.content, dict) else {"error": str(tr.content)}
                    parts.append(
                        {
                            "functionResponse": {
                                "name": tr.name,
                                "response": resp_obj,
                            }
                        }
                    )
                if parts:
                    contents.append({"role": "user", "parts": parts})
                continue

            converted_foreign_tool_turn = False
            if msg.image_base64 and msg.image_mime:
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {"text": msg.content},
                            {"inlineData": {"mimeType": msg.image_mime, "data": msg.image_base64}},
                        ],
                    }
                )
            else:
                self._append_text_turn(contents, "user", msg.content)

        if not contents:
            contents = [{"role": "user", "parts": [{"text": "Hello"}]}]
        return system_texts, contents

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
        base = (get_provider_base_url(self.name) or settings.GEMINI_BASE_URL).rstrip("/")
        url = f"{base}/models/{model_id}:generateContent"
        params = {"key": get_effective_api_key(self.name)}

        system_texts, contents = self._build_tool_contents(messages, model_id=model_id)
        payload: dict = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            },
        }
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters,
                        }
                        for t in tools
                    ]
                }
            ]
        if system_texts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_texts)}]
            }

        start = time.perf_counter()
        try:
            http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                resp = await asyncio.wait_for(
                    client.post(url, params=params, json=payload),
                    timeout=timeout_seconds + 2.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = httpx.ReadTimeout(f"Hard timeout after {timeout_seconds}s")
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError(
                error_code="empty_content",
                internal_detail=f"Gemini returned no candidates for {model_id}.",
                retryable=False,
            )

        cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
        parts = cand0.get("content", {}).get("parts") or []
        text_chunks: list[str] = []
        tool_calls: list[ToolCall] = []
        thought_sigs: list[str] = []

        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            sig = part.get("thoughtSignature") or part.get("thought_signature")
            if isinstance(sig, str) and sig:
                thought_sigs.append(sig)
            if "functionCall" in part and isinstance(part["functionCall"], dict):
                fc = part["functionCall"]
                fc_name = str(fc.get("name") or "").strip()
                if not fc_name:
                    continue
                fc_args = fc.get("args")
                if isinstance(fc_args, str):
                    try:
                        fc_args = json.loads(fc_args)
                    except Exception:
                        fc_args = {}
                tool_calls.append(
                    ToolCall(
                        id=str(fc.get("id") or f"gemini_call_{idx}"),
                        name=fc_name,
                        arguments=fc_args if isinstance(fc_args, dict) else {},
                        thought_signature=sig if isinstance(sig, str) else None,
                        raw_provider=self.name,
                        raw_model_id=model_id,
                    )
                )
            elif not part.get("thought") and isinstance(part.get("text"), str):
                text_chunks.append(part["text"])

        usage = data.get("usageMetadata") or {}
        prompt_tok, cand_tok, think_tok, cached_tok, total_tok = _parse_gemini_usage(usage)
        content_text = "".join(text_chunks).strip()
        if not content_text and not tool_calls:
            raise ProviderError(
                error_code="empty_content",
                internal_detail=f"Gemini returned empty text and no tool calls for {model_id}.",
                retryable=False,
            )

        return ProviderChatResponse(
            content=content_text,
            provider=self.name,
            model_id=model_id,
            tokens_in=prompt_tok,
            tokens_out=cand_tok,
            tokens_thinking=think_tok,
            tokens_cached=cached_tok,
            total_tokens=total_tok,
            latency_ms=latency_ms,
            tool_calls=tool_calls,
            provider_metadata={
                "provider": self.name,
                "model_id": model_id,
                "raw_parts": copy.deepcopy(parts),
                "thought_signatures": thought_sigs,
                "finish_reason": cand0.get("finishReason"),
            },
        )

    async def create_embeddings(
        self,
        texts: list[str],
        model_id: str,
        timeout_seconds: float = 30.0,
    ) -> ProviderEmbeddingResponse:
        self._require_configured()
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.GEMINI_BASE_URL).rstrip("/")
        url = f"{base}/models/{model_id}:batchEmbedContents"
        params = {"key": get_effective_api_key(self.name)}
        payload = {
            "requests": [
                {
                    "model": f"models/{model_id}",
                    "content": {"parts": [{"text": text[:8000]}]},
                }
                for text in texts
            ]
        }
        start = time.perf_counter()
        try:
            http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                resp = await asyncio.wait_for(
                    client.post(url, params=params, json=payload),
                    timeout=timeout_seconds + 2.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = httpx.ReadTimeout(f"Hard timeout after {timeout_seconds}s")
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        vectors = [item.get("values", []) for item in (data.get("embeddings") or [])]
        if len(vectors) != len(texts):
            raise ProviderError(
                internal_detail="Gemini embedding response count mismatch."
            )
        return ProviderEmbeddingResponse(
            embeddings=vectors,
            provider=self.name,
            model_id=model_id,
            latency_ms=latency_ms,
        )

    async def transcribe_audio(
        self,
        audio_bytes: bytes,
        mime_type: str,
        model_id: str,
        timeout_seconds: float = 60.0,
        language: str | None = None,
    ) -> ProviderChatResponse:
        self._require_configured()
        if not audio_bytes:
            raise ProviderError(
                message="The audio recording is empty.",
                status_code=400,
                error_code="empty_audio",
                internal_detail="Gemini STT received empty audio bytes.",
                retryable=False,
            )
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.GEMINI_BASE_URL).rstrip("/")
        url = f"{base}/models/{model_id}:generateContent"
        params = {"key": get_effective_api_key(self.name)}
        clean_mime = (mime_type or "audio/webm").split(";", 1)[0].strip().lower()
        if clean_mime == "video/webm":
            clean_mime = "audio/webm"
        encoded_audio = base64.b64encode(audio_bytes).decode("ascii")

        lang_map = {
            "en": "The spoken language is English.",
            "hi": "The spoken language is Hindi. Transcribe in Devanagari script.",
            "mr": "The spoken language is Marathi. Transcribe in Devanagari script.",
        }
        lang_hint = lang_map.get((language or "").strip().lower(), "")
        prompt_text = (
            "Transcribe the spoken words in this audio accurately in the exact language "
            "and script spoken (supporting English, Hindi in Devanagari, Marathi in Devanagari, "
            "and mixed speech). Do not translate. Output only the transcription text. "
            "If no clear speech is present, output an empty string."
        )
        if lang_hint:
            prompt_text = f"{prompt_text} {lang_hint}"

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt_text},
                        {
                            "inlineData": {
                                "mimeType": clean_mime,
                                "data": encoded_audio,
                            }
                        },
                    ]
                }
            ]
        }
        start = time.perf_counter()
        try:
            http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                resp = await asyncio.wait_for(
                    client.post(url, params=params, json=payload),
                    timeout=timeout_seconds + 2.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = httpx.ReadTimeout(f"Hard timeout after {timeout_seconds}s")
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError(
                internal_detail=f"Gemini STT returned no candidates for {model_id}.",
                retryable=False,
            )
        parts = candidates[0].get("content", {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        return ProviderChatResponse(
            content=text,
            provider=self.name,
            model_id=model_id,
            latency_ms=latency_ms,
        )

    async def synthesize_speech(
        self,
        text: str,
        model_id: str,
        timeout_seconds: float = 60.0,
        voice_name: str = "Kore",
        language: str | None = None,
    ) -> tuple[bytes, str]:
        self._require_configured()
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.GEMINI_BASE_URL).rstrip("/")
        url = f"{base}/models/{model_id}:generateContent"
        params = {"key": get_effective_api_key(self.name)}

        # Gemini 2.5 preview TTS models require an explicit read-aloud instruction
        # or they return HTTP 400 ("Model tried to generate text...").
        prompt_text = (
            f"Say the following text aloud exactly as written:\n\n{text}"
            if "2.5" in (model_id or "").lower()
            else text
        )
        payload = {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name or "Kore"}
                    }
                },
            },
        }
        try:
            http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                resp = await asyncio.wait_for(
                    client.post(url, params=params, json=payload),
                    timeout=timeout_seconds + 2.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = httpx.ReadTimeout(f"Hard timeout after {timeout_seconds}s")
            raise self._map_http_error(exc, model_id)

        candidates = data.get("candidates") or []
        parts = (candidates[0].get("content", {}).get("parts") or []) if candidates else []
        audio_part = next(
            (p["inlineData"] for p in parts if isinstance(p, dict) and "inlineData" in p),
            None,
        )
        if not audio_part or not audio_part.get("data"):
            raise ProviderError(
                error_code="empty_audio",
                internal_detail=f"Gemini TTS returned no audio data for {model_id}.",
                retryable=False,
            )

        try:
            raw_audio = base64.b64decode(audio_part["data"])
        except Exception:
            raise ProviderError(
                error_code="invalid_audio",
                internal_detail=f"Gemini TTS returned invalid base64 audio for {model_id}.",
                retryable=False,
            )
        if not raw_audio:
            raise ProviderError(
                error_code="empty_audio",
                internal_detail=f"Gemini TTS decoded empty audio for {model_id}.",
                retryable=False,
            )

        mime_type = audio_part.get("mimeType", "audio/L16;rate=24000")

        # Wrap raw 16-bit PCM (L16) in a standard WAV container ONLY if not already RIFF/WAVE
        if ("l16" in mime_type.lower() or "pcm" in mime_type.lower()) and not raw_audio.startswith(b"RIFF"):
            sample_rate = 24000
            channels = 1
            if "rate=" in mime_type.lower():
                try:
                    sample_rate = int(mime_type.lower().split("rate=", 1)[1].split(";", 1)[0].strip())
                except ValueError:
                    sample_rate = 24000
            if "channels=" in mime_type.lower():
                try:
                    channels = max(1, min(int(mime_type.lower().split("channels=", 1)[1].split(";", 1)[0].strip()), 2))
                except ValueError:
                    channels = 1
            wav_buf = io.BytesIO()
            with wave.open(wav_buf, "wb") as wf:
                wf.setnchannels(channels)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(raw_audio)
            return wav_buf.getvalue(), "audio/wav"

        if raw_audio.startswith(b"RIFF") and raw_audio[8:12] == b"WAVE":
            return raw_audio, "audio/wav"
        return raw_audio, mime_type.split(";", 1)[0].strip()

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        model_id: str,
        timeout_seconds: float = 45.0,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams Gemini text deltas via official SSE endpoint using `x-goog-api-key` header."""
        self._require_configured()
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.GEMINI_BASE_URL).rstrip("/")
        url = f"{base}/models/{model_id}:streamGenerateContent"
        params = {"alt": "sse"}
        headers = {
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "x-goog-api-key": get_effective_api_key(self.name),
        }
        payload = self._build_payload(messages, temperature, max_tokens)

        start = time.perf_counter()
        chunks: list[str] = []
        usage: dict = {}
        finish_reason = None
        http_timeout = httpx.Timeout(timeout_seconds, connect=10.0, read=timeout_seconds)

        try:
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                async with client.stream("POST", url, params=params, headers=headers, json=payload) as resp:
                    if resp.status_code >= 400:
                        await resp.aread()
                        resp.raise_for_status()
                    async for raw_line in resp.aiter_lines():
                        line = (raw_line or "").strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            event = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event.get("usageMetadata"), dict):
                            usage = event["usageMetadata"]
                        candidates = event.get("candidates") or []
                        if not candidates:
                            continue
                        cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
                        if cand0.get("finishReason"):
                            finish_reason = cand0.get("finishReason")
                        parts = (cand0.get("content") or {}).get("parts") or []
                        delta = "".join(
                            p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)
                        )
                        if delta:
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
                internal_detail=f"Gemini stream returned empty text for {model_id} (finishReason={finish_reason}).",
                retryable=False,
            )

        latency_ms = int((time.perf_counter() - start) * 1000)
        prompt_tok, cand_tok, think_tok, cached_tok, total_tok = _parse_gemini_usage(usage)
        yield {
            "type": "done",
            "response": ProviderChatResponse(
                content=full_text,
                provider=self.name,
                model_id=model_id,
                tokens_in=prompt_tok,
                tokens_out=cand_tok,
                tokens_thinking=think_tok,
                tokens_cached=cached_tok,
                total_tokens=total_tok,
                latency_ms=latency_ms,
                raw_metadata={
                    "finish_reason": finish_reason,
                    "truncated": str(finish_reason or "").upper() == "MAX_TOKENS",
                    "streamed": True,
                },
            ),
        }
