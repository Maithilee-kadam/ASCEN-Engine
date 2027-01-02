"""Backend Architecture & Reliability Design System.

Mirrors ``ui_design_system.py`` for generated backend services so every project
ships with deterministic dependency pins, crash-free module ordering, modern
framework APIs, and consistent frontend/backend auth contracts.
"""

from __future__ import annotations

from typing import Any


def build_backend_architecture_rules(
    backend: str,
    *,
    db_info: dict[str, Any],
    want_auth: bool = False,
) -> str:
    """Returns compact, high-signal prompt rules for generated backend services."""
    bkey = (backend or "").strip().lower()
    if bkey == "fastapi":
        db_pkgs = [] if db_info.get("db_key") == "mongodb" else ["sqlalchemy>=2.0,<3.0"]
        extra_drivers = [f"`{d}`" for d in (db_info.get("python_drivers") or [])]
        py_drv = ", ".join([*(f"`{p}`" for p in db_pkgs), *extra_drivers]) or "`sqlalchemy>=2.0,<3.0`"
        if want_auth:
            auth_rules = (
                "- **Auth & Password Hashing (Python 3.12 safe)**:\n"
                "  - Prefer `bcrypt==4.2.1` directly (`bcrypt.hashpw` / `bcrypt.checkpw`) with `python-jose[cryptography]==3.3.0`. "
                "NEVER emit unpinned `passlib[bcrypt]` + unpinned `bcrypt` (passlib 1.7.4 crashes with bcrypt 4.1+/5.x). "
                "If you must use `passlib`, ALWAYS pin BOTH `passlib[bcrypt]==1.7.4` AND `bcrypt==4.0.1`.\n"
                "  - Use a single JSON auth contract: `POST /api/auth/login` accepts a JSON Pydantic body `{ \"email\": ..., \"password\": ... }` "
                "and returns `{ \"access_token\": ..., \"token_type\": \"bearer\", \"user\": ... }` (avoid `OAuth2PasswordRequestForm` unless explicitly requested, "
                "to prevent `python-multipart` crashes and frontend/backend form-data mismatches).\n"
                "  - Complete auth lifecycle: include `POST /api/auth/register` (normalize email with `.strip().lower()`, handle duplicates cleanly with HTTP `400`/`409`), "
                "`POST /api/auth/login`, `GET /api/auth/me`, and `PUT /api/auth/me` (profile update) returning clean Pydantic schemas without password hashes.\n"
                "  - Safe JWT decoding: ALWAYS wrap `jwt.decode(...)` in `try/except` catching expired/invalid token exceptions (e.g. `JWTError` / `PyJWTError`) "
                "and return `None` so protected endpoints return HTTP `401 Unauthorized` (NEVER `500 Internal Server Error`).\n"
                "  - Put `get_db`, `oauth2_scheme` (or `HTTPBearer`), and `get_current_user` in `backend/app/dependencies.py` "
                "(or define `get_current_user` and `oauth2_scheme` ABOVE every route decorator/function that uses `Depends(...)`). "
                "NEVER reference `Depends(get_current_user)` before `def get_current_user` in the same file.\n"
                "  - Include `backend/app/services/auth_service.py`, `backend/app/dependencies.py`, and `backend/app/routers/auth.py`.\n"
            )
        else:
            auth_rules = "- Do NOT include `passlib` or `python-jose` (or `bcrypt`) unless authentication was requested.\n"

        return (
            f"- Use Python 3.12 + FastAPI + Pydantic v2 + Uvicorn + {py_drv} + Pytest + httpx.\n"
            f"- {db_info.get('env_rule', '')}\n"
            f"{auth_rules}"
            "- **Single-place router prefix rule (CRITICAL — prevents 404 double prefixes)**:\n"
            "  - Declare each `/api/...` prefix in **ONE place only**: either define `router = APIRouter(prefix=\"/api/auth\")` and mount with `app.include_router(auth.router)` (NO `prefix`), "
            "OR define `router = APIRouter()` (NO `prefix`) and mount with `app.include_router(auth.router, prefix=\"/api/auth\")`.\n"
            "  - NEVER repeat `/api` or `/api/{resource}` in both `app.include_router(..., prefix=...)` and `APIRouter(prefix=...)` or `@router.get(\"/api/...\")` "
            "(that creates broken routes like `/api/api/health` or `/api/auth/api/auth/register`).\n"
            "- **Complete real-world CRUD & error handling**:\n"
            "  - For every domain resource, implement `GET /api/{resource}` (with optional search/filter/pagination query params), "
            "`GET /api/{resource}/{id}`, `POST /api/{resource}`, `PUT` or `PATCH /api/{resource}/{id}`, and `DELETE /api/{resource}/{id}` "
            "(plus a summary/stats endpoint when a dashboard needs totals/breakdowns).\n"
            "  - Enforce ownership checks (`user_id == current_user.id`) on every user-owned read/update/delete when auth is enabled, "
            "validate inputs (e.g., positive amounts, non-empty strings), and return accurate HTTP status codes (`200`, `201`, `204`, `400`, `401`, `403`, `404`, `409`, `422`).\n"
            "  - Register global exception handlers so unexpected errors return JSON instead of unhandled crashes.\n"
            "- **Strict Pydantic v2 rules**:\n"
            "  - Use `model_config = ConfigDict(from_attributes=True)` instead of `class Config: orm_mode = True`.\n"
            "  - Use `.model_dump()` instead of `.dict()` and `.model_validate()` instead of `.from_orm()`.\n"
            "  - NEVER name a Pydantic field `schema`, `schema_json`, `json`, `dict`, `construct`, `copy`, or `parse_obj` (shadows `BaseModel` attributes) — use names like `form_schema` or `config_data`.\n"
            "  - If using `EmailStr`, ALWAYS include `email-validator` (or `pydantic[email]`) in `backend/requirements.txt`.\n"
            "- **Strict SQLAlchemy 2.0 & Python 3.12 rules**:\n"
            "  - Define `class Base(DeclarativeBase): pass` from `sqlalchemy.orm` instead of deprecated `sqlalchemy.ext.declarative.declarative_base()`.\n"
            "  - Use `datetime.now(timezone.utc)` instead of deprecated `datetime.utcnow()`.\n"
            "  - Always define helpers, constants, and FastAPI dependencies BEFORE any route function or decorator references them.\n"
            "- **Dependencies & imports**:\n"
            "  - If using `OAuth2PasswordRequestForm`, `Form(...)`, `File(...)`, or `UploadFile`, ALWAYS include `python-multipart` in `backend/requirements.txt`.\n"
            "  - Import all internal backend modules relative to `backend/` (e.g., `from app.database import ...`, `from app.routers import ...`) — NEVER use `from backend.app...`, because uvicorn runs with working directory `backend/`.\n"
            "  - Pin `fastapi>=0.111,<1.0`, `uvicorn[standard]>=0.29,<1.0`, `pydantic>=2.7,<3.0`, `sqlalchemy>=2.0,<3.0` (and `bcrypt==4.0.1` if `passlib` is used).\n"
            "- **Required modular layout**: `backend/requirements.txt`, `backend/.env.example`, `app/config.py`, `app/database.py`, `app/models/`, `app/schemas/`, `app/dependencies.py` (when auth/shared deps exist), `app/services/`, `app/routers/health.py` (`GET /api/health`), domain routers, `app/main.py` (creating tables on startup and configuring CORS for `http://localhost:5173`), and `backend/tests/test_api.py`.\n"
        )

    if bkey == "express":
        drv_str = (
            ", ".join(f"`{d}`" for d in (db_info.get("node_drivers") or []))
            if db_info.get("node_drivers")
            else "configured database driver"
        )
        auth_rules = (
            "- Authentication requested: include `bcryptjs`, `jsonwebtoken`, `backend/src/middleware/auth.js`, "
            "and JSON `POST /api/auth/register` + `POST /api/auth/login` returning `{ token, user }`.\n"
            if want_auth
            else "- Do NOT include `bcryptjs` or `jsonwebtoken` unless authentication was requested.\n"
        )
        return (
            f"- Use Node.js + Express with `backend/package.json`, `cors`, `dotenv`, {drv_str}, input validation, "
            "`routes/health.js` (`GET /api/health`), domain routes, controllers, models, `middleware/errorHandler.js`, "
            "`backend/.env.example`, and `backend/tests/api.test.js`.\n"
            "- Use async/await with try/catch forwarding errors to `next(err)` so unhandled rejections never crash the server.\n"
            "- Define each `/api/...` route prefix in one place only (either in `app.use('/api/items', itemsRouter)` with `'/'` inside the router, never repeating `/api/items`).\n"
            "- Implement complete CRUD (`GET` list with filters, `GET /:id`, `POST`, `PUT`/`PATCH /:id`, `DELETE /:id`) with ownership checks when auth is enabled and accurate HTTP status codes (`400/401/403/404/409`).\n"
            "- Define middleware and helper functions before registering routes that use them.\n"
            f"- {db_info.get('env_rule', '')}\n"
            f"{auth_rules}"
        )

    if bkey == "django":
        return (
            "- Use Python Django + Django REST Framework + `django-cors-headers` with `manage.py`, settings, "
            "models, serializers, views/viewsets, urls (including `GET /api/health`), and tests.\n"
            "- Use `datetime.now(timezone.utc)` (or `django.utils.timezone.now()`) and pin compatible versions in `requirements.txt`.\n"
        )

    if bkey == "flask":
        return (
            "- Use Python Flask + `flask-cors` + SQLAlchemy 2.0 with app factory, Blueprints (including `GET /api/health`), "
            "models, services, `run.py`, and pytest tests.\n"
            "- Use `from sqlalchemy.orm import DeclarativeBase` and `datetime.now(timezone.utc)`; "
            "pin `bcrypt==4.0.1` if `passlib` is used (or use `bcrypt` directly).\n"
        )

    return ""
