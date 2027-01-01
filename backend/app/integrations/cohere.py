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
    ProviderEmbeddingResponse,
    ProviderRerankResponse,
    ProviderRerankResult,
)


class CohereProvider(BaseAIProvider):
    """Hosted Cohere v2 API integration (trial/free tier for chat, embeddings, rerank)."""

    name = "cohere"

    def is_configured(self) -> bool:
        return bool(get_effective_api_key(self.name))

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {get_effective_api_key(self.name)}",
            "Content-Type": "application/json",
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
        base = (get_provider_base_url(self.name) or settings.COHERE_BASE_URL).rstrip("/")
        url = f"{base}/chat"
        payload = {
            "model": model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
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
        parts = data.get("message", {}).get("content") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise ProviderError(internal_detail=f"Cohere returned empty text for {model_id}.")
        usage = (data.get("usage") or {}).get("tokens") or {}
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        tot_tok = usage.get("total_tokens")
        finish_reason = data.get("finish_reason")
        return ProviderChatResponse(
            content=text,
            provider=self.name,
            model_id=model_id,
            tokens_in=int(in_tok) if isinstance(in_tok, (int, float)) else None,
            tokens_out=int(out_tok) if isinstance(out_tok, (int, float)) else None,
            total_tokens=int(tot_tok) if isinstance(tot_tok, (int, float)) else None,
            latency_ms=latency_ms,
            raw_metadata={
                "finish_reason": finish_reason,
                "truncated": str(finish_reason or "").upper() in ("MAX_TOKENS", "LENGTH"),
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
        base = (get_provider_base_url(self.name) or settings.COHERE_BASE_URL).rstrip("/")
        url = f"{base}/embed"
        payload = {
            "model": model_id,
            "texts": [t[:4000] for t in texts],
            "input_type": "search_document",
            "embedding_types": ["float"],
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
        embeddings = (data.get("embeddings") or {}).get("float") or []
        return ProviderEmbeddingResponse(
            embeddings=embeddings,
            provider=self.name,
            model_id=model_id,
            latency_ms=latency_ms,
        )

    async def rerank(
        self,
        query: str,
        documents: list[str],
        model_id: str,
        top_n: int = 5,
        timeout_seconds: float = 30.0,
    ) -> ProviderRerankResponse:
        self._require_configured()
        settings = get_settings()
        base = (get_provider_base_url(self.name) or settings.COHERE_BASE_URL).rstrip("/")
        url = f"{base}/rerank"
        payload = {
            "model": model_id,
            "query": query,
            "documents": documents,
            "top_n": min(top_n, len(documents)),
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
        items = [
            ProviderRerankResult(
                index=int(item["index"]),
                relevance_score=float(item["relevance_score"]),
                document=documents[int(item["index"])],
            )
            for item in (data.get("results") or [])
        ]
        return ProviderRerankResponse(
            results=items,
            provider=self.name,
            model_id=model_id,
            latency_ms=latency_ms,
        )
