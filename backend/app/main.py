from contextlib import asynccontextmanager
import re
import time
import uuid
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.api import (
    agent as agent_api,
    api_keys,
    auth,
    chat,
    code_execution as code_execution_api,
    data as data_api,
    documents as documents_api,
    files,
    health,
    mcp as mcp_api,
    multimodal,
    settings as settings_api,
    tasks,
    workspace,
    ws,
)
from app.core.config import get_settings
from app.core.exceptions import AscenException
from app.core.logging import logger, redact_url_for_log, setup_logging
from app.core.rate_limit import RateLimitMiddleware
from app.agent.task_failover import recover_unfinished_tasks
from app.database.seed import seed_model_configurations, seed_provider_configs
from app.database.session import SessionLocal, init_db
from app.sandbox.service_manager import service_manager
from app.security.api_keys import refresh_dynamic_key_cache
from app.services.pty_terminal_manager import pty_terminal_manager


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    init_db()
    db = SessionLocal()
    try:
        seed_provider_configs(db)
        seed_model_configurations(db)
        refresh_dynamic_key_cache(db)
        recover_unfinished_tasks(db)
        await service_manager.reconcile_on_startup(db)
    finally:
        db.close()
    cfg = get_settings()
    if cfg.JWT_SECRET_KEY == "ascen-dev-only-secret-change-in-production-32chars!":
        if cfg.APP_ENV.lower() == "production":
            raise RuntimeError(
                "Refusing to start in production with the default JWT_SECRET_KEY. "
                "Set a strong random JWT_SECRET_KEY in the environment."
            )
        logger.critical(
            "SECURITY WARNING: Using default development JWT_SECRET_KEY. "
            "Set a strong random JWT_SECRET_KEY before deploying or sharing this workspace."
        )
    logger.info("ASCEN Engine backend started.")
    yield
    try:
        await pty_terminal_manager.shutdown_all()
    except Exception as exc:
        logger.warning(f"Graceful PTY terminal cleanup error: {type(exc).__name__}")
    db_down = SessionLocal()
    try:
        await service_manager.shutdown_cleanup(db_down)
    except Exception as exc:
        logger.warning(f"Graceful service shutdown cleanup error: {type(exc).__name__}")
    finally:
        db_down.close()
    logger.info("ASCEN Engine backend shutting down.")


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9\-_]{4,64}$")


def _get_or_create_request_id(request: Request) -> str:
    incoming = (request.headers.get("x-request-id") or "").strip()
    if incoming and _REQUEST_ID_RE.match(incoming):
        return incoming
    return uuid.uuid4().hex[:8]


def _request_id_from_state(request: Request) -> str:
    return getattr(request.state, "request_id", "-")


def create_app() -> FastAPI:
    cfg = get_settings()
    app = FastAPI(
        title=cfg.APP_NAME,
        description=(
            "ASCEN Engine — Multi-Model Intelligent AI Agent System backend API. "
            "Internal routing and failover are handled automatically by the Omni Router."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    # CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID", "X-Response-Time-Ms"],
    )

    # API Rate Limiting
    app.add_middleware(RateLimitMiddleware)

    # Global HTTP security headers & no-store cache protection for sensitive endpoints
    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), geolocation=()")
        path = request.url.path
        if (
            path.startswith("/api/v1/auth")
            or path.startswith("/api/v1/api-keys")
            or path.startswith("/api/v1/mcp")
        ):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # Outermost HTTP request/response logger (captures every API hit including 429, 4xx, 5xx)
    @app.middleware("http")
    async def request_logging_middleware(request: Request, call_next):
        req_id = _get_or_create_request_id(request)
        request.state.request_id = req_id
        cfg_now = get_settings()
        client_ip = request.client.host if request.client else "unknown"
        target = redact_url_for_log(request.url.path, request.url.query)
        method = request.method
        start = time.perf_counter()

        if cfg_now.LOG_HTTP_REQUESTS:
            logger.info("[API ->] req=%s %s %s client=%s", req_id, method, target, client_ip)

        try:
            response = await call_next(request)
        except Exception as exc:
            duration_ms = int((time.perf_counter() - start) * 1000)
            if cfg_now.LOG_HTTP_REQUESTS:
                logger.error(
                    "[API <-] req=%s %s %s status=500 duration=%dms error=%s",
                    req_id,
                    method,
                    target,
                    duration_ms,
                    type(exc).__name__,
                )
            raise

        duration_ms = int((time.perf_counter() - start) * 1000)
        response.headers.setdefault("X-Request-ID", req_id)
        response.headers.setdefault("X-Response-Time-Ms", str(duration_ms))

        if cfg_now.LOG_HTTP_REQUESTS:
            status_code = response.status_code
            content_length = response.headers.get("content-length", "-")
            log_fn = (
                logger.error
                if status_code >= 500
                else logger.warning
                if status_code >= 400
                else logger.info
            )
            log_fn(
                "[API <-] req=%s %s %s status=%d duration=%dms bytes=%s",
                req_id,
                method,
                target,
                status_code,
                duration_ms,
                content_length,
            )
        return response

    # Safe Exception Handlers (never leak secrets or raw tracebacks)
    @app.exception_handler(AscenException)
    async def ascen_exception_handler(request: Request, exc: AscenException):
        logger.warning(
            "Handled error [%s] req=%s %s %s: %s",
            exc.error_code,
            _request_id_from_state(request),
            request.method,
            redact_url_for_log(request.url.path),
            exc.internal_detail,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.error_code, "message": exc.message},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        safe_errors = [
            f"{'.'.join(str(p) for p in err.get('loc', ()))}:{err.get('type', 'invalid')}"
            for err in exc.errors()[:10]
        ]
        logger.warning(
            "[VALIDATION] req=%s %s %s errors=%s",
            _request_id_from_state(request),
            request.method,
            redact_url_for_log(request.url.path),
            ",".join(safe_errors) or "unknown",
        )
        return JSONResponse(
            status_code=422,
            content={
                "error": "validation_error",
                "message": "Please check your input and try again.",
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.error(
            "Unhandled error req=%s %s %s: %s",
            _request_id_from_state(request),
            request.method,
            redact_url_for_log(request.url.path),
            type(exc).__name__,
        )
        return JSONResponse(
            status_code=500,
            content={
                "error": "internal_error",
                "message": "Something went wrong on the server. Please try again.",
            },
        )

    # Root health convenience alias
    app.include_router(health.router)

    # Versioned API routes
    prefix = cfg.API_PREFIX
    app.include_router(health.router, prefix=prefix)
    app.include_router(auth.router, prefix=prefix)
    app.include_router(chat.router, prefix=prefix)
    app.include_router(code_execution_api.router, prefix=prefix)
    app.include_router(tasks.router, prefix=prefix)
    app.include_router(files.router, prefix=prefix)
    app.include_router(documents_api.router, prefix=prefix)
    app.include_router(data_api.router, prefix=prefix)
    app.include_router(multimodal.router, prefix=prefix)
    app.include_router(settings_api.router, prefix=prefix)
    app.include_router(api_keys.router, prefix=prefix)
    app.include_router(mcp_api.router, prefix=prefix)
    app.include_router(agent_api.router, prefix=prefix)
    app.include_router(workspace.router, prefix=prefix)

    # WebSocket route
    app.include_router(ws.router)

    return app


app = create_app()
