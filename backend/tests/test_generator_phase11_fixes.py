"""Generator Phase 11 tests: Read-only pycache, dependency stage gating, dynamic JS imports & router detection."""

from pathlib import Path

import pytest

from app.agent.autonomous import _build_targeted_repair_prompt, evaluate_completion_gate
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    PythonAdapter,
    UniversalVerificationEngine,
    detect_project_profile,
)
from app.services.project_intelligence import check_staged_integration
from tests.test_universal_verifier import MockDockerRunner


def test_python_build_stage_uses_writable_pycache_prefix():
    files = {"backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n"}
    profile = detect_project_profile(files, "py-ro")
    stages = PythonAdapter().build_stages(profile, files)
    assert len(stages) == 1
    cfg = stages[0].config
    assert cfg.extra_env.get("PYTHONPYCACHEPREFIX") == "/tmp/pycache"
    assert "PYTHONPYCACHEPREFIX=/tmp/pycache" in " ".join(cfg.command)
    assert cfg.allow_network is False
    assert cfg.writable_mount is False


@pytest.mark.asyncio
async def test_dependency_stage_gating_marks_dependent_stages_not_executed_when_network_disabled(tmp_path: Path):
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/main.py": "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\napp = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=['*'])\n",
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build"}}',
        "frontend/src/App.jsx": "export default function App() { return <div />; }\n",
    }
    runner = MockDockerRunner(available=True)
    eng = UniversalVerificationEngine(runner=runner)

    # allow_network=False -> dependencies skipped -> JS build & FastAPI runtime honestly NOT EXECUTED
    rep_no_net = await eng.verify(
        user_id="u1",
        files=files,
        project_name="gated-proj",
        workspace_dir=tmp_path,
        allow_network=False,
    )
    assert rep_no_net["stages"]["static"] == STATUS_PASSED
    assert rep_no_net["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert rep_no_net["stages"]["build"] == STATUS_NOT_EXECUTED  # JS build was skipped (not falsely PASSED!)
    assert rep_no_net["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert rep_no_net["overall_status"] == "PARTIALLY VERIFIED"
    assert rep_no_net["runtime_verified"] is False
    # Python stdlib compileall ran cleanly; vite build & FastAPI runtime did NOT run
    cmds = [" ".join(c) for c in runner.commands]
    assert any("compileall" in c and "PYTHONPYCACHEPREFIX=/tmp/pycache" in c for c in cmds)
    assert not any("vite" in c or "npm" in c for c in cmds)
    assert not any("from app.main import app" in c for c in cmds)
    joined_reasons = " ".join(rep_no_net["not_executed_reasons"]).lower()
    assert "dependencies" in joined_reasons

    # allow_network=True -> dependencies install -> genuine runtime failure IS reported!
    runner_fail = MockDockerRunner(available=True, fail_stage_substring="exec(base64")
    eng_fail = UniversalVerificationEngine(runner=runner_fail)
    rep_net_fail = await eng_fail.verify(
        user_id="u1",
        files=files,
        project_name="gated-proj",
        workspace_dir=tmp_path,
        allow_network=True,
    )
    assert rep_net_fail["stages"]["dependencies"] == STATUS_PASSED
    assert rep_net_fail["stages"]["runtime"] == STATUS_FAILED
    assert rep_net_fail["overall_status"] == "FAILED"

    # Static failure still blocks even when allow_network=False
    bad_files = {"backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n"}
    rep_bad = await eng.verify(
        user_id="u1",
        files=bad_files,
        project_name="static-fail",
        workspace_dir=tmp_path,
        allow_network=False,
    )
    assert rep_bad["overall_status"] == "FAILED"
    assert rep_bad["stages"]["static"] == STATUS_FAILED


@pytest.mark.asyncio
async def test_dynamic_lazy_imports_catch_all_9_missing_ecommerce_pages():
    missing_pages = [
        "LoginPage",
        "RegisterPage",
        "ProductDetailPage",
        "CartPage",
        "OrdersPage",
        "ProfilePage",
        "CategoriesPage",
        "CheckoutPage",
        "OrderConfirmationPage",
    ]
    lazy_lines = "\n".join(
        f"const {name} = React.lazy(() => import('./pages/{name}'));"
        for name in missing_pages
    )
    files = {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build"}}',
        "frontend/src/pages/HomePage.jsx": "export default function HomePage() { return <div />; }\n",
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import HomePage from './pages/HomePage';\n"
            + lazy_lines
            + "\nexport default function App() { return <HomePage />; }\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep = await eng.verify(user_id="u1", files=files, project_name="lazy-ecom")
    assert rep["overall_status"] == "FAILED"
    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["js_imports_resolve"]["passed"] is False
    # At least the first batch of missing lazy pages appear in detail, blockers, and repair prompt
    assert "./pages/LoginPage" in by_name["js_imports_resolve"]["detail"]
    assert "./pages/HomePage" not in by_name["js_imports_resolve"]["detail"]
    blockers = evaluate_completion_gate(rep)
    assert any("Unresolved local imports" in b and "LoginPage" in b for b in blockers)
    repair_prompt = _build_targeted_repair_prompt("Shop", rep, files, attempt=1, max_attempts=2)
    assert "./pages/LoginPage" in repair_prompt

    # When all 9 pages exist (plus direct dynamic import + index.tsx), check passes cleanly!
    complete_files = dict(files)
    for name in missing_pages:
        complete_files[f"frontend/src/pages/{name}.jsx"] = f"export default function {name}() {{ return <div />; }}\n"
    complete_files["frontend/src/components/Widget/index.tsx"] = "export default () => null;\n"
    complete_files["frontend/src/App.jsx"] += "const loadW = () => import('./components/Widget');\n"
    rep_ok = await eng.verify(user_id="u1", files=complete_files, project_name="lazy-ecom-ok")
    by_ok = {c["name"]: c for c in rep_ok["checks"]}
    assert by_ok["js_imports_resolve"]["passed"] is True


def test_router_registration_detection_positive_and_negative():
    files = {
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from app.routers import auth, items as items_mod\n"
            "from app.routers.orders import router as orders_router\n"
            "from app.routers import unused_admin\n"
            "app = FastAPI()\n"
            "app.include_router(auth.router, prefix='/api/auth')\n"
            "app.include_router(items_mod.router, prefix='/api')\n"
            "app.include_router(orders_router, prefix='/api/orders')\n"
        ),
        "backend/app/routers/auth.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
        "backend/app/routers/items.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
        "backend/app/routers/orders.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
        "backend/app/routers/unused_admin.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
        "backend/app/routers/orphan.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
    }
    warnings = check_staged_integration(
        files,
        created_paths=list(files.keys()),
        base_files={},
    )
    unregistered = sorted(
        w["file_path"] for w in warnings if w["category"] == "unregistered_router"
    )
    # auth.py, items.py (module alias), and orders.py (router alias) must NOT warn!
    # unused_admin.py (imported but NOT passed to include_router) and orphan.py MUST warn!
    assert unregistered == [
        "backend/app/routers/orphan.py",
        "backend/app/routers/unused_admin.py",
    ]


@pytest.mark.asyncio
async def test_23_file_ecommerce_reproduction_has_no_false_router_warnings_and_blocks_lazy_pages(tmp_path: Path):
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlalchemy\npydantic-settings\n",
        "backend/app/config.py": "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    CORS_ORIGINS: list[str] = ['*']\nsettings = Settings()\n",
        "backend/app/database.py": "from sqlalchemy import create_engine\nengine = create_engine('sqlite:///./app.db')\n",
        "backend/app/models/__init__.py": "from .entities import User\n",
        "backend/app/models/entities.py": "class User: pass\n",
        "backend/app/schemas/schemas.py": "class UserOut: pass\n",
        "backend/app/services/auth_service.py": "class AuthService: pass\n",
        "backend/app/routers/auth.py": "from fastapi import APIRouter\nfrom app.services.auth_service import AuthService\nrouter = APIRouter()\n",
        "backend/app/routers/items.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\n"
            "from app.config import settings\nfrom app.routers import auth, items\n"
            "app = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ORIGINS)\n"
            "app.include_router(auth.router, prefix='/api/auth')\n"
            "app.include_router(items.router, prefix='/api')\n"
        ),
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18","react-dom":"18","axios":"1"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build"}}',
        "frontend/vite.config.js": "export default {};\n",
        "frontend/index.html": "<!doctype html><html><body><div id='root'></div></body></html>\n",
        "frontend/src/main.jsx": "import App from './App'; export default App;\n",
        "frontend/src/index.css": "body {}\n",
        "frontend/src/services/api.js": "import axios from 'axios'; export const login = () => axios.post('/api/auth/login');\n",
        "frontend/src/contexts/AppContext.jsx": "export const AppProvider = ({children}) => children;\n",
        "frontend/src/components/Navbar.jsx": "export default function Navbar() { return <nav />; }\n",
        "frontend/src/pages/HomePage.jsx": "export default function HomePage() { return <div />; }\n",
        "frontend/src/App.jsx": (
            "import React from 'react'; import './index.css';\n"
            "import { AppProvider } from './contexts/AppContext';\n"
            "import Navbar from './components/Navbar'; import HomePage from './pages/HomePage';\n"
            "const LoginPage = React.lazy(() => import('./pages/LoginPage'));\n"
            "export default function App() { return <AppProvider><Navbar /><HomePage /><LoginPage /></AppProvider>; }\n"
        ),
        "README.md": "# Store\n",
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=True))
    rep = await eng.verify(
        user_id="u1",
        files=files,
        project_name="commerce-store-include-product",
        workspace_dir=tmp_path,
        allow_network=False,
    )
    unreg = [w for w in rep["integration_warnings"] if w["category"] == "unregistered_router"]
    assert unreg == []
    assert rep["overall_status"] == "FAILED"
    assert any("LoginPage" in s for s in rep["completeness_summary"]["unresolved_local_imports"])
    assert rep["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert rep["stages"]["runtime"] == STATUS_NOT_EXECUTED
