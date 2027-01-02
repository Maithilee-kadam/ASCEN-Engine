import io
import zipfile
from pathlib import Path
import pytest
from app.agent.autonomous import AutonomousAgentEngine
from app.core.exceptions import ProviderTimeoutError
from app.database.models import User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    BaseVerificationAdapter,
    UniversalVerificationEngine,
    VerificationAdapterRegistry,
    detect_project_profile,
    render_verification_report_markdown,
)
from tests.conftest import MockAIProvider


class MockDockerRunner(DockerSandboxRunner):
    def __init__(self, *, available: bool = True, fail_stage_substring: str = ""):
        super().__init__()
        self.available = available
        self.fail_stage_substring = fail_stage_substring
        self.commands: list[list[str]] = []

    def detect_availability(self):
        if self.available:
            return {"available": True, "mode": "docker_isolated", "server_version": "27.0"}
        return {"available": False, "mode": "static_only", "reason": "Docker CLI is not installed on this host."}

    async def execute_in_sandbox(self, *, user_id, workspace_dir, config, execution_id=None):
        import json as _json
        from app.sandbox.universal_verifier import _API_RUNTIME_RESULT_MARKER

        cmd_str = " ".join(config.command)
        self.commands.append(config.command)
        failed = bool(self.fail_stage_substring and self.fail_stage_substring in cmd_str)
        stdout = "" if failed else "OK"
        if not failed and (
            "ascen-spring-api.log" in cmd_str
            or (config.timeout_seconds == 60 and any(k in cmd_str for k in ("exec(base64", "eval(Buffer.from")))
        ):
            stdout = f"{_API_RUNTIME_RESULT_MARKER}{_json.dumps({'status': 'PASSED', 'stack': 'mock', 'duration_ms': 10, 'checks': [{'status': 'PASSED', 'stack': 'mock', 'path': '/', 'method': 'GET', 'category': 'endpoint_get', 'expected_status': [200], 'actual_status': 200}]})}\n"
        return ExecutionResult(
            execution_id=execution_id or "mock-exec",
            status="failed" if failed else "passed",
            isolated=True,
            exit_code=1 if failed else 0,
            stdout=stdout,
            stderr=f"Simulated failure for {self.fail_stage_substring}" if failed else "",
            image=config.image,
            network_enabled=config.allow_network,
        )


def test_dynamic_detection_across_languages_and_frameworks():
    # Go
    go_prof = detect_project_profile({"go.mod": "module example.com/app", "main.go": "package main", "main_test.go": "package main"}, "go-svc")
    assert "go" in go_prof.languages and "go-modules" in go_prof.build_systems and "go-test" in go_prof.test_frameworks
    # Rust
    rs_prof = detect_project_profile({"Cargo.toml": "[package]\nname='demo'", "src/main.rs": "fn main(){}"}, "rs-cli")
    assert "rust" in rs_prof.languages and "cargo" in rs_prof.build_systems
    # PHP
    php_prof = detect_project_profile({"composer.json": '{"require":{"laravel/framework":"^11"}}'}, "php-app")
    assert "php" in php_prof.languages and "laravel" in php_prof.backend_frameworks
    # Gradle Java
    gr_prof = detect_project_profile({"build.gradle": "plugins { id 'org.springframework.boot' }", "src/Main.java": "class Main{}"}, "gr-app")
    assert "java" in gr_prof.languages and "gradle" in gr_prof.build_systems and "spring-boot" in gr_prof.backend_frameworks


def test_extensible_custom_adapter_registration():
    class CustomElixirAdapter(BaseVerificationAdapter):
        name = "elixir"

        def matches(self, profile, files):
            return "mix.exs" in files

        def static_checks(self, files, profile):
            return [{"adapter": "elixir", "name": "mix_exs", "status": STATUS_PASSED, "passed": True, "required": True, "detail": "ok"}]

    reg = VerificationAdapterRegistry()
    reg.register(CustomElixirAdapter())
    eng = UniversalVerificationEngine(registry=reg, runner=MockDockerRunner(available=False))
    assert "elixir" in [a.name for a in reg.matching(detect_project_profile({"mix.exs": ""}), {"mix.exs": ""})]


@pytest.mark.asyncio
async def test_seven_project_types_without_docker_report_not_executed():
    projects = {
        "python": {"main.py": "print('hi')\n", "requirements.txt": "\n", "tests/test_main.py": "def test_ok(): assert True\n"},
        "fastapi": {"app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n", "requirements.txt": "fastapi\npytest\n", "tests/test_api.py": "def test_h(): assert True\n"},
        "react_vite": {"package.json": '{"dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build","test":"vitest"}}', "src/App.jsx": "export default ()=>null\n"},
        "react_fastapi": {"frontend/package.json": '{"dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build"}}', "frontend/src/App.jsx": "import './api';", "frontend/src/api.js": "fetch('/api/items')", "backend/app/main.py": "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\napp=FastAPI()\napp.get('/api/items')", "backend/requirements.txt": "fastapi\n"},
        "spring_boot": {"backend/pom.xml": "<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>", "backend/src/main/resources/application.properties": "server.port=8080\n", "backend/src/main/java/DemoController.java": "@RestController class DemoController {}"},
        "nodejs": {"package.json": '{"dependencies":{"express":"4"},"scripts":{"start":"node index.js","test":"node --test"}}', "index.js": "const express=require('express');\n"},
        "ai_ml": {"train.py": "import sklearn\n", "requirements.txt": "scikit-learn\npandas\npytest\n", "tests/test_ml.py": "def test_m(): assert True\n"},
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    for name, files in projects.items():
        rep = await eng.verify(user_id="u1", files=files, project_name=name)
        assert rep["stages"]["generated"] == STATUS_PASSED
        assert rep["stages"]["static"] == STATUS_PASSED, f"{name}: {rep['issues']}"
        assert rep["stages"]["build"] in (STATUS_NOT_EXECUTED, "NOT APPLICABLE")
        if name == "nodejs":
            assert rep["stages"]["tests"] == STATUS_NOT_EXECUTED
        else:
            assert rep["stages"]["build"] == STATUS_NOT_EXECUTED
        assert rep["overall_status"] == "PARTIALLY VERIFIED"
        assert rep["runtime_verified"] is False
        assert rep["not_executed_reasons"]
        # Confirm strictly standardized status values only
        for st in rep["stages"].values():
            assert st in ("PASSED", "FAILED", "NOT EXECUTED", "NOT APPLICABLE")


@pytest.mark.asyncio
async def test_mocked_docker_full_verification_and_failure_modes(tmp_path: Path):
    files = {
        "app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/health')\ndef health(): return {'ok': True}\n",
        "requirements.txt": "fastapi\npytest\n",
        "tests/test_api.py": "def test_ok(): assert True\n",
    }
    # 1. Full success
    eng_ok = UniversalVerificationEngine(runner=MockDockerRunner(available=True))
    rep_ok = await eng_ok.verify(user_id="u1", files=files, project_name="ok-api", workspace_dir=tmp_path, allow_network=True)
    assert rep_ok["overall_status"] == "FULLY VERIFIED"
    assert rep_ok["stages"]["dependencies"] == STATUS_PASSED
    assert rep_ok["stages"]["build"] == STATUS_PASSED
    assert rep_ok["stages"]["tests"] == STATUS_PASSED
    assert rep_ok["stages"]["runtime"] == STATUS_PASSED

    # 2. Syntax failure caught statically
    bad_syntax = dict(files)
    bad_syntax["app/main.py"] = "def broken(:\n"
    rep_syn = await eng_ok.verify(user_id="u1", files=bad_syntax, project_name="bad-syn", workspace_dir=tmp_path)
    assert rep_syn["stages"]["static"] == STATUS_FAILED
    assert rep_syn["overall_status"] == "FAILED"

    # 3. Failed tests in isolated Docker
    eng_test_fail = UniversalVerificationEngine(runner=MockDockerRunner(available=True, fail_stage_substring="pytest"))
    rep_tf = await eng_test_fail.verify(user_id="u1", files=files, project_name="fail-tests", workspace_dir=tmp_path, allow_network=True)
    assert rep_tf["stages"]["tests"] == STATUS_FAILED
    assert rep_tf["overall_status"] == "FAILED"

    # 4. Runtime startup failure in isolated Docker (Stage 4.1 real HTTP probe command)
    eng_run_fail = UniversalVerificationEngine(runner=MockDockerRunner(available=True, fail_stage_substring="exec(base64"))
    rep_rf = await eng_run_fail.verify(user_id="u1", files=files, project_name="fail-run", workspace_dir=tmp_path, allow_network=True)
    assert rep_rf["stages"]["runtime"] == STATUS_FAILED
    assert rep_rf["overall_status"] == "FAILED"

    # 5. Missing dependency in package.json (empty dependencies)
    rep_dep = await eng_ok.verify(user_id="u1", files={"package.json": '{"name":"empty"}'}, project_name="no-deps")
    assert rep_dep["stages"]["static"] == STATUS_FAILED


@pytest.mark.asyncio
async def test_repair_loop_uses_failover_and_packages_verification_report_in_zip(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    from app.core.config import get_settings
    from app.sandbox.universal_verifier import universal_verifier
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))

    user = User(email="repairqa@example.com", full_name="Repair QA", password_hash="x")
    db_session.add(user)
    db_session.commit()

    # OpenRouter generates broken Python on initial build, then times out during repair
    class FlakyOpenRouter(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            txt = messages[-1].content
            self.calls.append({"preview": txt[:60]})
            if "verification failures" in txt.lower():
                raise ProviderTimeoutError("Repair model 1 timed out")
            if "architecture plan" in txt.lower():
                return ProviderChatResponse(content="Plan: simple FastAPI app.", provider=self.name, model_id=model_id)
            if "readme.md" in txt.lower() and "files" not in txt.lower()[:120]:
                return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# Demo\n```", provider=self.name, model_id=model_id)
            return ProviderChatResponse(
                content="=== FILE: app/main.py ===\n```python\ndef broken(:\n```\n=== FILE: requirements.txt ===\n```txt\nfastapi\n```",
                provider=self.name,
                model_id=model_id,
            )

    # Gemini steps in during repair via TaskFailoverEngine and fixes the syntax error!
    class RepairGemini(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            self.calls.append({"preview": messages[-1].content[:60]})
            return ProviderChatResponse(
                content=(
                    "=== FILE: app/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n"
                    "=== FILE: requirements.txt ===\n```txt\nfastapi\n```"
                ),
                provider=self.name,
                model_id=model_id,
            )

    or_mock = FlakyOpenRouter("openrouter", configured=True)
    gem_mock = RepairGemini("gemini", configured=True)
    restore_providers.register(or_mock)
    restore_providers.register(gem_mock)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI REST API for a notes app",
        generate_assets=False,
    )
    assert res.status == "completed_unverified"
    assert len(gem_mock.calls) >= 1  # Failover repair model executed!
    assert res.verification["stages"]["static"] == STATUS_PASSED
    assert res.verification["overall_status"] == "PARTIALLY VERIFIED"

    # Confirm VERIFICATION_REPORT.md was packaged inside the saved ZIP
    zip_rec = res.files[0]
    _, raw_zip = engine.tools.read_file(db_session, user_id=user.id, file_id=zip_rec.file_id)
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        names = zf.namelist()
        report_entry = next((n for n in names if n.endswith("VERIFICATION_REPORT.md")), None)
        assert report_entry is not None
        report_md = zf.read(report_entry).decode("utf-8")
        assert "PARTIALLY VERIFIED" in report_md
        assert "NOT EXECUTED" in report_md


def test_python_undefined_names_catches_missing_session_import_without_false_positives():
    from app.sandbox.universal_verifier import ProjectProfile, PythonAdapter, _find_python_undefined_names

    broken_files = {
        "backend/app/routers/overdue.py": (
            "from fastapi import APIRouter, Depends\n"
            "from typing import List\n"
            "router = APIRouter()\n"
            "@router.get('/overdue')\n"
            "def get_overdue(db: Session = Depends(lambda: None)):\n"
            "    return []\n"
        ),
        "backend/app/valid_scopes.py": (
            "from typing import List\n"
            "class Svc:\n"
            "    DEFAULT = 1\n"
            "    VALUE = DEFAULT + 1\n"
            "    def run(self, items: List[int]) -> int:\n"
            "        fn = lambda x, y=1: x + y\n"
            "        total = sum(fn(i) for i in items if i > 0)\n"
            "        return total + later_global()\n"
            "def later_global() -> int:\n"
            "    try:\n"
            "        return 1\n"
            "    except ValueError as err:\n"
            "        return len(str(err))\n"
        ),
        "backend/app/future_ann.py": (
            "from __future__ import annotations\n"
            "def fn(x: ForwardOnlyType) -> None:\n"
            "    return None\n"
        ),
        "backend/app/wildcard.py": (
            "from math import *\n"
            "def area(r):\n"
            "    return pi * r * r\n"
        ),
        "requirements.txt": "fastapi\nuvicorn\nsqlalchemy\n",
    }
    issues = _find_python_undefined_names(broken_files)
    assert len(issues) == 1
    assert "backend/app/routers/overdue.py:5" in issues[0]
    assert "Session" in issues[0]
    assert "from sqlalchemy.orm import Session" in issues[0]

    adapter = PythonAdapter()
    profile = ProjectProfile(project_name="test-api", architecture="backend", languages=["python"], backend_frameworks=["fastapi"])
    checks = adapter.static_checks(broken_files, profile)
    undef_check = next(c for c in checks if c["name"] == "python_undefined_names")
    assert undef_check["required"] is True
    assert undef_check["passed"] is False
    assert "Session" in undef_check["detail"]

    fixed_files = dict(broken_files)
    fixed_files["backend/app/routers/overdue.py"] = (
        "from sqlalchemy.orm import Session\n" + fixed_files["backend/app/routers/overdue.py"]
    )
    assert _find_python_undefined_names(fixed_files) == []
    fixed_checks = adapter.static_checks(fixed_files, profile)
    fixed_undef = next(c for c in fixed_checks if c["name"] == "python_undefined_names")
    assert fixed_undef["passed"] is True


def test_python_cross_file_catches_framework_import_typos_and_kwarg_mismatches():
    from app.sandbox.universal_verifier import _find_python_cross_file_mismatches

    broken = {
        "backend/app/routers/health.py": (
            "from fastapi import AProuter\n"
            "router = AProuter()\n"
        ),
        "backend/app/services/bookmark_service.py": (
            "class BookmarkService:\n"
            "    @staticmethod\n"
            "    def create_bookmark(db, data):\n"
            "        return data\n"
            "    def get_one(self, db, item_id, **kwargs):\n"
            "        return item_id\n"
        ),
        "backend/app/routers/bookmarks.py": (
            "from fastapi import APIRouter\n"
            "from app.services.bookmark_service import BookmarkService\n"
            "router = APIRouter()\n"
            "def add(db, payload):\n"
            "    return BookmarkService.create_bookmark(db=db, bookmark=payload)\n"
            "def fetch(db):\n"
            "    svc = BookmarkService()\n"
            "    return svc.get_one(db=db, item_id=1, extra=True)\n"
        ),
    }
    issues = _find_python_cross_file_mismatches(broken)
    assert any("AProuter" in i and "APIRouter" in i for i in issues), issues
    assert any("bookmark=" in i and "db, data" in i for i in issues), issues
    assert not any("get_one" in i for i in issues), issues

    fixed = dict(broken)
    fixed["backend/app/routers/health.py"] = (
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
    )
    fixed["backend/app/routers/bookmarks.py"] = broken["backend/app/routers/bookmarks.py"].replace(
        "bookmark=payload", "data=payload"
    )
    assert _find_python_cross_file_mismatches(fixed) == []


def test_false_positive_verifier_checks_fixed():
    from app.agent.project_builder import (
        _extract_auth_capabilities,
        check_frontend_backend_contract,
        extract_requested_modules,
    )
    from app.sandbox.project_verifier import run_static_security_scan

    # 1. Validation error strings must not trigger hardcoded-secret findings
    assert run_static_security_scan({
        "src/lib/validations.ts": (
            "errors.password = 'Password is required.';\n"
            "errors.password = 'Password must be at least 8 characters long.';\n"
        )
    })["passed"] is True
    assert run_static_security_scan({
        "src/config.ts": 'const api_key = "sk-live-9876543210abcdef";\n'
    })["passed"] is False

    # 2. Negated auth phrases ("No backend or external auth required.") must not require login/auth
    assert _extract_auth_capabilities(
        "Build a Pomodoro Timer app. No backend or external auth required.",
        has_backend=False,
    ) == []
    assert "auth.login" in _extract_auth_capabilities(
        "Build an app with user login and registration.",
        has_backend=True,
    )

    # 3. UI words like submit/status must not become CRUD modules
    mods = [m["token"] for m in extract_requested_modules("Page with Submit button and Status badge")]
    assert "submit" not in mods and "status" not in mods

    # 4. `${API_BASE}/api/...` fetch calls with query strings must be detected
    res = check_frontend_backend_contract(
        {
            "backend/app/routers/bookmarks.py": (
                "from fastapi import APIRouter\n"
                "router = APIRouter(prefix='/api/bookmarks')\n"
                "@router.get('/')\n"
                "def list_all(): return []\n"
                "@router.post('/')\n"
                "def create(): return {}\n"
            ),
            "frontend/src/services/api.js": (
                "const API_BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000';\n"
                "export const getAll = () => fetch(`${API_BASE}/api/bookmarks?${p.toString()}`);\n"
                "export const addOne = (d) => fetch(`${API_BASE}/api/bookmarks`, { method: 'POST', body: JSON.stringify(d) });\n"
            ),
        },
        {"is_fullstack": True, "backend": "fastapi", "frontend": "react"},
    )
    assert res["passed"] is True
    assert "/api/bookmarks" in res["matched"]


def test_frontend_context_auth_signature_mismatch_detection():
    from app.sandbox.universal_verifier import _find_frontend_contract_issues

    # 1. Positional AppContext.login(email, password) called with object { email, password } -> flagged
    issues = _find_frontend_contract_issues(
        {
            "frontend/src/contexts/AppContext.jsx": (
                "import React, { createContext } from 'react';\n"
                "export const AppContext = createContext();\n"
                "export const AppProvider = ({ children }) => {\n"
                "  const login = async (email, password) => api.post('/auth/login', { email, password });\n"
                "  const register = async (email, password, full_name) => api.post('/auth/register', { email, password, full_name });\n"
                "  return <AppContext.Provider value={{ login, register }}>{children}</AppContext.Provider>;\n"
                "};\n"
            ),
            "frontend/src/pages/LoginPage.jsx": (
                "import React, { useContext } from 'react';\n"
                "import { AppContext } from '../contexts/AppContext';\n"
                "export default function LoginPage() {\n"
                "  const { login } = useContext(AppContext);\n"
                "  const onSubmit = () => login({ email, password });\n"
                "  return <form onSubmit={onSubmit} />;\n"
                "}\n"
            ),
            "frontend/src/pages/RegisterPage.jsx": (
                "import React, { useContext } from 'react';\n"
                "import { AppContext } from '../contexts/AppContext';\n"
                "export default function RegisterPage() {\n"
                "  const { register } = useContext(AppContext);\n"
                "  const onSubmit = () => register(formData);\n"
                "  return <form onSubmit={onSubmit} />;\n"
                "}\n"
            ),
        }
    )
    assert any("LoginPage.jsx" in i and "login({ email, password })" in i for i in issues)
    assert any("RegisterPage.jsx" in i and "register(formData)" in i for i in issues)

    # 2. Matching object AppContext.login(credentials) or positional setter login(token, user) -> clean
    clean_issues = _find_frontend_contract_issues(
        {
            "frontend/src/contexts/AppContext.jsx": (
                "import React, { createContext, useContext } from 'react';\n"
                "const AppContext = createContext(null);\n"
                "export const AppProvider = ({ children }) => {\n"
                "  const login = async ({ email, password }) => api.post('/auth/login', { email, password });\n"
                "  return <AppContext.Provider value={{ login }}>{children}</AppContext.Provider>;\n"
                "};\n"
                "export const useApp = () => useContext(AppContext);\n"
            ),
            "frontend/src/pages/LoginPage.jsx": (
                "import { useApp } from '../contexts/AppContext';\n"
                "export default function LoginPage() {\n"
                "  const { login } = useApp();\n"
                "  return () => login({ email, password });\n"
                "}\n"
            ),
        }
    )
    assert clean_issues == []

    # 3. Object AppContext.login({ email, password }) called with positional args -> flagged
    pos_issues = _find_frontend_contract_issues(
        {
            "frontend/src/contexts/AuthContext.jsx": (
                "import React, { createContext, useContext } from 'react';\n"
                "const AuthContext = createContext(null);\n"
                "export const AuthProvider = ({ children }) => {\n"
                "  const login = async ({ email, password }) => api.post('/auth/login', { email, password });\n"
                "  return <AuthContext.Provider value={{ login }}>{children}</AuthContext.Provider>;\n"
                "};\n"
                "export const useAuth = () => useContext(AuthContext);\n"
            ),
            "frontend/src/pages/LoginPage.jsx": (
                "import { useAuth } from '../contexts/AuthContext';\n"
                "export default function LoginPage() {\n"
                "  const { login } = useAuth();\n"
                "  return () => login(email, password);\n"
                "}\n"
            ),
        }
    )
    assert any("positional arguments" in i for i in pos_issues)

    # 4. Setter-style login(accessToken, userData) called with 2 positional args -> clean
    setter_issues = _find_frontend_contract_issues(
        {
            "frontend/src/contexts/AppContext.jsx": (
                "import React, { createContext, useContext } from 'react';\n"
                "const AppContext = createContext(null);\n"
                "export const AppProvider = ({ children }) => {\n"
                "  const login = (accessToken, userData) => setUser(userData);\n"
                "  return <AppContext.Provider value={{ login }}>{children}</AppContext.Provider>;\n"
                "};\n"
                "export const useApp = () => useContext(AppContext);\n"
            ),
            "frontend/src/pages/LoginPage.jsx": (
                "import { useApp } from '../contexts/AppContext';\n"
                "export default function LoginPage() {\n"
                "  const { login } = useApp();\n"
                "  return () => login(data.access_token, data.user);\n"
                "}\n"
            ),
        }
    )
    assert setter_issues == []
