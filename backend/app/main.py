from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.api import (
    agent as agent_api,
    api_keys,
    auth,
    chat,
    data as data_api,
    documents as documents_api,
    files,
    health,
    multimodal,
    projects,
    settings as settings_api,
    tasks,
    workspace,
    ws,
)
from app.core.config import get_settings
from app.core.exceptions import AscenException
from app.core.logging import logger, setup_logging
from app.core.rate_limit import RateLimitMiddleware
from app.agent.task_failover import recover_unfinished_tasks
from app.database.seed import seed_model_configurations, seed_provider_configs
from app.database.session import SessionLocal, init_db
from app.sandbox.service_manager import service_manager
from app.security.api_keys import refresh_dynamic_key_cache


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
    db_down = SessionLocal()
    try:
        await service_manager.shutdown_cleanup(db_down)
    except Exception as exc:
        logger.warning(f"Graceful service shutdown cleanup error: {type(exc).__name__}")
    finally:
        db_down.close()
    logger.info("ASCEN Engine backend shutting down.")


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
        allow_headers=["Authorization", "Content-Type"],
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
        if path.startswith("/api/v1/auth") or path.startswith("/api/v1/api-keys"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # Safe Exception Handlers (never leak secrets or raw tracebacks)
    @app.exception_handler(AscenException)
    async def ascen_exception_handler(request: Request, exc: AscenException):
        logger.warning(f"Handled error [{exc.error_code}] on {request.url.path}: {exc.internal_detail}")
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.error_code, "message": exc.message},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "error": "validation_error",
                "message": "Please check your input and try again.",
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.error(f"Unhandled error on {request.url.path}: {type(exc).__name__}")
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
    app.include_router(projects.router, prefix=prefix)
    app.include_router(tasks.router, prefix=prefix)
    app.include_router(files.router, prefix=prefix)
    app.include_router(documents_api.router, prefix=prefix)
    app.include_router(data_api.router, prefix=prefix)
    app.include_router(multimodal.router, prefix=prefix)
    app.include_router(settings_api.router, prefix=prefix)
    app.include_router(api_keys.router, prefix=prefix)
    app.include_router(agent_api.router, prefix=prefix)
    app.include_router(workspace.router, prefix=prefix)

    # WebSocket route
    app.include_router(ws.router)

    return app


app = create_app()
