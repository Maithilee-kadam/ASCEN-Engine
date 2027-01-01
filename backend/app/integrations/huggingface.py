import time
import httpx
from app.core.config import get_settings
from app.core.exceptions import ConfigurationError, ProviderError
from app.security.api_keys import get_effective_api_key, get_provider_base_url
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
    ProviderEmbeddingResponse,
    ProviderImageResponse,
)


class HuggingFaceProvider(BaseAIProvider):
    """Hosted Hugging Face Inference Providers router integration.

    Note: Not every Hugging Face model offers free hosted inference.
    Only configure models verified to be active on Inference Providers.
    """

    name = "huggingface"

    def is_configured(self) -> bool:
        return bool(get_effective_api_key(self.name))

    def _headers(self, content_type: str = "application/json") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {get_effective_api_key(self.name)}",
            "Content-Type": content_type,
        }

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
        base = (get_provider_base_url(self.name) or settings.HUGGINGFACE_BASE_URL).rstrip("/")
        url = f"{base}/v1/chat/completions"
        payload = {
            "model": model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        start = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(url, headers=self._headers(), json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(
                internal_detail=f"Hugging Face returned empty choices for {model_id}."
            )
        content = (choices[0].get("message", {}).get("content") or "").strip()
        finish_reason = choices[0].get("finish_reason")
        usage = data.get("usage") or {}
        p_tok = usage.get("prompt_tokens")
        c_tok = usage.get("completion_tokens")
        t_tok = usage.get("total_tokens")
        return ProviderChatResponse(
            content=content,
            provider=self.name,
            model_id=model_id,
            tokens_in=int(p_tok) if isinstance(p_tok, (int, float)) else None,
            tokens_out=int(c_tok) if isinstance(c_tok, (int, float)) else None,
            total_tokens=int(t_tok) if isinstance(t_tok, (int, float)) else None,
            latency_ms=latency_ms,
            raw_metadata={
                "finish_reason": finish_reason,
                "truncated": str(finish_reason or "").lower() in ("length", "max_tokens"),
            },
        )

    async def generate_image(
        self,
        prompt: str,
        model_id: str,
        width: int = 768,
        height: int = 768,
        timeout_seconds: float = 60.0,
    ) -> ProviderImageResponse:
        self._require_configured()
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.HUGGINGFACE_BASE_URL).rstrip("/")
        url = f"{base}/hf-inference/models/{model_id}"
        payload = {
            "inputs": prompt,
            "parameters": {"width": width, "height": height},
        }
        start = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(url, headers=self._headers(), json=payload)
                resp.raise_for_status()
                image_bytes = resp.content
                mime_type = resp.headers.get("content-type", "image/png").split(";", 1)[0]
        except Exception as exc:
            raise self._map_http_error(exc, model_id)

        if not image_bytes or not mime_type.startswith("image/"):
            raise ProviderError(
                internal_detail=f"Hugging Face image endpoint returned non-image response: {mime_type}"
            )
        latency_ms = int((time.perf_counter() - start) * 1000)
        return ProviderImageResponse(
            image_bytes=image_bytes,
            mime_type=mime_type,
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
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.HUGGINGFACE_BASE_URL).rstrip("/")
        url = f"{base}/hf-inference/models/{model_id}"
        start = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(
                    url,
                    headers=self._headers(content_type=mime_type or "audio/webm"),
                    content=audio_bytes,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        text = data.get("text", "").strip() if isinstance(data, dict) else ""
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
        voice_name: str | None = None,
        language: str | None = None,
    ) -> tuple[bytes, str]:
        self._require_configured()
        if not model_id:
            raise ConfigurationError(
                message="Voice synthesis is not configured on the server yet.",
                internal_detail="HUGGINGFACE_TTS_MODEL is blank.",
            )
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.HUGGINGFACE_BASE_URL).rstrip("/")
        url = f"{base}/hf-inference/models/{model_id}"
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(url, headers=self._headers(), json={"inputs": text})
                resp.raise_for_status()
                audio_bytes = resp.content
                mime_type = resp.headers.get("content-type", "audio/flac").split(";", 1)[0]
                return audio_bytes, mime_type
        except Exception as exc:
            raise self._map_http_error(exc, model_id)

    async def create_embeddings(
        self,
        texts: list[str],
        model_id: str,
        timeout_seconds: float = 30.0,
    ) -> ProviderEmbeddingResponse:
        self._require_configured()
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.HUGGINGFACE_BASE_URL).rstrip("/")
        url = (
            f"{base}/hf-inference/models/"
            f"{model_id}/pipeline/feature-extraction"
        )
        start = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(url, headers=self._headers(), json={"inputs": texts})
                resp.raise_for_status()
                vectors = resp.json()
        except Exception as exc:
            raise self._map_http_error(exc, model_id)

        latency_ms = int((time.perf_counter() - start) * 1000)
        if not isinstance(vectors, list):
            raise ProviderError(internal_detail="Unexpected Hugging Face embedding payload.")
        return ProviderEmbeddingResponse(
            embeddings=vectors,
            provider=self.name,
            model_id=model_id,
            latency_ms=latency_ms,
        )
