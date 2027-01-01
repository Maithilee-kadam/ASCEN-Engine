"""Phase 1 tests: Integration-aware verification & Coding Agent workflow."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.agent.coding_loop import CODING_LOOP_SYSTEM_PROMPT
from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.sandbox.universal_verifier import STATUS_PASSED, UniversalVerificationEngine
from app.services.project_intelligence import check_staged_integration


class _NoDockerRunner:
    def detect_availability(self):
        return {"available": False, "reason": "Docker mocked off"}

    async def execute_in_sandbox(self, **_kwargs):
        raise AssertionError("Static verify_staged must never invoke Docker execution")


def _react_base_files() -> dict[str, str]:
    return {
        "frontend/package.json": '{"name":"school-fe","dependencies":{"react":"^18.2.0","react-dom":"^18.2.0"}}',
        "frontend/src/main.jsx": (
            "import React from 'react';\n"
            "import ReactDOM from 'react-dom/client';\n"
            "import App from './App.jsx';\n"
            "ReactDOM.createRoot(document.getElementById('root')).render(<App />);\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "export default function App() { return <div>Home</div>; }\n"
        ),
        # Pre-existing unused component — must NEVER be reported!
        "frontend/src/components/LegacyBanner.jsx": (
            "export default function LegacyBanner() { return <div>Old</div>; }\n"
        ),
    }


def test_school_management_scenario_unwired_then_wired():
    base = _react_base_files()
    staged_unwired = dict(base)
    staged_unwired["frontend/src/components/Carousel.jsx"] = (
        "export default function Carousel() { return <div className='carousel' />; }\n"
    )
    staged_unwired["frontend/src/pages/LoginPage.jsx"] = (
        "export default function LoginPage() { return <form>Login</form>; }\n"
    )
    staged_unwired["frontend/src/context/AuthContext.jsx"] = (
        "import { createContext, useContext } from 'react';\n"
        "const AuthContext = createContext(null);\n"
        "export function AuthProvider({ children }) { return <AuthContext.Provider value={{}}>{children}</AuthContext.Provider>; }\n"
        "export function useAuth() { return useContext(AuthContext); }\n"
    )
    created = [
        "frontend/src/components/Carousel.jsx",
        "frontend/src/pages/LoginPage.jsx",
        "frontend/src/context/AuthContext.jsx",
    ]

    warnings = check_staged_integration(
        staged_unwired,
        created_paths=created,
        base_files=base,
        entry_points=["frontend/src/main.jsx"],
    )
    by_path = {w["file_path"]: w for w in warnings}
    assert by_path["frontend/src/components/Carousel.jsx"]["category"] == "unwired_component"
    assert by_path["frontend/src/pages/LoginPage.jsx"]["category"] == "unwired_page"
    assert by_path["frontend/src/context/AuthContext.jsx"]["category"] == "unwired_context"
    # Every warning must have full structured contract and warning severity
    for w in warnings:
        assert w["severity"] == "warning"
        assert set(w.keys()) >= {
            "file_path",
            "category",
            "severity",
            "message",
            "suggested_action",
            "related_entry_points",
        }
        assert w["related_entry_points"]
    # Pre-existing unused component MUST NOT be flagged
    assert "frontend/src/components/LegacyBanner.jsx" not in by_path

    # Now wire all three properly into App.jsx and verify warnings disappear
    staged_wired = dict(staged_unwired)
    staged_wired["frontend/src/App.jsx"] = (
        "import React from 'react';\n"
        "import Carousel from './components/Carousel.jsx';\n"
        "import LoginPage from './pages/LoginPage.jsx';\n"
        "import { AuthProvider } from './context/AuthContext.jsx';\n"
        "export default function App() {\n"
        "  return <AuthProvider><Carousel /><LoginPage /></AuthProvider>;\n"
        "}\n"
    )
    after = check_staged_integration(
        staged_wired,
        created_paths=created,
        base_files=base,
        entry_points=["frontend/src/main.jsx"],
    )
    assert after == []


def test_context_imported_without_provider_render_warns():
    base = _react_base_files()
    staged = dict(base)
    staged["frontend/src/context/AuthContext.jsx"] = (
        "import { createContext, useContext } from 'react';\n"
        "const AuthContext = createContext(null);\n"
        "export function AuthProvider({ children }) { return <AuthContext.Provider value={{}}>{children}</AuthContext.Provider>; }\n"
        "export function useAuth() { return useContext(AuthContext); }\n"
    )
    staged["frontend/src/App.jsx"] = (
        "import { useAuth } from './context/AuthContext.jsx';\n"
        "export default function App() { const a = useAuth(); return <div>{String(a)}</div>; }\n"
    )
    warnings = check_staged_integration(
        staged,
        created_paths=["frontend/src/context/AuthContext.jsx"],
        base_files=base,
    )
    assert len(warnings) == 1
    assert warnings[0]["category"] == "unwired_provider"


def test_barrel_exports_and_dynamic_imports_and_routes_not_flagged():
    base = _react_base_files()
    staged = dict(base)
    staged["frontend/src/components/Hero.jsx"] = "export function Hero() { return <section />; }\n"
    staged["frontend/src/components/index.js"] = "export { Hero } from './Hero.jsx';\n"
    staged["frontend/src/pages/SettingsPage.jsx"] = "export default function SettingsPage() { return <div />; }\n"
    staged["frontend/src/pages/AboutPage.jsx"] = "export default function AboutPage() { return <div />; }\n"
    staged["frontend/src/routes.jsx"] = (
        "import { lazy } from 'react';\n"
        "const SettingsPage = lazy(() => import('./pages/SettingsPage.jsx'));\n"
        "export const routes = [{ path: '/settings', element: <SettingsPage /> }, { path: '/about', component: 'AboutPage' }];\n"
    )
    staged["frontend/src/App.jsx"] = (
        "import { Hero } from './components';\n"
        "import { routes } from './routes.jsx';\n"
        "export default function App() { return <div><Hero />{routes.length}</div>; }\n"
    )
    created = [
        "frontend/src/components/Hero.jsx",
        "frontend/src/components/index.js",
        "frontend/src/pages/SettingsPage.jsx",
        "frontend/src/pages/AboutPage.jsx",
        "frontend/src/routes.jsx",
    ]
    warnings = check_staged_integration(staged, created_paths=created, base_files=base)
    assert warnings == []


def test_unregistered_and_registered_fastapi_routers():
    base = {
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    }
    staged_bad = dict(base)
    staged_bad["backend/app/api/items.py"] = (
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/items')\n"
        "@router.get('')\n"
        "def list_items(): return []\n"
    )
    w_bad = check_staged_integration(
        staged_bad,
        created_paths=["backend/app/api/items.py"],
        base_files=base,
        entry_points=["backend/app/main.py"],
    )
    assert len(w_bad) == 1
    assert w_bad[0]["category"] == "unregistered_router"

    staged_ok = dict(staged_bad)
    staged_ok["backend/app/main.py"] = (
        "from fastapi import FastAPI\n"
        "from app.api.items import router as items_router\n"
        "app = FastAPI()\n"
        "app.include_router(items_router)\n"
    )
    w_ok = check_staged_integration(
        staged_ok,
        created_paths=["backend/app/api/items.py"],
        base_files=base,
        entry_points=["backend/app/main.py"],
    )
    assert w_ok == []


def test_flask_blueprint_and_express_router_registration():
    # Flask
    fl_base = {"app.py": "from flask import Flask\napp = Flask(__name__)\n"}
    fl_bad = {**fl_base, "routes/users.py": "from flask import Blueprint\nbp = Blueprint('users', __name__)\n"}
    assert check_staged_integration(fl_bad, created_paths=["routes/users.py"], base_files=fl_base)[0]["category"] == "unregistered_blueprint"

    fl_ok = {
        "app.py": "from flask import Flask\nfrom routes.users import bp\napp = Flask(__name__)\napp.register_blueprint(bp)\n",
        "routes/users.py": fl_bad["routes/users.py"],
    }
    assert check_staged_integration(fl_ok, created_paths=["routes/users.py"], base_files=fl_base) == []

    # Express
    ex_base = {"server.js": "import express from 'express';\nconst app = express();\napp.listen(3000);\n"}
    ex_bad = {**ex_base, "routes/orders.js": "import { Router } from 'express';\nconst r = Router();\nexport default r;\n"}
    assert check_staged_integration(ex_bad, created_paths=["routes/orders.js"], base_files=ex_base)[0]["category"] == "unmounted_router"

    ex_ok = {
        "server.js": "import express from 'express';\nimport orders from './routes/orders.js';\nconst app = express();\napp.use('/orders', orders);\n",
        "routes/orders.js": ex_bad["routes/orders.js"],
    }
    assert check_staged_integration(ex_ok, created_paths=["routes/orders.js"], base_files=ex_base) == []


def test_spring_boot_component_scanning_respected():
    base = {
        "backend/src/main/java/com/school/system/SchoolApplication.java": (
            "package com.school.system;\n"
            "import org.springframework.boot.autoconfigure.SpringBootApplication;\n"
            "@SpringBootApplication\npublic class SchoolApplication {}\n"
        ),
    }
    staged_inside = {
        **base,
        "backend/src/main/java/com/school/system/controller/AuthController.java": (
            "package com.school.system.controller;\n"
            "@RestController\npublic class AuthController {}\n"
        ),
    }
    # Inside @SpringBootApplication package hierarchy — NO false warning!
    assert check_staged_integration(
        staged_inside,
        created_paths=["backend/src/main/java/com/school/system/controller/AuthController.java"],
        base_files=base,
    ) == []

    # Outside scan package — warns honestly
    staged_outside = {
        **base,
        "backend/src/main/java/org/other/AuthController.java": (
            "package org.other;\n"
            "@RestController\npublic class AuthController {}\n"
        ),
    }
    w_out = check_staged_integration(
        staged_outside,
        created_paths=["backend/src/main/java/org/other/AuthController.java"],
        base_files=base,
    )
    assert len(w_out) == 1
    assert w_out[0]["category"] == "outside_component_scan"


def test_false_positive_exclusions():
    base = _react_base_files()
    excluded_files = {
        "frontend/src/components/Button.test.jsx": "test('ok', () => {});\n",
        "frontend/src/types/user.d.ts": "export interface User { id: string; }\n",
        "frontend/src/models/Student.ts": "export interface Student { id: number; }\n",
        "backend/tests/test_api.py": "def test_ok(): pass\n",
        "backend/app/schemas/item.py": "class ItemSchema: pass\n",
        "backend/app/api/__init__.py": "",
        "frontend/vite.config.js": "export default {};\n",
        "docs/INTEGRATION.md": "# Notes\n",
    }
    staged = {**base, **excluded_files}
    warnings = check_staged_integration(staged, created_paths=list(excluded_files.keys()), base_files=base)
    assert warnings == []


def test_prompt_contains_integration_rules():
    assert "INTEGRATION & COMPLETION RULES" in CODING_LOOP_SYSTEM_PROMPT
    assert "integration_warnings" in CODING_LOOP_SYSTEM_PROMPT
    assert "entry points" in CODING_LOOP_SYSTEM_PROMPT.lower()
    assert "do NOT force every file directly into App.jsx" in CODING_LOOP_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_verify_staged_additive_warnings_do_not_fail_static_check():
    base = _react_base_files()
    overlay = WorkspaceOverlay(base_files=base)
    ws = SimpleNamespace(
        id="ws-int-1",
        user_id="u-1",
        name="school-test",
        profile_json={"entry_points": ["frontend/src/main.jsx"]},
    )
    verifier = UniversalVerificationEngine(runner=_NoDockerRunner())
    tool = WorkspaceToolExecutor(ws, overlay, user_id="u-1", verifier=verifier)

    # Create unwired component via propose_edit
    res_edit = await tool.execute(
        "propose_edit",
        {
            "path": "frontend/src/components/Carousel.jsx",
            "content": "export default function Carousel() { return <div>Slides</div>; }\n",
            "summary": "Add Carousel component",
        },
    )
    assert res_edit["ok"] is True
    assert res_edit["action"] == "create"

    # verify_staged remains passed=True while exposing additive integration_warnings
    ver = await tool.execute("verify_staged", {})
    assert ver["ok"] is True
    assert ver["passed"] is True
    assert ver["stages"]["static"] == STATUS_PASSED
    assert ver["failed_checks"] == []
    assert "integration_warnings" in ver
    assert len(ver["integration_warnings"]) == 1
    assert ver["integration_warnings"][0]["file_path"] == "frontend/src/components/Carousel.jsx"
    assert ver["integration_warnings"][0]["severity"] == "warning"
    assert overlay.verification_history[-1]["integration_warning_count"] == 1
    # Existing keys preserved
    for key in ("overall_status", "label", "runtime_verified", "stages", "stage_summary", "diagnosis", "issues", "failed_checks", "not_executed_reasons"):
        assert key in ver

    # Wire into App.jsx and verify warning clears
    await tool.execute(
        "replace_in_file",
        {
            "path": "frontend/src/App.jsx",
            "old_text": "export default function App() { return <div>Home</div>; }",
            "new_text": "import Carousel from './components/Carousel.jsx';\nexport default function App() { return <Carousel />; }",
            "summary": "Render Carousel in App.jsx",
        },
    )
    ver2 = await tool.execute("verify_staged", {})
    assert ver2["passed"] is True
    assert ver2["integration_warnings"] == []
    assert overlay.verification_history[-1]["integration_warning_count"] == 0


@pytest.mark.asyncio
async def test_verify_staged_required_failure_still_fails():
    base = {"app/main.py": "def ok(): return 1\n"}
    overlay = WorkspaceOverlay(base_files=base)
    ws = SimpleNamespace(id="ws-int-2", user_id="u-1", name="py-fail", profile_json={})
    verifier = UniversalVerificationEngine(runner=_NoDockerRunner())
    tool = WorkspaceToolExecutor(ws, overlay, user_id="u-1", verifier=verifier)

    await tool.execute("propose_edit", {"path": "app/bad.py", "content": "def broken(:\n", "summary": "Broken file"})
    ver = await tool.execute("verify_staged", {})
    assert ver["passed"] is False
    assert ver["overall_status"] == "FAILED"
    assert ver["diagnosis"]["primary_category"] == "syntax_error"
    assert "integration_warnings" in ver


@pytest.mark.asyncio
async def test_coding_loop_repair_prompts_on_integration_warning_then_discloses_unresolved(tmp_path):
    """If model creates unwired file, verifies, and stops, loop sends 1 bounded integration review turn
    and cleanly terminates + discloses the warning if left unchanged (no infinite loop)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.agent.coding_loop import CodingAgentLoop
    from app.database.models import CodeWorkspace, User
    from app.database.session import Base
    from app.integrations.base import ProviderChatResponse, ToolCall

    test_engine = create_engine(f"sqlite:///{tmp_path / 'test_int.db'}")
    TestSession = sessionmaker(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    db = TestSession()
    try:
        user = User(email="int_test@example.com", password_hash="x", full_name="Int Test")
        db.add(user)
        db.commit()
        db.refresh(user)
        ws = CodeWorkspace(
            user_id=user.id,
            name="int-loop-test",
            profile_json={"entry_points": ["frontend/src/main.jsx"]},
            file_manifest_json=[],
            conversation_history_json=[],
        )
        db.add(ws)
        db.commit()
        db.refresh(ws)

        base_files = _react_base_files()
        calls_seen = {"count": 0}

        async def _fake_route_with_tools(*_args, **_kwargs):
            calls_seen["count"] += 1
            if calls_seen["count"] == 1:
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="mock-1",
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="propose_edit",
                            arguments={
                                "path": "frontend/src/components/Carousel.jsx",
                                "content": "export default function Carousel() { return <div />; }\n",
                                "summary": "Add Carousel",
                            },
                        )
                    ],
                )
            if calls_seen["count"] == 2:
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="mock-1",
                    tool_calls=[ToolCall(id="c2", name="verify_staged", arguments={})],
                )
            # Both turn 3 and turn 4 (after integration review prompt) stop without wiring
            return ProviderChatResponse(content="Created Carousel.jsx.", provider="mock", model_id="mock-1")

        fake_router = SimpleNamespace(
            route_with_tools=_fake_route_with_tools,
            tracker=SimpleNamespace(
                get_task_token_totals=lambda *_a, **_kw: {
                    "total_tokens": 0,
                    "turn_count": 0,
                    "tokens_thinking": 0,
                    "tokens_cached": 0,
                },
                get_user_daily_tokens=lambda *_a, **_kw: 0,
            ),
        )
        fake_ws_svc = SimpleNamespace(
            read_all_files=lambda _ws: dict(base_files),
            resolve_workspace_file=lambda _uid, _wid, rel: (rel, tmp_path / rel),
            get_project_summary=lambda _ws, max_tree_lines=80: {
                "summary": "React app",
                "entry_points": ["frontend/src/main.jsx"],
                "tree": "frontend/src/App.jsx",
            },
            sync_active_chat=lambda *_a, **_kw: None,
            save_staged_changes=lambda *_a, **_kw: None,
        )
        loop = CodingAgentLoop(
            router=fake_router,
            ws_service=fake_ws_svc,
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
        )
        with patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None):
            with patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None):
                result = await loop.run(
                    db,
                    ws=ws,
                    user_id=user.id,
                    instruction="Add a Carousel component",
                    max_turns_override=8,
                    max_repairs_override=2,
                )

        # Turn 1 edit, Turn 2 verify, Turn 3 stop -> triggers 1 bounded review turn (Turn 4) -> stall guard stops
        assert result["repair_attempts"] == 1
        assert calls_seen["count"] == 4
        assert "Integration warnings (1)" in result["message"]
        assert "Carousel.jsx" in result["message"]
    finally:
        db.close()
