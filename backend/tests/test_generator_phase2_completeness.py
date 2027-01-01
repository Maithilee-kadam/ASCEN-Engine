"""Generator Phase 2 tests: Completeness, entry-point, dependency & integration verification."""

import pytest

from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_PASSED,
    UniversalVerificationEngine,
    render_verification_report_markdown,
)


class _NoDocker:
    def detect_availability(self):
        return {"available": False, "reason": "Docker mocked off"}

    async def execute_in_sandbox(self, **_kw):
        raise AssertionError("Static verification must not execute Docker")


@pytest.mark.asyncio
async def test_missing_fastapi_entrypoint_fails_verification():
    files = {
        "backend/requirements.txt": "fastapi\n",
        "backend/app/routes/products.py": "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api/products')\n",
        "backend/app/services/cart_service.py": "class CartService: pass\n",
    }
    eng = UniversalVerificationEngine(runner=_NoDocker())
    rep = await eng.verify(user_id="u1", files=files, project_name="ecom")
    assert rep["passed"] is False
    assert rep["overall_status"] == "FAILED"
    chk = {c["name"]: c for c in rep["checks"]}
    assert chk["fastapi_entrypoint"]["passed"] is False
    assert chk["fastapi_entrypoint"]["required"] is True
    assert "fastapi_entrypoint" in rep["completeness_summary"]["missing_entrypoints"]
    # Advisory service integration check detects unused cart_service.py
    assert chk["python_service_integration"]["passed"] is False
    assert chk["python_service_integration"]["required"] is False


@pytest.mark.asyncio
async def test_missing_flask_and_express_entrypoints_fail():
    eng = UniversalVerificationEngine(runner=_NoDocker())

    fl_rep = await eng.verify(
        user_id="u1",
        files={
            "requirements.txt": "flask\n",
            "routes/home.py": "from flask import Blueprint\nbp = Blueprint('home', __name__)\n",
        },
        project_name="fl",
    )
    assert fl_rep["passed"] is False
    assert "flask_entrypoint" in fl_rep["completeness_summary"]["missing_entrypoints"]

    ex_rep = await eng.verify(
        user_id="u1",
        files={
            "package.json": '{"name":"api","dependencies":{"express":"^4.18.0"}}',
            "routes/items.js": "import { Router } from 'express';\nconst r = Router();\nexport default r;\n",
        },
        project_name="ex",
    )
    assert ex_rep["passed"] is False
    assert "express_entrypoint" in ex_rep["completeness_summary"]["missing_entrypoints"]


@pytest.mark.asyncio
async def test_missing_fastapi_router_registration_warns():
    files = {
        "backend/requirements.txt": "fastapi\n",
        "backend/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/routers/orders.py": "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api/orders')\n",
    }
    eng = UniversalVerificationEngine(runner=_NoDocker())
    rep = await eng.verify(user_id="u1", files=files, project_name="ecom")
    warn_cats = {w["file_path"]: w["category"] for w in rep["integration_warnings"]}
    assert warn_cats["backend/routers/orders.py"] == "unregistered_router"
    md = render_verification_report_markdown(rep)
    assert "## Integration Warnings (Advisory)" in md
    assert "backend/routers/orders.py" in md


@pytest.mark.asyncio
async def test_missing_pydantic_settings_in_requirements_fails():
    files = {
        "backend/requirements.txt": "fastapi==0.109.0\npydantic==2.5.3\n",
        "backend/app/config.py": "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n",
        "backend/app/main.py": "from fastapi import FastAPI\nfrom app.config import Settings\napp = FastAPI()\n",
    }
    eng = UniversalVerificationEngine(runner=_NoDocker())
    rep = await eng.verify(user_id="u1", files=files, project_name="cfg")
    assert rep["passed"] is False
    chk = {c["name"]: c for c in rep["checks"]}
    assert chk["python_declared_dependencies"]["passed"] is False
    assert "pydantic-settings" in chk["python_declared_dependencies"]["detail"]
    assert "python_declared_dependencies" in rep["completeness_summary"]["missing_dependencies"]


@pytest.mark.asyncio
async def test_missing_react_dependency_in_package_json_fails():
    files = {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"^18.2.0","react-dom":"^18.2.0"},"devDependencies":{"vite":"^5.0.0"}}',
        "frontend/src/main.jsx": "import App from './App.jsx'; export default App;\n",
        "frontend/src/App.jsx": "import { Routes, Route } from 'react-router-dom';\nexport default function App() { return <Routes />; }\n",
    }
    eng = UniversalVerificationEngine(runner=_NoDocker())
    rep = await eng.verify(user_id="u1", files=files, project_name="fe")
    assert rep["passed"] is False
    chk = {c["name"]: c for c in rep["checks"]}
    assert chk["js_declared_dependencies"]["passed"] is False
    assert "react-router-dom" in chk["js_declared_dependencies"]["detail"]
    assert "js_declared_dependencies" in rep["completeness_summary"]["missing_dependencies"]


@pytest.mark.asyncio
async def test_disconnected_react_components_warn_without_critical_failure():
    # Disconnected non-page components and contexts produce advisory warnings only
    files = {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"^18.2.0","react-dom":"^18.2.0"},"devDependencies":{"vite":"^5.0.0"}}',
        "frontend/src/main.jsx": "import App from './App.jsx'; export default App;\n",
        "frontend/src/App.jsx": "export default function App() { return <div>Hi</div>; }\n",
        "frontend/src/components/CartDrawer.jsx": "export default function CartDrawer() { return <aside />; }\n",
        "frontend/src/context/AuthContext.jsx": "import { createContext } from 'react'; export const AuthContext = createContext(null);\n",
    }
    eng = UniversalVerificationEngine(runner=_NoDocker())
    rep = await eng.verify(user_id="u1", files=files, project_name="fe")
    assert rep["passed"] is True
    assert rep["completeness_summary"]["critical_failure_count"] == 0
    assert rep["completeness_summary"]["warning_count"] == 2
    by_path = {w["file_path"]: w["category"] for w in rep["integration_warnings"]}
    assert by_path["frontend/src/components/CartDrawer.jsx"] == "unwired_component"
    assert by_path["frontend/src/context/AuthContext.jsx"] == "unwired_context"

    # An unwired stub LoginPage still produces the advisory warning AND triggers strict P0-4 login/routing checks
    files_with_stub_login = {
        **files,
        "frontend/src/pages/LoginPage.jsx": "export default function LoginPage() { return <form />; }\n",
    }
    rep_login = await eng.verify(user_id="u1", files=files_with_stub_login, project_name="fe-login")
    assert rep_login["passed"] is False
    login_by_path = {w["file_path"]: w["category"] for w in rep_login["integration_warnings"]}
    assert login_by_path["frontend/src/pages/LoginPage.jsx"] == "unwired_page"
    failed_names = {c["name"] for c in rep_login["failed_checks"]}
    assert "auth_ui_login_api" in failed_names
    assert "pages_routed" in failed_names


@pytest.mark.asyncio
async def test_missing_required_blueprint_files_and_empty_code_file_fail():
    files = {
        "backend/requirements.txt": "fastapi\n",
        "backend/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/empty.py": "   \n",
    }
    eng = UniversalVerificationEngine(runner=_NoDocker())
    rep = await eng.verify(
        user_id="u1",
        files=files,
        project_name="bp",
        required_files=["backend/main.py", "backend/routes/orders.py", "frontend/src/App.jsx"],
    )
    assert rep["passed"] is False
    chk = {c["name"]: c for c in rep["checks"]}
    assert chk["required_files_present"]["passed"] is False
    assert chk["no_empty_essential_files"]["passed"] is False
    assert rep["completeness_summary"]["missing_required_files"] == ["backend/routes/orders.py", "frontend/src/App.jsx"]
    assert rep["completeness_summary"]["empty_essential_files"] == ["backend/empty.py"]


@pytest.mark.asyncio
async def test_complete_integrated_fullstack_project_passes_cleanly():
    files = {
        "backend/requirements.txt": "fastapi\npydantic-settings\n",
        "backend/app/__init__.py": "",
        "backend/app/config.py": "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n",
        "backend/app/services/product_service.py": "class ProductService:\n    def list_all(self): return []\n",
        "backend/app/routes/products.py": (
            "from fastapi import APIRouter\n"
            "from app.services.product_service import ProductService\n"
            "router = APIRouter(prefix='/api/products')\n"
            "@router.get('')\n"
            "def list_products(): return ProductService().list_all()\n"
        ),
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from fastapi.middleware.cors import CORSMiddleware\n"
            "from app.config import Settings\n"
            "from app.routes.products import router as products_router\n"
            "app = FastAPI()\n"
            "app.add_middleware(CORSMiddleware, allow_origins=['*'])\n"
            "app.include_router(products_router)\n"
        ),
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"^18.2.0","react-dom":"^18.2.0"},"devDependencies":{"vite":"^5.0.0"}}',
        "frontend/src/main.jsx": "import App from './App.jsx'; export default App;\n",
        "frontend/src/api.js": "export const getProducts = () => fetch('/api/products');\n",
        "frontend/src/components/ProductList.jsx": "export default function ProductList() { return <div />; }\n",
        "frontend/src/App.jsx": (
            "import ProductList from './components/ProductList.jsx';\n"
            "import { getProducts } from './api.js';\n"
            "export default function App() { getProducts(); return <ProductList />; }\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=_NoDocker())
    rep = await eng.verify(
        user_id="u1",
        files=files,
        project_name="shop",
        required_files=["backend/app/main.py", "backend/requirements.txt", "frontend/src/App.jsx"],
    )
    assert rep["passed"] is True
    assert rep["stages"]["static"] == STATUS_PASSED
    assert rep["integration_warnings"] == []
    assert rep["completeness_summary"]["critical_failure_count"] == 0
    assert rep["completeness_summary"]["warning_count"] == 0
    assert rep["completeness_summary"]["missing_required_files"] == []
    assert rep["completeness_summary"]["empty_essential_files"] == []
