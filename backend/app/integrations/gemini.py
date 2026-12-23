import asyncio
import base64
import io
import time
import wave
import httpx
from app.core.config import get_settings
from app.core.exceptions import ProviderError
from app.security.api_keys import get_effective_api_key, get_provider_base_url
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
    ProviderEmbeddingResponse,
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
        parts = candidates[0].get("content", {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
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
