import asyncio
import base64
import io
import time
from urllib.parse import urlparse
import httpx
from PIL import Image, ImageOps
from app.core.exceptions import ProviderError, ProviderRateLimitError, ProviderTimeoutError
from app.integrations.base import BaseAIProvider, ProviderImageResponse
from app.security.api_keys import (
    get_cached_provider_config,
    get_effective_api_key,
    get_provider_base_url,
)
from app.security.file_validation import validate_image_bytes

DEFAULT_AIHORDE_BASE_URL = "https://aihorde.net/api/v2"
DEFAULT_AIHORDE_MODEL = "Deliberate"
ANONYMOUS_KEY = "0000000000"


def _snap_dim(value: int, *, minimum: int = 512, maximum: int = 512) -> int:
    """AI Horde anonymous free tier allows up to 512x512 without upfront kudos."""
    clamped = min(max(int(value or 512), minimum), maximum)
    return (clamped // 64) * 64


class AIHordeProvider(BaseAIProvider):
    """Hosted AI Horde community-powered free text-to-image REST adapter.

    - Works free with no account or credit card (anonymous key `0000000000`).
    - If a user stores a free AI Horde API key in the Dynamic API Key Vault,
      it is used automatically for higher queue priority.
    - Always enforces `nsfw: False` and `censor_nsfw: True`.
    - Strictly validates returned image URLs (HTTPS only) and decoded image bytes.
    """

    name = "aihorde"
    supports_image_edit = True
    requires_community_consent = True

    def is_configured(self) -> bool:
        cfg = get_cached_provider_config(self.name)
        if cfg is not None:
            if not cfg.get("is_enabled", True):
                return False
            if not cfg.get("requires_api_key", False):
                return True
        return True

    def _headers(self) -> dict[str, str]:
        api_key = get_effective_api_key(self.name) or ANONYMOUS_KEY
        return {
            "apikey": api_key,
            "Client-Agent": "ASCEN-Engine:1.0:https://ascen-engine.local",
            "Content-Type": "application/json",
        }

    async def generate_image(
        self,
        prompt: str,
        model_id: str,
        width: int = 512,
        height: int = 512,
        timeout_seconds: float = 90.0,
    ) -> ProviderImageResponse:
        self._require_configured()
        base = (get_provider_base_url(self.name) or DEFAULT_AIHORDE_BASE_URL).rstrip("/")
        target_model = model_id if (model_id and model_id != "default") else DEFAULT_AIHORDE_MODEL
        req_w = _snap_dim(width, minimum=512, maximum=512)
        req_h = _snap_dim(height, minimum=512, maximum=512)

        payload = {
            "prompt": (prompt or "").strip(),
            "params": {
                "width": req_w,
                "height": req_h,
                "steps": 18,
                "cfg_scale": 7.0,
                "n": 1,
                "sampler_name": "k_euler",
            },
            "nsfw": False,
            "censor_nsfw": True,
            "trusted_workers": False,
            "slow_workers": True,
            "models": [target_model],
            "r2": True,
            "shared": False,
        }

        start = time.perf_counter()
        deadline = start + max(float(timeout_seconds or 90.0), 30.0)
        headers = self._headers()

        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                # 1. Submit async generation job
                sub = await client.post(f"{base}/generate/async", headers=headers, json=payload)
                if sub.status_code == 429:
                    raise self._parse_rate_limit_error(sub, target_model)
                sub.raise_for_status()
                job_id = (sub.json() or {}).get("id")
                if not job_id:
                    raise ProviderError(
                        error_code="invalid_image_response",
                        internal_detail="AI Horde did not return a generation job id.",
                        retryable=False,
                    )

                # 2. Poll check endpoint within deadline
                done = False
                while time.perf_counter() < deadline:
                    await asyncio.sleep(3.5)
                    chk = await client.get(f"{base}/generate/check/{job_id}", headers=headers)
                    chk.raise_for_status()
                    chk_data = chk.json() or {}
                    if chk_data.get("faulted"):
                        raise ProviderError(
                            error_code="provider_error",
                            internal_detail=f"AI Horde job faulted for {target_model}.",
                            retryable=False,
                        )
                    if chk_data.get("is_possible") is False:
                        raise ProviderRateLimitError(
                            internal_detail=f"AI Horde has no workers available for {target_model}.",
                            is_daily_quota=False,
                            reset_after_seconds=60.0,
                        )
                    if chk_data.get("done"):
                        done = True
                        break

                if not done:
                    # Best-effort cancel so we don't waste volunteer GPU time
                    try:
                        await client.delete(f"{base}/generate/status/{job_id}", headers=headers)
                    except Exception:
                        pass
                    raise ProviderTimeoutError(
                        internal_detail=f"AI Horde job timed out after {int(timeout_seconds)}s for {target_model}."
                    )

                # 3. Fetch final generation metadata & image URL
                st = await client.get(f"{base}/generate/status/{job_id}", headers=headers)
                st.raise_for_status()
                gens = (st.json() or {}).get("generations") or []
                if not gens or not isinstance(gens[0], dict):
                    raise ProviderError(
                        error_code="invalid_image_response",
                        internal_detail="AI Horde completed without returning image generations.",
                        retryable=False,
                    )
                if gens[0].get("censored"):
                    raise ProviderError(
                        message="The generated image was filtered by safety moderation. Please rephrase your prompt.",
                        error_code="image_censored",
                        internal_detail="AI Horde censored generated output.",
                        retryable=False,
                    )
                img_url = str(gens[0].get("img") or "").strip()
                parsed_url = urlparse(img_url)
                if parsed_url.scheme != "https" or not parsed_url.netloc:
                    raise ProviderError(
                        error_code="invalid_image_response",
                        internal_detail="AI Horde returned an unsafe or non-HTTPS image URL.",
                        retryable=False,
                    )

                # 4. Download actual image bytes and validate strictly
                dl = await client.get(img_url, timeout=30.0)
                dl.raise_for_status()
                image_bytes = dl.content
                claimed_mime = dl.headers.get("content-type", "image/webp").split(";", 1)[0].strip()
        except (ProviderError, ProviderRateLimitError, ProviderTimeoutError):
            raise
        except Exception as exc:
            raise self._map_http_error(exc, target_model)

        try:
            meta = validate_image_bytes(image_bytes, claimed_mime)
        except Exception as exc:
            raise ProviderError(
                message="The backup image service returned an invalid image. Please try again.",
                error_code="invalid_image_response",
                internal_detail=f"AI Horde image validation failed: {exc}",
                retryable=False,
            )

        latency_ms = int((time.perf_counter() - start) * 1000)
        return ProviderImageResponse(
            image_bytes=image_bytes,
            mime_type=meta["mime_type"],
            provider=self.name,
            model_id=target_model,
            latency_ms=latency_ms,
        )

    async def edit_image(
        self,
        prompt: str,
        reference_image_bytes: bytes,
        reference_mime_type: str,
        model_id: str = DEFAULT_AIHORDE_MODEL,
        width: int = 512,
        height: int = 512,
        strength: float = 0.55,
        timeout_seconds: float = 120.0,
    ) -> ProviderImageResponse:
        """Image-to-image transformation via AI Horde community workers.

        Caller (`OmniRouter.route_image_edit`) MUST enforce explicit user consent
        before invoking this method with a personal reference photograph.
        """
        self._require_configured()
        base = (get_provider_base_url(self.name) or DEFAULT_AIHORDE_BASE_URL).rstrip("/")
        target_model = model_id if (model_id and model_id != "default") else DEFAULT_AIHORDE_MODEL
        req_w = _snap_dim(width, minimum=512, maximum=512)
        req_h = _snap_dim(height, minimum=512, maximum=512)
        denoising = round(min(max(float(strength or 0.55), 0.15), 0.92), 2)

        try:
            with Image.open(io.BytesIO(reference_image_bytes)) as img:
                img = ImageOps.exif_transpose(img).convert("RGB")
                img.thumbnail((req_w, req_h), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="WEBP", quality=88)
                source_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception as exc:
            raise ProviderError(
                message="Could not prepare the uploaded reference photo for AI Horde.",
                status_code=400,
                error_code="invalid_reference_image",
                internal_detail=f"AI Horde source preparation failed: {exc}",
                retryable=False,
            )

        payload = {
            "prompt": (prompt or "").strip(),
            "source_image": source_b64,
            "source_processing": "img2img",
            "params": {
                "width": req_w,
                "height": req_h,
                "steps": 20,
                "cfg_scale": 7.0,
                "denoising_strength": denoising,
                "n": 1,
                "sampler_name": "k_euler_a",
            },
            "nsfw": False,
            "censor_nsfw": True,
            "trusted_workers": False,
            "slow_workers": True,
            "models": [target_model],
            "r2": True,
            "shared": False,
        }

        start = time.perf_counter()
        deadline = start + max(float(timeout_seconds or 120.0), 30.0)
        headers = self._headers()

        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                sub = await client.post(f"{base}/generate/async", headers=headers, json=payload)
                if sub.status_code == 429:
                    raise self._parse_rate_limit_error(sub, target_model)
                sub.raise_for_status()
                job_id = (sub.json() or {}).get("id")
                if not job_id:
                    raise ProviderError(
                        error_code="invalid_image_response",
                        internal_detail="AI Horde img2img did not return a generation job id.",
                        retryable=False,
                    )
                done = False
                while time.perf_counter() < deadline:
                    await asyncio.sleep(3.5)
                    chk = await client.get(f"{base}/generate/check/{job_id}", headers=headers)
                    chk.raise_for_status()
                    chk_data = chk.json() or {}
                    if chk_data.get("faulted"):
                        raise ProviderError(
                            error_code="provider_error",
                            internal_detail=f"AI Horde img2img job faulted for {target_model}.",
                            retryable=False,
                        )
                    if chk_data.get("is_possible") is False:
                        raise ProviderRateLimitError(
                            internal_detail=f"AI Horde has no workers available for {target_model}.",
                            is_daily_quota=False,
                            reset_after_seconds=60.0,
                        )
                    if chk_data.get("done"):
                        done = True
                        break

                if not done:
                    try:
                        await client.delete(f"{base}/generate/status/{job_id}", headers=headers)
                    except Exception:
                        pass
                    raise ProviderTimeoutError(
                        internal_detail=f"AI Horde img2img timed out after {int(timeout_seconds)}s for {target_model}."
                    )

                st = await client.get(f"{base}/generate/status/{job_id}", headers=headers)
                st.raise_for_status()
                gens = (st.json() or {}).get("generations") or []
                if not gens or not isinstance(gens[0], dict):
                    raise ProviderError(
                        error_code="invalid_image_response",
                        internal_detail="AI Horde img2img returned no generations.",
                        retryable=False,
                    )
                if gens[0].get("censored"):
                    raise ProviderError(
                        message="The transformed image was filtered by safety moderation. Please rephrase your prompt.",
                        error_code="image_censored",
                        internal_detail="AI Horde img2img output censored.",
                        retryable=False,
                    )
                img_url = str(gens[0].get("img") or "").strip()
                parsed_url = urlparse(img_url)
                if parsed_url.scheme != "https" or not parsed_url.netloc:
                    raise ProviderError(
                        error_code="invalid_image_response",
                        internal_detail="AI Horde img2img returned an unsafe image URL.",
                        retryable=False,
                    )
                dl = await client.get(img_url, timeout=30.0)
                dl.raise_for_status()
                image_bytes = dl.content
                claimed_mime = dl.headers.get("content-type", "image/webp").split(";", 1)[0].strip()
        except (ProviderError, ProviderRateLimitError, ProviderTimeoutError):
            raise
        except Exception as exc:
            raise self._map_http_error(exc, target_model)

        try:
            meta = validate_image_bytes(image_bytes, claimed_mime)
        except Exception as exc:
            raise ProviderError(
                message="The backup image service returned an invalid transformed image.",
                error_code="invalid_image_response",
                internal_detail=f"AI Horde img2img validation failed: {exc}",
                retryable=False,
            )

        latency_ms = int((time.perf_counter() - start) * 1000)
        return ProviderImageResponse(
            image_bytes=image_bytes,
            mime_type=meta["mime_type"],
            provider=self.name,
            model_id=target_model,
            latency_ms=latency_ms,
        )
