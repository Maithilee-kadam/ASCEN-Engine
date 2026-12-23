import asyncio
import re
import secrets
import time
from urllib.parse import quote
import httpx
from app.core.config import get_settings
from app.core.exceptions import ProviderError, ProviderRateLimitError
from app.integrations.base import BaseAIProvider, ProviderImageResponse
from app.security.api_keys import (
    get_cached_provider_config,
    get_effective_api_key,
    get_provider_base_url,
)
from app.security.file_validation import validate_image_bytes


class PollinationsProvider(BaseAIProvider):
    """Hosted Pollinations.ai free-tier image generation adapter.

    Works on the public free endpoint with no API key required; if an optional
    API key is stored in the Dynamic API Key Vault or .env, it is sent as Bearer auth.
    """

    name = "pollinations"

    def is_configured(self) -> bool:
        cfg = get_cached_provider_config(self.name)
        if cfg is not None:
            if not cfg.get("is_enabled", True):
                return False
            if not cfg.get("requires_api_key", True):
                return True
        return bool(get_settings().POLLINATIONS_ENABLED or get_effective_api_key(self.name))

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
        base = (get_provider_base_url(self.name) or settings.POLLINATIONS_BASE_URL).rstrip("/")
        encoded_prompt = quote((prompt or "").strip(), safe="")
        url = f"{base}/prompt/{encoded_prompt}"
        # Unique seed ensures consecutive image requests never reuse a cached image
        params = {
            "width": min(max(int(width), 256), 1024),
            "height": min(max(int(height), 256), 1024),
            "nologo": "true",
            "seed": secrets.randbelow(2_147_483_647) + 1,
        }
        if model_id and model_id != "default":
            params["model"] = model_id

        headers = {}
        api_key = get_effective_api_key(self.name)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        start = time.perf_counter()
        image_bytes = b""
        mime_type = "image/jpeg"
        # Allow at most 1 short bounded retry on transient HTTP 503 overload
        # (e.g., Pollinations Classic API "Retry after 10s").
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True) as client:
                    resp = await client.get(url, params=params, headers=headers)
                    if resp.status_code == 503 and attempt == 0:
                        wait_s = 10.0
                        ra = resp.headers.get("retry-after")
                        if ra:
                            try:
                                wait_s = min(max(float(ra), 2.0), 12.0)
                            except ValueError:
                                pass
                        else:
                            m = re.search(r"retry\s+after\s+(\d+)", resp.text or "", re.IGNORECASE)
                            if m:
                                wait_s = min(max(float(m.group(1)), 2.0), 12.0)
                        await asyncio.sleep(wait_s)
                        continue
                    if resp.status_code == 402 and "free_limit" in (resp.text or "").lower():
                        # Pollinations free tier returns HTTP 402 FREE_LIMIT (1 image per 45s per network).
                        # Treat as temporary rate-limit cooldown so Omni Router fails over immediately
                        # to the backup image provider without hammering Pollinations.
                        wait_s = 45.0
                        m = re.search(r"retry\s+after\s+(\d+)", resp.text or "", re.IGNORECASE)
                        if m:
                            wait_s = min(max(float(m.group(1)), 15.0), 120.0)
                        raise ProviderRateLimitError(
                            internal_detail=(
                                f"pollinations/{model_id} free interval limit (402 FREE_LIMIT, "
                                f"cooldown={int(wait_s)}s)"
                            ),
                            is_daily_quota=False,
                            reset_after_seconds=wait_s,
                            scope_provider=False,
                        )
                    resp.raise_for_status()
                    image_bytes = resp.content
                    mime_type = resp.headers.get("content-type", "image/jpeg").split(";", 1)[0].strip()
                    break
            except ProviderRateLimitError:
                raise
            except Exception as exc:
                raise self._map_http_error(exc, model_id)

        if not image_bytes or not mime_type.startswith("image/"):
            raise ProviderError(
                error_code="invalid_image_response",
                internal_detail=f"Pollinations returned non-image response: {mime_type}",
                retryable=False,
            )

        try:
            meta = validate_image_bytes(image_bytes, mime_type)
        except Exception as exc:
            raise ProviderError(
                message="The image service returned an invalid or corrupted image. Please try again.",
                error_code="invalid_image_response",
                internal_detail=f"Pollinations image validation failed: {exc}",
                retryable=False,
            )

        latency_ms = int((time.perf_counter() - start) * 1000)
        return ProviderImageResponse(
            image_bytes=image_bytes,
            mime_type=meta["mime_type"],
            provider=self.name,
            model_id=model_id,
            latency_ms=latency_ms,
        )
