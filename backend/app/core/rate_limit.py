import asyncio
import time
from collections import defaultdict, deque
from typing import Deque, Dict
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from app.core.config import get_settings
from app.core.logging import logger


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self) -> None:
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def allow(self, key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        async with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0

    def reset(self) -> None:
        self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


class RateLimitMiddleware(BaseHTTPMiddleware):
    EXEMPT_PATHS = {"/api/v1/health", "/health", "/docs", "/redoc", "/openapi.json"}

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS" or request.url.path in self.EXEMPT_PATHS:
            return await call_next(request)

        settings = get_settings()
        client_ip = request.client.host if request.client else "unknown"
        path = request.url.path
        is_auth = path in (
            "/api/v1/auth/login",
            "/api/v1/auth/register",
            "/api/v1/auth/change-password",
        )
        is_chat = (
            "/conversations/" in path and path.endswith("/messages")
        ) or "/multimodal" in path
        if is_auth:
            limit = min(settings.RATE_LIMIT_REQUESTS_PER_MINUTE, 20)
            bucket_name = "auth"
        elif is_chat:
            limit = settings.RATE_LIMIT_CHAT_PER_MINUTE
            bucket_name = "chat"
        else:
            limit = settings.RATE_LIMIT_REQUESTS_PER_MINUTE
            bucket_name = "general"
        bucket_key = f"{client_ip}:{bucket_name}"

        allowed, retry_after = await rate_limiter.allow(bucket_key, limit=limit, window_seconds=60)
        if not allowed:
            logger.warning(
                "[RATE_LIMIT] client=%s bucket=%s limit=%d/60s retry_after=%ds method=%s path=%s",
                client_ip,
                bucket_name,
                limit,
                retry_after,
                request.method,
                path,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "error": "rate_limited",
                    "message": "Too many requests. Please wait a moment and try again.",
                },
                headers={"Retry-After": str(retry_after)},
            )

        return await call_next(request)
