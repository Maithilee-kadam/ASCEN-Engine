import base64
import io
import time
from typing import Optional
import httpx
from PIL import Image, ImageOps
from app.core.config import get_settings
from app.core.exceptions import (
    ConfigurationError,
    ProviderError,
    ProviderRateLimitError,
)
from app.integrations.base import BaseAIProvider, ProviderImageResponse
from app.security.api_keys import (
    get_cached_provider_config,
    get_effective_api_key,
    get_provider_base_url,
)
from app.security.file_validation import validate_image_bytes

DEFAULT_CLOUDFLARE_BASE_URL = "https://api.cloudflare.com/client/v4"
DEFAULT_CLOUDFLARE_IMAGE_MODEL = "@cf/black-forest-labs/flux-1-schnell"
DEFAULT_CLOUDFLARE_EDIT_MODEL = "@cf/black-forest-labs/flux-2-klein-4b"


def _prepare_reference_png(image_bytes: bytes, *, max_dim: int = 512) -> tuple[bytes, str]:
    """Re-encodes a validated reference image (EXIF stripped, max 512x512) for FLUX.2 input."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=92)
        return out.getvalue(), "image/jpeg"


def _snap_dim(value: int, *, minimum: int = 512, maximum: int = 1024) -> int:
    clamped = min(max(int(value or 768), minimum), maximum)
    return max(minimum, (clamped // 64) * 64)


def _anchor_reference_prompt(prompt: str, *, max_len: int = 2048) -> str:
    """Anchors a FLUX.2 edit prompt to input_image_0 without contradicting Balanced/Creative styling."""
    clean = (prompt or "").strip()
    lowered_window = clean[:max_len].lower()
    if "input_image_0" in lowered_window:
        return clean[:max_len]
    # Upstream already enforced a level-aware identity constraint (Subtle/Balanced/Creative or explicit user override)
    if (
        "unrequested bindi, sindoor, saree, lehenga" in lowered_window
        or "unrequested bindi, sindoor, makeup" in lowered_window
        or ("preserving their recognizable facial identity" in lowered_window and "explicit styling" in lowered_window)
    ):
        anchor = "Apply this transformation strictly to the subject in input_image_0. "
        if len(anchor) + len(clean) > max_len:
            return f"{anchor}{clean[:max(0, max_len - len(anchor))]}"
        return f"{anchor}{clean}"
    prefix = (
        "Transform the subject in input_image_0 while keeping their exact recognizable facial identity "
        "and gender presentation; any styling or clothing changes must stay strictly consistent with "
        "the subject's gender presentation without unrequested bindi, sindoor, saree, lehenga, "
        "feminine makeup/jewelry on a male subject, or beard, mustache, sherwani on a female subject. "
    )
    if not clean:
        return prefix.strip()[:max_len]
    combined = f"{prefix}{clean}"
    if len(combined) > max_len:
        available = max(0, max_len - len(prefix))
        return f"{prefix}{clean[:available]}"
    return combined


def _parse_cloudflare_credentials(raw_secret: Optional[str]) -> tuple[str, str]:
    """Parses `ACCOUNT_ID:API_TOKEN` stored in the Dynamic API Key Vault.

    Falls back to `CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_API_TOKEN` env settings
    when no vault key is supplied.
    """
    cleaned = (raw_secret or "").strip()
    if ":" in cleaned:
        account_id, api_token = cleaned.split(":", 1)
        account_id = account_id.strip()
        api_token = api_token.strip()
        if account_id and api_token:
            return account_id, api_token

    settings = get_settings()
    env_account = (settings.CLOUDFLARE_ACCOUNT_ID or "").strip()
    env_token = (settings.CLOUDFLARE_API_TOKEN or "").strip()
    if env_account and env_token:
        return env_account, env_token
    return "", ""


class CloudflareWorkersAIProvider(BaseAIProvider):
    """Cloudflare Workers AI free-tier image generation adapter (FLUX.1 Schnell).

    Free tier includes 10,000 Neurons/day with no credit card required.
    Store credentials dynamically on the API Keys page as:
        ACCOUNT_ID:API_TOKEN
    """

    name = "cloudflare"
    supports_image_edit = True
    requires_community_consent = False

    def is_configured(self) -> bool:
        cfg = get_cached_provider_config(self.name)
        if cfg is not None and not cfg.get("is_enabled", True):
            return False
        account_id, api_token = _parse_cloudflare_credentials(get_effective_api_key(self.name))
        return bool(account_id and api_token)

    async def generate_image(
        self,
        prompt: str,
        model_id: str,
        width: int = 768,
        height: int = 768,
        timeout_seconds: float = 60.0,
    ) -> ProviderImageResponse:
        account_id, api_token = _parse_cloudflare_credentials(get_effective_api_key(self.name))
        if not account_id or not api_token:
            raise ConfigurationError(
                message="Cloudflare Workers AI credentials are not configured.",
                internal_detail="Missing Cloudflare ACCOUNT_ID:API_TOKEN in vault or .env.",
            )

        cfg = get_cached_provider_config(self.name)
        if cfg is not None and not cfg.get("is_enabled", True):
            raise ConfigurationError(
                message="Cloudflare Workers AI is currently disabled.",
                internal_detail="Provider cloudflare is disabled in provider_configs.",
            )

        base = (get_provider_base_url(self.name) or DEFAULT_CLOUDFLARE_BASE_URL).rstrip("/")
        target_model = (model_id or "").strip() or DEFAULT_CLOUDFLARE_IMAGE_MODEL
        if target_model == "default":
            target_model = DEFAULT_CLOUDFLARE_IMAGE_MODEL
        url = f"{base}/accounts/{account_id}/ai/run/{target_model}"

        headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "prompt": (prompt or "").strip()[:2048],
            "steps": 4,
        }

        start = time.perf_counter()
        image_bytes = b""
        mime_type = "image/jpeg"

        try:
            async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True) as client:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code == 429:
                    raise self._parse_rate_limit_error(resp, target_model)
                if resp.status_code in (401, 403):
                    raise ProviderError(
                        message="Cloudflare Workers AI authentication failed. Check your ACCOUNT_ID:API_TOKEN.",
                        status_code=502,
                        error_code="provider_auth_error",
                        internal_detail=f"Cloudflare auth error {resp.status_code} for {target_model}",
                        retryable=False,
                    )
                resp.raise_for_status()

                content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if content_type.startswith("image/"):
                    image_bytes = resp.content
                    mime_type = content_type
                else:
                    body = resp.json() or {}
                    if body.get("success") is False:
                        errs = body.get("errors") or []
                        msg = errs[0].get("message", "Unknown error") if errs and isinstance(errs[0], dict) else str(errs)
                        raise ProviderError(
                            error_code="provider_error",
                            internal_detail=f"Cloudflare API error: {msg}",
                            retryable=False,
                        )
                    b64 = ((body.get("result") or {}).get("image") or "").strip()
                    if not b64:
                        raise ProviderError(
                            error_code="invalid_image_response",
                            internal_detail="Cloudflare Workers AI returned no image data.",
                            retryable=False,
                        )
                    if "," in b64 and b64.startswith("data:"):
                        b64 = b64.split(",", 1)[1]
                    image_bytes = base64.b64decode(b64)
                    mime_type = "image/jpeg"
        except (ProviderError, ProviderRateLimitError, ConfigurationError):
            raise
        except Exception as exc:
            raise self._map_http_error(exc, target_model)

        try:
            meta = validate_image_bytes(image_bytes, mime_type)
        except Exception as exc:
            raise ProviderError(
                message="Cloudflare Workers AI returned an invalid image. Please try again.",
                error_code="invalid_image_response",
                internal_detail=f"Cloudflare image validation failed: {exc}",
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
        model_id: str = DEFAULT_CLOUDFLARE_EDIT_MODEL,
        width: int = 768,
        height: int = 768,
        strength: float = 0.55,
        timeout_seconds: float = 90.0,
    ) -> ProviderImageResponse:
        """Transforms a reference photograph using Cloudflare FLUX.2 Klein 4B multipart API.

        Strips EXIF metadata and downscales reference input to <=512x512 before transmission.
        """
        account_id, api_token = _parse_cloudflare_credentials(get_effective_api_key(self.name))
        if not account_id or not api_token:
            raise ConfigurationError(
                message="Cloudflare Workers AI credentials are not configured.",
                internal_detail="Missing Cloudflare ACCOUNT_ID:API_TOKEN in vault or .env.",
            )

        cfg = get_cached_provider_config(self.name)
        if cfg is not None and not cfg.get("is_enabled", True):
            raise ConfigurationError(
                message="Cloudflare Workers AI is currently disabled.",
                internal_detail="Provider cloudflare is disabled in provider_configs.",
            )

        try:
            ref_bytes, ref_mime = _prepare_reference_png(reference_image_bytes, max_dim=512)
        except Exception as exc:
            raise ProviderError(
                message="Could not prepare the uploaded reference photo for transformation.",
                status_code=400,
                error_code="invalid_reference_image",
                internal_detail=f"Reference preparation failed: {exc}",
                retryable=False,
            )

        target_model = (model_id or "").strip() or DEFAULT_CLOUDFLARE_EDIT_MODEL
        if "flux-1-schnell" in target_model or target_model == "default":
            target_model = DEFAULT_CLOUDFLARE_EDIT_MODEL

        req_w = _snap_dim(width, minimum=512, maximum=1024)
        req_h = _snap_dim(height, minimum=512, maximum=1024)

        base = (get_provider_base_url(self.name) or DEFAULT_CLOUDFLARE_BASE_URL).rstrip("/")
        url = f"{base}/accounts/{account_id}/ai/run/{target_model}"
        headers = {"Authorization": f"Bearer {api_token}"}
        anchored_prompt = _anchor_reference_prompt(prompt, max_len=2048)
        files = {
            "prompt": (None, anchored_prompt),
            "width": (None, str(req_w)),
            "height": (None, str(req_h)),
            "input_image_0": ("reference.jpg", ref_bytes, ref_mime),
        }

        start = time.perf_counter()
        image_bytes = b""
        mime_type = "image/jpeg"
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True) as client:
                resp = await client.post(url, headers=headers, files=files)
                if resp.status_code == 429:
                    raise self._parse_rate_limit_error(resp, target_model)
                if resp.status_code in (401, 403):
                    raise ProviderError(
                        message="Cloudflare Workers AI rejected the image transformation request. Check your token permissions or account quota.",
                        status_code=502,
                        error_code="provider_auth_error",
                        internal_detail=f"Cloudflare edit auth/access error {resp.status_code} for {target_model}",
                        retryable=False,
                    )
                resp.raise_for_status()

                content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if content_type.startswith("image/"):
                    image_bytes = resp.content
                    mime_type = content_type
                else:
                    body = resp.json() or {}
                    if body.get("success") is False:
                        errs = body.get("errors") or []
                        msg = errs[0].get("message", "Unknown error") if errs and isinstance(errs[0], dict) else str(errs)
                        raise ProviderError(
                            error_code="provider_error",
                            internal_detail=f"Cloudflare FLUX.2 error: {msg}",
                            retryable=False,
                        )
                    b64 = ((body.get("result") or {}).get("image") or "").strip()
                    if not b64:
                        raise ProviderError(
                            error_code="invalid_image_response",
                            internal_detail="Cloudflare FLUX.2 returned no image data.",
                            retryable=False,
                        )
                    if "," in b64 and b64.startswith("data:"):
                        b64 = b64.split(",", 1)[1]
                    image_bytes = base64.b64decode(b64)
                    mime_type = "image/jpeg"
        except (ProviderError, ProviderRateLimitError, ConfigurationError):
            raise
        except Exception as exc:
            raise self._map_http_error(exc, target_model)

        try:
            meta = validate_image_bytes(image_bytes, mime_type)
        except Exception as exc:
            raise ProviderError(
                message="Cloudflare Workers AI returned an invalid transformed image. Please try again.",
                error_code="invalid_image_response",
                internal_detail=f"Cloudflare FLUX.2 image validation failed: {exc}",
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
