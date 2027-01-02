"""Regression tests for permanent backend generation & verification safeguards."""

import asyncio
import sys

import pytest

from app.agent.backend_design_system import build_backend_architecture_rules
from app.agent.project_builder import get_stack_rules
from app.sandbox.docker_runner import create_subprocess_compat, run_process_bounded
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_PASSED,
    JavaScriptNodeAdapter,
    PythonAdapter,
    _discover_api_endpoints,
    _find_css_syntax_issues,
    _find_fastapi_double_prefixes,
    _find_frontend_contract_issues,
    _find_python_framework_compat_issues,
    _find_python_undefined_names,
    detect_project_profile,
    ensure_fastapi_single_prefix,
    ensure_js_service_export_aliases,
    ensure_python_declared_extras,
    ensure_vite_proxy_env_target,
    smoke_test_fastapi_app,
)


def test_fastapi_backend_rules_enforce_safe_auth_and_pydantic_v2():
    rules = get_stack_rules(
        {
            "backend": "fastapi",
            "frontend": "react-vite",
            "databases": ["sqlite"],
            "auth_required": True,
        },
        "backend",
        goal="Build a habit tracker with login and signup",
    )
    assert "bcrypt==4.2.1" in rules
    assert "bcrypt==4.0.1" in rules
    assert "app/dependencies.py" in rules
    assert "ConfigDict(from_attributes=True)" in rules
    assert "model_dump()" in rules
    assert "DeclarativeBase" in rules
    assert "datetime.now(timezone.utc)" in rules
    assert "schema_json" in rules
    assert "Single-place router prefix rule" in rules
    assert "PUT /api/auth/me" in rules
    assert "NEVER `500 Internal Server Error`" in rules
    assert "GET /api/{resource}/{id}" in rules


def test_express_backend_rules_use_backend_design_system():
    rules = build_backend_architecture_rules(
        "express",
        db_info={"node_drivers": ["pg"], "env_rule": "Use DATABASE_URL."},
        want_auth=True,
    )
    assert "bcryptjs" in rules
    assert "middleware/auth.js" in rules
    assert "next(err)" in rules
    assert "one place only" in rules


def test_fastapi_double_prefix_detection_and_endpoint_discovery():
    bad_files = {
        "backend/requirements.txt": "fastapi>=0.111\nuvicorn\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from app.routers import health, auth, items\n"
            "app = FastAPI()\n"
            "app.include_router(health.router, prefix='/api')\n"
            "app.include_router(auth.router, prefix='/api/auth')\n"
            "app.include_router(items.router, prefix='/api/expenses')\n"
        ),
        "backend/app/routers/health.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter()\n"
            "@router.get('/api/health')\n"
            "def health(): return {'status': 'ok'}\n"
        ),
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/api/auth')\n"
            "@router.post('/register', status_code=201)\n"
            "def register(): return {}\n"
            "@router.post('/login')\n"
            "def login(): return {}\n"
        ),
        "backend/app/routers/items.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/api/expenses')\n"
            "@router.get('')\n"
            "def list_items(): return []\n"
            "@router.put('/{expense_id}')\n"
            "def update_item(expense_id: int): return {}\n"
        ),
    }
    issues = _find_fastapi_double_prefixes(bad_files)
    assert any("/api/api/health" in i for i in issues), issues
    assert any("/api/auth/api/auth/register" in i for i in issues), issues
    assert any("/api/expenses/api/expenses" in i for i in issues), issues

    eps = _discover_api_endpoints(bad_files, "fastapi")
    paths = {(e["method"], e["path"]) for e in eps}
    assert ("GET", "/api/api/health") in paths
    assert ("POST", "/api/auth/api/auth/register") in paths
    assert ("PUT", "/api/expenses/api/expenses/{expense_id}") in paths

    adapter = PythonAdapter()
    bad_checks = adapter.static_checks(bad_files, detect_project_profile(bad_files))
    prefix_chk = next(c for c in bad_checks if c["name"] == "fastapi_route_prefixes")
    assert prefix_chk["status"] == STATUS_FAILED
    assert prefix_chk["required"] is True

    # Clean version: prefix declared in main.py only
    clean_files = dict(bad_files)
    clean_files["backend/app/routers/health.py"] = (
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/health')\n"
        "def health(): return {'status': 'ok'}\n"
    )
    clean_files["backend/app/routers/auth.py"] = (
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.post('/register', status_code=201)\n"
        "def register(): return {}\n"
        "@router.post('/login')\n"
        "def login(): return {}\n"
    )
    clean_files["backend/app/routers/items.py"] = (
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('')\n"
        "def list_items(): return []\n"
        "@router.put('/{expense_id}')\n"
        "def update_item(expense_id: int): return {}\n"
    )
    assert _find_fastapi_double_prefixes(clean_files) == []
    clean_checks = adapter.static_checks(clean_files, detect_project_profile(clean_files))
    clean_chk = next(c for c in clean_checks if c["name"] == "fastapi_route_prefixes")
    assert clean_chk["status"] == STATUS_PASSED


def test_smoke_test_fastapi_app_detects_double_prefix_and_verifies_crud():
    import json as _json
    import httpx

    # 1. OpenAPI with doubled prefixes must fail
    bad_oa = {
        "paths": {
            "/api/api/health": {"get": {}},
            "/api/auth/api/auth/register": {"post": {}},
        },
        "components": {"schemas": {}},
    }

    def bad_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=bad_oa)
        return httpx.Response(404, json={"detail": "Not Found"})

    with httpx.Client(transport=httpx.MockTransport(bad_handler), base_url="http://test") as c:
        res = smoke_test_fastapi_app("http://test", client=c)
    assert res["passed"] is False
    assert "/api/auth/api/auth/register" in res["double_prefix_paths"]

    # 2. Healthy full auth + CRUD API passes
    good_oa = {
        "paths": {
            "/api/health": {"get": {}},
            "/api/auth/register": {
                "post": {
                    "requestBody": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/UserCreate"}}}
                    }
                }
            },
            "/api/auth/login": {
                "post": {
                    "requestBody": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/UserLogin"}}}
                    }
                }
            },
            "/api/auth/me": {"get": {}},
            "/api/expenses": {
                "get": {},
                "post": {
                    "requestBody": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ExpenseCreate"}}}
                    }
                },
            },
            "/api/expenses/{expense_id}": {
                "put": {
                    "requestBody": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ExpenseCreate"}}}
                    }
                },
                "delete": {},
            },
        },
        "components": {
            "schemas": {
                "UserCreate": {
                    "type": "object",
                    "required": ["full_name", "email", "password"],
                    "properties": {
                        "full_name": {"type": "string"},
                        "email": {"type": "string"},
                        "password": {"type": "string"},
                    },
                },
                "UserLogin": {
                    "type": "object",
                    "required": ["email", "password"],
                    "properties": {
                        "email": {"type": "string"},
                        "password": {"type": "string"},
                    },
                },
                "ExpenseCreate": {
                    "type": "object",
                    "required": ["title", "amount"],
                    "properties": {
                        "title": {"type": "string"},
                        "amount": {"type": "number"},
                    },
                },
            }
        },
    }
    store: dict[int, dict] = {}
    users: dict[str, str] = {}

    def good_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        m = request.method
        auth = request.headers.get("authorization", "")
        if p == "/openapi.json":
            return httpx.Response(200, json=good_oa)
        if p == "/api/health" and m == "GET":
            return httpx.Response(200, json={"status": "ok"})
        if p == "/api/auth/register" and m == "POST":
            body = _json.loads(request.content)
            users[body["email"]] = body["password"]
            return httpx.Response(201, json={"access_token": "tok-123", "token_type": "bearer"})
        if p == "/api/auth/login" and m == "POST":
            body = _json.loads(request.content)
            if users.get(body["email"]) == body["password"]:
                return httpx.Response(200, json={"access_token": "tok-123", "token_type": "bearer"})
            return httpx.Response(401, json={"detail": "bad creds"})
        if p == "/api/auth/me" and m == "GET":
            if auth == "Bearer tok-123":
                return httpx.Response(200, json={"id": 1})
            return httpx.Response(401, json={"detail": "unauthorized"})
        if p == "/api/expenses" and m == "POST":
            if auth != "Bearer tok-123":
                return httpx.Response(401)
            body = _json.loads(request.content)
            item = {"id": 42, **body}
            store[42] = item
            return httpx.Response(201, json=item)
        if p == "/api/expenses" and m == "GET":
            if auth != "Bearer tok-123":
                return httpx.Response(401)
            return httpx.Response(200, json=list(store.values()))
        if p == "/api/expenses/42" and m == "PUT":
            if auth != "Bearer tok-123":
                return httpx.Response(401)
            store[42] = {"id": 42, **_json.loads(request.content)}
            return httpx.Response(200, json=store[42])
        if p == "/api/expenses/42" and m == "DELETE":
            if auth != "Bearer tok-123":
                return httpx.Response(401)
            store.pop(42, None)
            return httpx.Response(204)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(good_handler), base_url="http://test") as c:
        ok_res = smoke_test_fastapi_app("http://test", client=c)
    assert ok_res["passed"] is True, ok_res["failed"]
    check_names = {chk["name"] for chk in ok_res["checks"]}
    assert {
        "openapi_reachable",
        "openapi_no_double_prefixes",
        "health_check",
        "auth_register",
        "auth_login",
        "auth_me_valid_token",
        "auth_me_invalid_token",
        "crud_create",
        "crud_list",
        "crud_update",
        "crud_delete",
    }.issubset(check_names)

    # 3. Invalid JWT returning 500 must fail smoke test
    def bad_jwt_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/me" and request.headers.get("authorization") != "Bearer tok-123":
            return httpx.Response(500, text="Internal Server Error")
        return good_handler(request)

    with httpx.Client(transport=httpx.MockTransport(bad_jwt_handler), base_url="http://test") as c:
        jwt_res = smoke_test_fastapi_app("http://test", client=c)
    assert jwt_res["passed"] is False
    assert any(f["name"] == "auth_me_invalid_token" for f in jwt_res["failed"])


def test_frontend_contract_css_and_nav_checks_catch_real_bugs():
    from app.agent.project_builder import validate_frontend_runtime_and_styling
    from app.agent.ui_design_system import inject_ui_starter_files

    bad_fe = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/main.jsx": "import './index.css';\n",
        "frontend/src/index.css": ".hero-section { padding: 1rem; }\n.gs-error-text { font-size: 0.8, color: red; }\n",
        "frontend/src/services/api.js": (
            "export const authService = {\n"
            "  async register(fullName, email, password) {\n"
            "    return localStorage.getItem('access_token');\n"
            "  },\n"
            "  async login(email, password) { return null; },\n"
            "};\n"
        ),
        "frontend/src/contexts/AppContext.jsx": (
            "import React, { createContext, useContext } from 'react';\n"
            "const AppContext = createContext(null);\n"
            "export const AppProvider = ({ children }) => {\n"
            "  localStorage.setItem('token', 'abc');\n"
            "  const login = () => {}; const logout = () => {};\n"
            "  return <AppContext.Provider value={{ user: null, login, logout }}>{children}</AppContext.Provider>;\n"
            "};\n"
            "export const useApp = () => useContext(AppContext);\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import { useApp } from './contexts/AppContext';\n"
            "export default function App() {\n"
            "  const { user, token } = useApp();\n"
            "  return <div>{/* <Link> fake */}<a href='#'>&lt;Link&gt; Home</a></div>;\n"
            "}\n"
        ),
        "frontend/src/pages/RegisterPage.jsx": (
            "import { authService } from '../services/api';\n"
            "export default function RegisterPage() {\n"
            "  const go = () => authService.register(formData);\n"
            "  return <form onSubmit={go} className='hidden'><input /></form>;\n"
            "}\n"
        ),
        "frontend/src/pages/LoginPage.jsx": "export default function LoginPage() { return <div />; }\n",
        "frontend/src/pages/HomePage.jsx": "export default function HomePage() { return <div />; }\n",
    }

    fe_issues = _find_frontend_contract_issues(bad_fe)
    assert any("localStorage auth token keys" in i for i in fe_issues), fe_issues
    assert any("omits 'token'" in i for i in fe_issues), fe_issues
    assert any("authService.register" in i for i in fe_issues), fe_issues
    assert any("hidden <form" in i for i in fe_issues), fe_issues
    assert any("&lt;Link&gt;" in i for i in fe_issues), fe_issues

    css_issues = _find_css_syntax_issues(bad_fe)
    assert any("font-size: 0.8," in i for i in css_issues), css_issues

    js_checks = JavaScriptNodeAdapter().static_checks(bad_fe, detect_project_profile(bad_fe))
    assert any(c["name"] == "frontend_contract_integrity" and c["status"] == STATUS_FAILED for c in js_checks)
    assert any(c["name"] == "css_syntax" and c["status"] == STATUS_FAILED for c in js_checks)

    nav_res = validate_frontend_runtime_and_styling(bad_fe, requested_pages=["home", "login", "register"])
    nav_checks = {c["check"]: c["status"] for c in nav_res["results"]}
    assert nav_checks.get("navigation_no_escaped_tags") == "FAIL"
    assert nav_checks.get("navigation_present") == "FAIL"

    # Single-stack React project gets UI enhancement rules
    single_rules = get_stack_rules({"frontend": "react-vite"}, "project", goal="Build a React portfolio")
    assert "React Bits-style polish" in single_rules

    # .gs-* CSS rules are injected even when .hero-section already exists
    injected = inject_ui_starter_files(
        {
            "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
            "frontend/src/main.jsx": "import './index.css';\n",
            "frontend/src/index.css": ".hero-section { padding: 2rem; }\n",
        },
        "Build a React dashboard",
        {"frontend": "react-vite"},
    )
    assert ".gs-button {" in injected["frontend/src/index.css"]
    assert ".gs-error-text {" in injected["frontend/src/index.css"]


def test_deterministic_autofixers_fix_tailwind_import_prefixes_aliases_and_quality_header():
    from app.agent.project_builder import detect_project_stack, extract_structured_requirements
    from app.agent.ui_design_system import inject_ui_starter_files

    # 1. @import "tailwindcss/..." stays valid (no @tailwind prepended above it)
    tw_import_only = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/main.jsx": "import './index.css';\n",
        "frontend/src/index.css": '@import "tailwindcss/base";\n@import "tailwindcss/components";\n@import "tailwindcss/utilities";\n',
    }
    out_tw = inject_ui_starter_files(tw_import_only, "Build a React app", {"frontend": "react-vite"})
    assert "@tailwind base;" not in out_tw["frontend/src/index.css"]
    assert out_tw["frontend/src/index.css"].lstrip().startswith('@import "tailwindcss/base";')

    # If both @tailwind and @import "tailwindcss/..." exist, redundant @import lines are removed
    tw_both = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/main.jsx": "import './index.css';\n",
        "frontend/src/index.css": '@tailwind base;\n@tailwind components;\n@tailwind utilities;\n\n@import "tailwindcss/base";\n@import "tailwindcss/utilities";\n',
    }
    out_both = inject_ui_starter_files(tw_both, "Build a React app", {"frontend": "react-vite"})
    assert '@import "tailwindcss/' not in out_both["frontend/src/index.css"]
    assert "@tailwind base;" in out_both["frontend/src/index.css"]

    # 2. ensure_fastapi_single_prefix fixes /api/auth/api/auth, /api/tasks/tasks, and /api/api/health
    broken_fa = {
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from app.routers import health, auth, task\n"
            "app = FastAPI()\n"
            "app.include_router(health.router, prefix='/api')\n"
            "app.include_router(auth.router, prefix='/api/auth')\n"
            "app.include_router(task.router, prefix='/api/tasks')\n"
        ),
        "backend/app/routers/health.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(tags=['health'])\n"
            "@router.get('/api/health')\n"
            "def health(): return {'status': 'ok'}\n"
        ),
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/api/auth', tags=['auth'])\n"
            "@router.post('/register')\n"
            "def register(): return {}\n"
        ),
        "backend/app/routers/task.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/tasks', tags=['tasks'])\n"
            "@router.get('')\n"
            "def list_tasks(): return []\n"
        ),
    }
    assert any("/api/tasks/tasks" in i for i in _find_fastapi_double_prefixes(broken_fa))
    fixed_fa, fa_changed = ensure_fastapi_single_prefix(broken_fa)
    assert set(fa_changed) == {
        "backend/app/routers/health.py",
        "backend/app/routers/auth.py",
        "backend/app/routers/task.py",
    }
    assert _find_fastapi_double_prefixes(fixed_fa) == []
    eps = {(e["method"], e["path"]) for e in _discover_api_endpoints(fixed_fa, "fastapi")}
    assert ("GET", "/api/health") in eps
    assert ("POST", "/api/auth/register") in eps
    assert ("GET", "/api/tasks") in eps

    # 3. ensure_js_service_export_aliases aliases authService->authAPI and taskService->taskAPI
    broken_js = {
        "frontend/src/services/api.js": (
            "export const authAPI = { login: () => {} };\n"
            "export const taskAPI = { getTasks: () => {} };\n"
            "export default {};\n"
        ),
        "frontend/src/contexts/AppContext.jsx": "import { authService } from '../services/api';\n",
        "frontend/src/pages/HomePage.jsx": "import { taskService } from '../services/api';\n",
    }
    fixed_js, js_changed = ensure_js_service_export_aliases(broken_js)
    assert js_changed == ["frontend/src/services/api.js"]
    assert "export const authService = authAPI;" in fixed_js["frontend/src/services/api.js"]
    assert "export const taskService = taskAPI;" in fixed_js["frontend/src/services/api.js"]

    # 4. Prompt headers like 'Backend quality:' / 'UI quality:' are NOT extracted as modules
    goal = (
        "Build a Task Manager using React, Vite, FastAPI, and SQLite.\n"
        "Features:\n"
        "- Tasks CRUD\n"
        "- Backend quality: Single-place router prefixes and safe JWT.\n"
        "- UI quality: Consistent light theme.\n"
    )
    reqs = extract_structured_requirements(goal, detect_project_stack(goal))
    mod_tokens = {m.token for m in (reqs.modules or [])}
    assert "quality" not in mod_tokens, mod_tokens


def test_vite_proxy_insertion_api_baseurl_env_and_oauth_form_login_check():
    files = {
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter, Depends\n"
            "from fastapi.security import OAuth2PasswordRequestForm\n"
            "router = APIRouter()\n"
            "@router.post('/login')\n"
            "def login(form_data: OAuth2PasswordRequestForm = Depends()):\n"
            "    return {'access_token': 'x'}\n"
        ),
        "frontend/vite.config.js": (
            "import { defineConfig } from 'vite'\n"
            "import react from '@vitejs/plugin-react'\n"
            "export default defineConfig({\n"
            "  plugins: [react()],\n"
            "  server: {\n"
            "    port: 3000,\n"
            "    host: true\n"
            "  }\n"
            "})\n"
        ),
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: '/api' });\n"
            "export const authService = { login: (d) => api.post('/auth/login', d) };\n"
        ),
    }

    fixed, changed = ensure_vite_proxy_env_target(files)
    assert "frontend/vite.config.js" in changed
    assert "frontend/src/services/api.js" in changed
    assert "proxy:" in fixed["frontend/vite.config.js"]
    assert "VITE_API_PROXY_TARGET" in fixed["frontend/vite.config.js"]
    assert "host: true," in fixed["frontend/vite.config.js"]
    assert "import.meta.env.VITE_API_URL" in fixed["frontend/src/services/api.js"]

    # Idempotent when run a second time
    fixed2, changed2 = ensure_vite_proxy_env_target(fixed)
    assert changed2 == []
    assert fixed2 == fixed

    # Detects OAuth2PasswordRequestForm vs JSON frontend login
    issues = _find_frontend_contract_issues(files)
    assert any("OAuth2PasswordRequestForm" in i for i in issues), issues


def test_empty_axios_baseurl_and_delete_returning_none_check():
    files = {
        "backend/app/services/domain_service.py": (
            "def delete_book(db, book_id, user_id):\n"
            "    db.delete(book_id)\n"
            "    db.commit()\n"
        ),
        "backend/app/routers/book.py": (
            "def remove_book(book_id, db, current_user):\n"
            "    success = delete_book(db=db, book_id=book_id, user_id=current_user.id)\n"
            "    if not success:\n"
            "        raise ValueError('not found')\n"
        ),
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: '' });\n"
            "export const authService = { register: (d) => api.post('/api/auth/register', d) };\n"
        ),
    }

    fixed, changed = ensure_vite_proxy_env_target(files)
    assert changed == ["frontend/src/services/api.js"]
    assert "baseURL: import.meta.env.VITE_API_URL || ''" in fixed["frontend/src/services/api.js"]

    compat_issues = _find_python_framework_compat_issues(files)
    assert any("delete_book" in i and "returns None" in i for i in compat_issues), compat_issues

    # Returning True resolves the check
    ok_files = dict(files)
    ok_files["backend/app/services/domain_service.py"] = (
        "def delete_book(db, book_id, user_id):\n"
        "    db.delete(book_id)\n"
        "    db.commit()\n"
        "    return True\n"
    )
    assert not any("delete_book" in i for i in _find_python_framework_compat_issues(ok_files))


def test_ensure_missing_node_deps_install_and_rules_stopword(tmp_path):
    from app.agent.project_builder import detect_project_stack, extract_structured_requirements
    from app.sandbox.service_manager import _ensure_missing_node_deps_install

    fe = tmp_path / "frontend"
    nm = fe / "node_modules"
    (nm / "react").mkdir(parents=True)
    (nm / "@vitejs" / "plugin-react").mkdir(parents=True)
    (fe / "package.json").write_text(
        '{"dependencies":{"react":"^18.2.0","lucide-react":"^0.475.0"},'
        '"devDependencies":{"@vitejs/plugin-react":"^4.2.1"}}',
        encoding="utf-8",
    )

    # Missing lucide-react triggers npm install
    cmd = _ensure_missing_node_deps_install("npm run dev -- --host 0.0.0.0", tmp_path, "frontend")
    assert cmd == "npm install --no-audit --no-fund && npm run dev -- --host 0.0.0.0"

    # Existing npm install command is NOT doubled
    cmd_already = _ensure_missing_node_deps_install("npm install && npm run dev", tmp_path, "frontend")
    assert cmd_already == "npm install && npm run dev"

    # Once lucide-react exists, command stays fast and unchanged
    (nm / "lucide-react").mkdir(parents=True)
    assert _ensure_missing_node_deps_install("npm run dev -- --host 0.0.0.0", tmp_path, "frontend") == "npm run dev -- --host 0.0.0.0"

    # 'Backend rules:' / 'UI rules:' do not extract a bogus 'rules' module
    goal = (
        "Build a Habit Tracker using React, Vite, FastAPI, and SQLite.\n"
        "- Habits CRUD\n"
        "- Backend rules: Single-place prefixes.\n"
        "- UI rules: Clean light theme.\n"
    )
    reqs = extract_structured_requirements(goal, detect_project_stack(goal))
    tokens = {m.token for m in (reqs.modules or [])}
    assert "rule" not in tokens and "rules" not in tokens, tokens


def test_build_sibling_preview_env_sets_vite_api_proxy_target():
    from types import SimpleNamespace
    from app.sandbox.service_manager import _build_sibling_preview_env

    be_sib = SimpleNamespace(
        service_name="backend",
        runtime="python",
        host_port=55980,
        container_port=8000,
        container_name="ascen-svc-11c5b3ab-9cd-080ffd",
        allow_inter_service_network=True,
    )

    class _FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return [be_sib]

    class _FakeDB:
        def query(self, _model):
            return _FakeQuery()

    env = _build_sibling_preview_env(
        _FakeDB(),
        workspace_id="ws-1",
        current_service_id="fe-1",
        current_service_name="frontend",
        current_runtime="node",
        base_env={"VITE_API_URL": "http://127.0.0.1:55980"},
    )
    assert env["VITE_API_URL"] == "http://127.0.0.1:55980"
    assert env["VITE_API_PROXY_TARGET"] == "http://backend:8000"

    # Without inter-service network alias, falls back to container name
    be_sib.allow_inter_service_network = False
    env2 = _build_sibling_preview_env(
        _FakeDB(),
        workspace_id="ws-1",
        current_service_id="fe-1",
        current_service_name="frontend",
        current_runtime="node",
        base_env={},
    )
    assert env2["VITE_API_PROXY_TARGET"] == "http://ascen-svc-11c5b3ab-9cd-080ffd:8000"


def test_definition_order_name_error_detected_before_runtime():
    files = {
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter, Depends\n"
            "router = APIRouter()\n\n"
            "@router.get('/me')\n"
            "def me(user = Depends(get_current_user)):\n"
            "    return user\n\n"
            "async def get_current_user():\n"
            "    return {'id': 1}\n"
        ),
    }
    issues = _find_python_undefined_names(files)
    assert any("get_current_user" in msg and "used before definition" in msg for msg in issues), issues


def test_definition_order_clean_when_defined_above_route():
    files = {
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter, Depends\n"
            "router = APIRouter()\n\n"
            "async def get_current_user():\n"
            "    return {'id': 1}\n\n"
            "@router.get('/me')\n"
            "def me(user = Depends(get_current_user)):\n"
            "    return user\n"
        ),
    }
    issues = _find_python_undefined_names(files)
    assert issues == [], issues


def test_ensure_python_declared_extras_pins_bcrypt_for_passlib():
    files = {
        "backend/requirements.txt": "fastapi==0.111.0\npasslib[bcrypt]==1.7.4\nbcrypt\n",
        "backend/app/main.py": "from fastapi import FastAPI, Form\napp = FastAPI()\n@app.post('/f')\ndef f(x: str = Form(...)): return x\n",
    }
    updated, added = ensure_python_declared_extras(files)
    assert "bcrypt==4.0.1" in updated["backend/requirements.txt"]
    assert "python-multipart" in updated["backend/requirements.txt"]
    assert "backend/requirements.txt:bcrypt==4.0.1" in added
    assert "backend/requirements.txt:python-multipart" in added

    # Already compatible pin stays untouched
    ok_files = {
        "backend/requirements.txt": "passlib[bcrypt]==1.7.4\nbcrypt==4.0.1\n",
        "backend/app/main.py": "x = 1\n",
    }
    updated2, added2 = ensure_python_declared_extras(ok_files)
    assert updated2["backend/requirements.txt"] == ok_files["backend/requirements.txt"]
    assert added2 == []


def test_python_framework_compat_catches_pydantic_v1_shadowing_and_unpinned_passlib():
    files = {
        "backend/requirements.txt": "pydantic==2.7.1\npasslib[bcrypt]==1.7.4\n",
        "backend/app/schemas.py": (
            "from pydantic import BaseModel\n\n"
            "class FormBase(BaseModel):\n"
            "    schema_json: str\n"
            "    class Config:\n"
            "        orm_mode = True\n\n"
            "def convert(obj):\n"
            "    return FormBase.from_orm(obj)\n"
        ),
    }
    issues = _find_python_framework_compat_issues(files)
    assert any("bcrypt==4.0.1" in i for i in issues), issues
    assert any("schema_json" in i for i in issues), issues
    assert any("orm_mode" in i for i in issues), issues
    assert any("from_orm" in i for i in issues), issues


@pytest.mark.skipif(sys.platform != "win32", reason="Windows SelectorEventLoop test")
def test_create_subprocess_compat_on_windows_selector_event_loop():
    async def _run():
        proc = await create_subprocess_compat(
            sys.executable,
            "-c",
            "print('compat-ok')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, _ = await run_process_bounded(proc, timeout_seconds=5)
        assert proc.returncode == 0
        assert out_b.decode("utf-8").strip() == "compat-ok"

    loop = asyncio.SelectorEventLoop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_run())
    finally:
        loop.close()


def test_build_sibling_preview_env_wires_pending_backend_before_frontend_starts():
    from types import SimpleNamespace
    from app.sandbox.service_manager import _build_sibling_preview_env

    be_pending = SimpleNamespace(
        service_name="backend",
        runtime="python",
        status="awaiting_approval",
        host_port=None,
        container_port=8000,
        container_name=None,
        allow_inter_service_network=True,
    )

    class _FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return [be_pending]

    class _FakeDB:
        def query(self, _model):
            return _FakeQuery()

    env = _build_sibling_preview_env(
        _FakeDB(),
        workspace_id="ws-1",
        current_service_id="fe-1",
        current_service_name="frontend",
        current_runtime="node",
        base_env={},
    )
    assert env["VITE_API_PROXY_TARGET"] == "http://backend:8000"
    assert "VITE_API_URL" not in env


def test_frontend_contract_catches_double_data_unwrap_and_wrapped_scalar_and_creds_login():
    from app.sandbox.universal_verifier import _find_frontend_contract_issues

    files = {
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: '' });\n"
            "export const vegetableService = {\n"
            "  async getAll(search = '') {\n"
            "    const response = await api.get('/api/vegetables', { params: search ? { search } : {} });\n"
            "    return response.data;\n"
            "  },\n"
            "};\n"
            "export const cartService = {\n"
            "  async updateQuantity(id, quantity) {\n"
            "    const response = await api.put(`/api/cart/${id}`, { quantity });\n"
            "    return response.data;\n"
            "  },\n"
            "};\n"
        ),
        "frontend/src/contexts/AppContext.jsx": (
            "import { createContext, useContext } from 'react';\n"
            "import { cartService } from '../services/api';\n"
            "export const AppContext = createContext(null);\n"
            "export const AppProvider = ({ children }) => {\n"
            "  const login = async (credentials) => credentials;\n"
            "  const updateCart = async (id, quantity) => {\n"
            "    await cartService.updateQuantity(id, { quantity });\n"
            "  };\n"
            "  return <AppContext.Provider value={{ login, updateCart }}>{children}</AppContext.Provider>;\n"
            "};\n"
            "export const useAppContext = () => useContext(AppContext);\n"
        ),
        "frontend/src/pages/HomePage.jsx": (
            "import { vegetableService } from '../services/api';\n"
            "export default function HomePage() {\n"
            "  async function load() {\n"
            "    const res = await vegetableService.getAll();\n"
            "    return res.data;\n"
            "  }\n"
            "  return load;\n"
            "}\n"
        ),
        "frontend/src/pages/LoginPage.jsx": (
            "import { useAppContext } from '../contexts/AppContext';\n"
            "export default function LoginPage() {\n"
            "  const { login } = useAppContext();\n"
            "  return () => login('a@b.com', 'secret');\n"
            "}\n"
        ),
    }
    issues = _find_frontend_contract_issues(files)
    assert any("double unwrapping" in i and "res.data" in i for i in issues), issues
    assert any("already wraps 'quantity'" in i for i in issues), issues
    assert any("calls context login" in i and "object parameter" in i for i in issues), issues
