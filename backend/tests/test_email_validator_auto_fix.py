import pytest

from app.agent.project_builder import (
    _build_blueprint_example_for_stack,
    detect_project_stack,
    get_stack_rules,
)
from app.sandbox.startup_diagnoser import diagnose_container_failure
from app.sandbox.universal_verifier import (
    UniversalVerificationEngine,
    ensure_python_declared_extras,
    ensure_single_react_router,
    ensure_vite_proxy_env_target,
)
from tests.test_universal_verifier import MockDockerRunner


def test_ensure_python_declared_extras_adds_email_validator():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlalchemy\n",
        "backend/app/schemas/schemas.py": (
            "from pydantic import BaseModel, EmailStr\n"
            "class UserBase(BaseModel):\n"
            "    email: EmailStr\n"
        ),
    }
    updated, added = ensure_python_declared_extras(files)
    assert added == ["backend/requirements.txt:email-validator"]
    assert "email-validator" in updated["backend/requirements.txt"].splitlines()
    # Input dict must not be mutated
    assert "email-validator" not in files["backend/requirements.txt"]


def test_ensure_python_declared_extras_skips_when_pydantic_email_or_underscore_declared():
    base_py = (
        "from pydantic import BaseModel, EmailStr\n"
        "class UserBase(BaseModel):\n"
        "    email: EmailStr\n"
    )
    for req in (
        "fastapi\nemail-validator>=2.0\n",
        "fastapi\nemail_validator\n",
        "fastapi\npydantic[email]>=2.0\n",
        "fastapi\npydantic[dotenv,email]\n",
    ):
        updated, added = ensure_python_declared_extras(
            {"backend/requirements.txt": req, "backend/app/schemas.py": base_py}
        )
        assert added == []
        assert updated["backend/requirements.txt"] == req


def test_ensure_python_declared_extras_ignores_comments_and_tests():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/main.py": "# Note: consider EmailStr later\nfrom fastapi import FastAPI\napp = FastAPI()\n",
        "backend/tests/test_user.py": "from pydantic import EmailStr\n",
    }
    updated, added = ensure_python_declared_extras(files)
    assert added == []
    assert updated["backend/requirements.txt"] == "fastapi\nuvicorn\n"


@pytest.mark.asyncio
async def test_verifier_passes_after_ensure_python_declared_extras():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/schemas.py": (
            "from pydantic import BaseModel, EmailStr\n"
            "class User(BaseModel):\n"
            "    email: EmailStr\n"
        ),
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from app.schemas import User\n"
            "app = FastAPI()\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    before = await eng.verify(user_id="u1", files=files, project_name="email-test")
    before_checks = {c["name"]: c for c in before["checks"]}
    assert before_checks["python_declared_dependencies"]["passed"] is False
    assert "email-validator" in before_checks["python_declared_dependencies"]["detail"]

    fixed, added = ensure_python_declared_extras(files)
    assert added == ["backend/requirements.txt:email-validator"]

    after = await eng.verify(user_id="u1", files=fixed, project_name="email-test")
    after_checks = {c["name"]: c for c in after["checks"]}
    assert after_checks["python_declared_dependencies"]["passed"] is True


def test_startup_diagnoser_email_validator_and_module_name():
    tb_email = (
        "Traceback (most recent call last):\n"
        "  File '/workspace/backend/app/schemas/schemas.py', line 6, in <module>\n"
        "ModuleNotFoundError: No module named 'email_validator'\n"
        "ImportError: email-validator is not installed, run `pip install 'pydantic[email]'`\n"
    )
    diag = diagnose_container_failure(tb_email, exit_code="1")
    assert diag["category"] == "missing_dependency"
    assert diag["auto_recoverable"] is True
    assert "email-validator" in diag["summary"]
    assert "requirements.txt" in diag["recommended_action"]

    tb_mod = "ModuleNotFoundError: No module named 'redis'\n"
    diag_mod = diagnose_container_failure(tb_mod, exit_code="1")
    assert diag_mod["category"] == "missing_dependency"
    assert "redis" in diag_mod["summary"]
    assert "requirements.txt" in diag_mod["recommended_action"]

    tb_mp = 'RuntimeError: Form data requires "python-multipart" to be installed.\n'
    diag_mp = diagnose_container_failure(tb_mp, exit_code="1")
    assert diag_mp["category"] == "missing_dependency"
    assert diag_mp["auto_recoverable"] is True
    assert "python-multipart" in diag_mp["summary"]


def test_fastapi_auth_blueprint_and_rules_include_email_validator():
    goal = "Create a student portal using React + Vite, FastAPI and SQLite with login and registration."
    stack = detect_project_stack(goal)
    bp, _ = _build_blueprint_example_for_stack(stack, goal=goal)
    assert "email-validator" in bp["dependencies"]["python"]
    assert "python-multipart" in bp["dependencies"]["python"]
    rules = get_stack_rules(stack, "backend", goal=goal)
    assert "email-validator" in rules
    assert "python-multipart" in rules


def test_ensure_python_declared_extras_adds_python_multipart():
    files = {
        "backend/requirements.txt": "fastapi==0.110.0\nuvicorn==0.28.0\n",
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter, Depends\n"
            "from fastapi.security import OAuth2PasswordRequestForm\n"
            "router = APIRouter()\n"
            "@router.post('/login')\n"
            "def login(form_data: OAuth2PasswordRequestForm = Depends()):\n"
            "    return {'user': form_data.username}\n"
        ),
    }
    updated, added = ensure_python_declared_extras(files)
    assert added == ["backend/requirements.txt:python-multipart"]
    assert "python-multipart" in updated["backend/requirements.txt"].splitlines()

    # Idempotent once declared
    again, added_again = ensure_python_declared_extras(updated)
    assert added_again == []
    assert again == updated


def test_ensure_python_declared_extras_detects_fastapi_form_and_upload_file():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/routers/upload.py": (
            "from fastapi import APIRouter, Form, UploadFile\n"
            "router = APIRouter()\n"
            "@router.post('/upload')\n"
            "def upload(name: str = Form(...), file: UploadFile = None):\n"
            "    return {'name': name}\n"
        ),
    }
    updated, added = ensure_python_declared_extras(files)
    assert added == ["backend/requirements.txt:python-multipart"]
    assert "python-multipart" in updated["backend/requirements.txt"].splitlines()


@pytest.mark.asyncio
async def test_verifier_catches_missing_python_multipart():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI, Depends\n"
            "from fastapi.security import OAuth2PasswordRequestForm\n"
            "app = FastAPI()\n"
            "@app.post('/login')\n"
            "def login(form: OAuth2PasswordRequestForm = Depends()):\n"
            "    return {'u': form.username}\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    before = await eng.verify(user_id="u1", files=files, project_name="mp-test")
    before_checks = {c["name"]: c for c in before["checks"]}
    assert before_checks["python_declared_dependencies"]["passed"] is False
    assert "python-multipart" in before_checks["python_declared_dependencies"]["detail"]

    fixed, _ = ensure_python_declared_extras(files)
    after = await eng.verify(user_id="u1", files=fixed, project_name="mp-test")
    after_checks = {c["name"]: c for c in after["checks"]}
    assert after_checks["python_declared_dependencies"]["passed"] is True


def test_fastapi_depends_get_current_user_passes_protected_routes_check():
    from app.agent.project_builder import (
        detect_project_stack,
        validate_functional_requirements,
    )

    goal = "Create a Student Course Portal using React + Vite, FastAPI, and SQLite with login, registration, and protected routes."
    stack = detect_project_stack(goal)
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\npython-jose[cryptography]\npasslib[bcrypt]\npython-multipart\nemail-validator\n",
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/app/services/auth_service.py": (
            "from fastapi import Depends\n"
            "from fastapi.security import OAuth2PasswordBearer\n"
            "oauth2_scheme = OAuth2PasswordBearer(tokenUrl='/api/auth/login')\n"
            "def get_current_user(token: str = Depends(oauth2_scheme)):\n"
            "    return token\n"
        ),
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter, Depends\n"
            "from app.services.auth_service import get_current_user\n"
            "router = APIRouter(prefix='/api/auth')\n"
            "@router.get('/me')\n"
            "def me(user = Depends(get_current_user)):\n"
            "    return {'user': user}\n"
        ),
        "frontend/src/App.jsx": (
            "import { Navigate } from 'react-router-dom';\n"
            "export function ProtectedRoute({ user, children }) {\n"
            "  return user ? children : <Navigate to='/login' />;\n"
            "}\n"
        ),
    }
    res = validate_functional_requirements(files, goal, stack)
    be_auth = next(r for r in res["results"] if r["capability"] == "auth.protected_routes.backend")
    assert be_auth["status"] == "PASS", be_auth


def test_service_manager_missing_dependency_helpers(tmp_path):
    from app.sandbox.service_manager import (
        _append_missing_dependency_to_manifest,
        _extract_missing_dependency_package,
    )

    assert _extract_missing_dependency_package("python", 'RuntimeError: Form data requires "python-multipart" to be installed.') == "python-multipart"
    assert _extract_missing_dependency_package("python", "ImportError: email-validator is not installed") == "email-validator"
    assert _extract_missing_dependency_package("python", "ModuleNotFoundError: No module named 'dotenv'") == "python-dotenv"
    assert _extract_missing_dependency_package("node", "Error: Cannot find module 'lucide-react'") == "lucide-react"
    # Reject unsafe/injection-like or relative strings
    assert _extract_missing_dependency_package("python", "ModuleNotFoundError: No module named 'foo;rm -rf /'") is None
    assert _extract_missing_dependency_package("node", "Cannot find module './local'") is None

    be_dir = tmp_path / "backend"
    be_dir.mkdir()
    req = be_dir / "requirements.txt"
    req.write_text("fastapi==0.110.0\nuvicorn==0.28.0\n", encoding="utf-8")

    rel = _append_missing_dependency_to_manifest(tmp_path, "backend", "python", "python-multipart")
    assert rel == "backend/requirements.txt"
    assert "python-multipart" in req.read_text(encoding="utf-8").splitlines()
    # Idempotent
    assert _append_missing_dependency_to_manifest(tmp_path, "backend", "python", "python-multipart") is None
    # Local Python package/module must never be added as a PyPI dependency
    (be_dir / "app").mkdir()
    (be_dir / "config.py").write_text("X = 1\n", encoding="utf-8")
    assert _append_missing_dependency_to_manifest(tmp_path, "backend", "python", "app") is None
    assert _append_missing_dependency_to_manifest(tmp_path, "backend", "python", "config") is None
    assert "app" not in req.read_text(encoding="utf-8").splitlines()
    assert "config" not in req.read_text(encoding="utf-8").splitlines()
    # Path traversal rejected
    assert _append_missing_dependency_to_manifest(tmp_path, "../outside", "python", "python-multipart") is None
    # Node package.json support
    fe_dir = tmp_path / "frontend"
    fe_dir.mkdir()
    pkg = fe_dir / "package.json"
    pkg.write_text('{"name": "fe", "dependencies": {"react": "^18.2.0"}}\n', encoding="utf-8")
    assert _append_missing_dependency_to_manifest(tmp_path, "frontend", "node", "lucide-react") == "frontend/package.json"
    assert '"lucide-react": "latest"' in pkg.read_text(encoding="utf-8")


def test_ensure_vite_proxy_env_target_rewrites_localhost_only():
    files = {
        "frontend/vite.config.js": (
            "export default {\n"
            "  server: {\n"
            "    proxy: {\n"
            "      '/api': { target: 'http://localhost:8000', changeOrigin: true }\n"
            "    }\n"
            "  }\n"
            "};\n"
        ),
    }
    updated, changed = ensure_vite_proxy_env_target(files)
    assert changed == ["frontend/vite.config.js"]
    assert "target: process.env.VITE_API_PROXY_TARGET || 'http://localhost:8000'" in updated["frontend/vite.config.js"]
    assert "VITE_API_PROXY_TARGET" not in files["frontend/vite.config.js"]

    # Idempotent and ignores already-configured or non-localhost targets
    again, changed_again = ensure_vite_proxy_env_target(updated)
    assert changed_again == []
    assert again == updated

    custom = {
        "frontend/vite.config.ts": (
            "export default { server: { proxy: { '/api': { target: 'https://api.example.com' } } } };\n"
        )
    }
    _, changed_custom = ensure_vite_proxy_env_target(custom)
    assert changed_custom == []


def test_ensure_vite_proxy_env_target_handles_127_0_0_1():
    files = {
        "frontend/vite.config.mjs": (
            'export default { server: { proxy: { "/api": { target: "http://127.0.0.1:5000" } } } };\n'
        )
    }
    updated, changed = ensure_vite_proxy_env_target(files)
    assert changed == ["frontend/vite.config.mjs"]
    assert 'target: process.env.VITE_API_PROXY_TARGET || "http://127.0.0.1:5000"' in updated["frontend/vite.config.mjs"]


def test_ensure_single_react_router_unwraps_duplicate_in_app():
    files = {
        "frontend/src/main.jsx": (
            "import { BrowserRouter } from 'react-router-dom';\n"
            "import App from './App';\n"
            "root.render(<BrowserRouter><App /></BrowserRouter>);\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import { BrowserRouter, Routes, Route } from 'react-router-dom';\n"
            "export default function App() {\n"
            "  return (\n"
            "    <BrowserRouter>\n"
            "      <Routes><Route path='/' element={<div />} /></Routes>\n"
            "    </BrowserRouter>\n"
            "  );\n"
            "}\n"
        ),
    }
    updated, changed = ensure_single_react_router(files)
    assert changed == ["frontend/src/App.jsx"]
    assert "BrowserRouter" not in updated["frontend/src/App.jsx"]
    assert "import { Routes, Route } from 'react-router-dom';" in updated["frontend/src/App.jsx"]
    assert "<>" in updated["frontend/src/App.jsx"]
    assert "</>" in updated["frontend/src/App.jsx"]
    assert "BrowserRouter" in updated["frontend/src/main.jsx"]
    # Input dict must not be mutated
    assert "BrowserRouter" in files["frontend/src/App.jsx"]


def test_ensure_single_react_router_removes_standalone_import_and_skips_props():
    standalone = {
        "src/main.jsx": "<BrowserRouter><App /></BrowserRouter>",
        "src/App.jsx": (
            "import { BrowserRouter } from 'react-router-dom';\n"
            "export default () => <BrowserRouter><div /></BrowserRouter>;\n"
        ),
    }
    updated, changed = ensure_single_react_router(standalone)
    assert changed == ["src/App.jsx"]
    assert "react-router-dom" not in updated["src/App.jsx"]

    with_props = {
        "src/main.jsx": "<BrowserRouter><App /></BrowserRouter>",
        "src/App.jsx": (
            "import { BrowserRouter } from 'react-router-dom';\n"
            "export default () => <BrowserRouter basename='/app'><div /></BrowserRouter>;\n"
        ),
    }
    _, changed_props = ensure_single_react_router(with_props)
    assert changed_props == []
