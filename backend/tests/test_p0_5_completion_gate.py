"""P0-5: Strict Project Completion Gate regression tests.

Covers:
1. Missing CORS configuration in full-stack projects fails as required.
2. Missing / hardcoded Spring Boot datasource config fails as required (and NOT on React-only apps).
3. Expanded placeholder detection: dummy-token, mock-token, fake-token, empty handlers, return-null stubs.
4. Required checks returning NOT_VERIFIABLE block completion & produce NEEDS_REVIEW.
5. UNCOMPILED and PARTIALLY_VERIFIED statuses are distinct and never marked fully_verified.
6. Private routes not wrapped in ProtectedRoute/PrivateRoute/RequireAuth fail.
7. Unused logout() defined in AuthContext fails.
8. VERIFICATION_REPORT.md contains all 6 distinct sections.
9. Successful FULLY_VERIFIED project passes cleanly.
"""

import json

import pytest

from app.agent.autonomous import evaluate_completion_gate
from app.sandbox.universal_verifier import (
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_FAILED,
    VERIFICATION_FULLY_VERIFIED,
    VERIFICATION_NEEDS_REVIEW,
    VERIFICATION_UNCOMPILED,
    render_verification_report_markdown,
    universal_verifier,
)
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _make_clean_fullstack_spring_react() -> dict[str, str]:
    return {
        "backend/pom.xml": (
            "<project><dependencies>"
            "<dependency><artifactId>spring-boot-starter-web</artifactId></dependency>"
            "<dependency><artifactId>spring-boot-starter-data-jpa</artifactId></dependency>"
            "<dependency><artifactId>sqlite-jdbc</artifactId></dependency>"
            "</dependencies></project>"
        ),
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:sqlite:app.db\n",
        "backend/src/main/java/com/app/Application.java": (
            "package com.app;\n"
            "@SpringBootApplication\npublic class Application {\n"
            "  public void addCorsMappings(CorsRegistry r) { r.addMapping(\"/api/**\"); }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/controller/ItemController.java": (
            "package com.app.controller;\n"
            "@RestController\n@RequestMapping(\"/api/items\")\n"
            "public class ItemController {\n"
            "  @GetMapping\n  public List<String> all() { return List.of(\"a\"); }\n"
            "}\n"
        ),
        "frontend/package.json": json.dumps({
            "name": "app-fe",
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0", "react-router-dom": "^6.18.0"},
            "devDependencies": {"vite": "^5.0.0"},
        }),
        "frontend/src/index.css": "body { margin: 0; }\n",
        "frontend/src/services/api.js": "export const getItems = () => fetch('/api/items');\n",
        "frontend/src/context/AuthContext.jsx": (
            "import React, { createContext, useState } from 'react';\n"
            "export const AuthContext = createContext(null);\n"
            "export function AuthProvider({ children }) {\n"
            "  const [user, setUser] = useState(null);\n"
            "  const login = async (c) => { const r = await fetch('/api/auth/login', { method: 'POST' }); setUser(r); };\n"
            "  const logout = () => { setUser(null); localStorage.removeItem('token'); };\n"
            "  return <AuthContext.Provider value={{ user, login, logout }}>{children}</AuthContext.Provider>;\n"
            "}\n"
        ),
        "frontend/src/components/ProtectedRoute.jsx": (
            "import React from 'react';\n"
            "import { Navigate } from 'react-router-dom';\n"
            "export default function ProtectedRoute({ user, children }) { return user ? children : <Navigate to='/login' />; }\n"
        ),
        "frontend/src/components/Navbar.jsx": (
            "import React from 'react';\n"
            "import { Link } from 'react-router-dom';\n"
            "export default function Navbar({ logout }) { return <nav><Link to='/dashboard'>Dash</Link><Link to='/items'>Items</Link><button onClick={() => logout()}>Out</button></nav>; }\n"
        ),
        "frontend/src/pages/LoginPage.jsx": "import React from 'react';\nexport default function LoginPage() { return <form />; }\n",
        "frontend/src/pages/DashboardPage.jsx": "import React from 'react';\nexport default function DashboardPage() { return <div />; }\n",
        "frontend/src/pages/ItemsPage.jsx": "import React from 'react';\nexport default function ItemsPage() { return <div />; }\n",
        "frontend/src/main.jsx": (
            "import React from 'react';\nimport './index.css';\nimport App from './App.jsx';\nexport default App;\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import { BrowserRouter, Routes, Route } from 'react-router-dom';\n"
            "import { AuthProvider } from './context/AuthContext.jsx';\n"
            "import ProtectedRoute from './components/ProtectedRoute.jsx';\n"
            "import Navbar from './components/Navbar.jsx';\n"
            "import LoginPage from './pages/LoginPage.jsx';\n"
            "import DashboardPage from './pages/DashboardPage.jsx';\n"
            "import ItemsPage from './pages/ItemsPage.jsx';\n"
            "export default function App() {\n"
            "  return (<AuthProvider><BrowserRouter><Navbar /><Routes>"
            "<Route path='/login' element={<LoginPage />} />"
            "<Route path='/dashboard' element={<ProtectedRoute><DashboardPage /></ProtectedRoute>} />"
            "<Route path='/items' element={<ProtectedRoute><ItemsPage /></ProtectedRoute>} />"
            "</Routes></BrowserRouter></AuthProvider>);\n"
            "}\n"
        ),
    }


def _check_map(report: dict) -> dict[str, dict]:
    return {c["name"]: c for c in report["checks"]}


@pytest.mark.asyncio
async def test_missing_cors_fails_required_for_fullstack():
    files = _make_clean_fullstack_spring_react()
    files["backend/src/main/java/com/app/Application.java"] = "package com.app;\n@SpringBootApplication\npublic class Application {}\n"
    rep = await universal_verifier.verify(user_id="u1", files=files, project_name="no-cors")
    cm = _check_map(rep)
    assert cm["cors_configured"]["passed"] is False
    assert cm["cors_configured"]["required"] is True
    assert rep["overall_status"] == "FAILED"
    assert rep["verification_status"] == VERIFICATION_FAILED
    assert rep["passed"] is False


@pytest.mark.asyncio
async def test_missing_spring_datasource_fails_required_but_not_on_react_only():
    files = _make_clean_fullstack_spring_react()
    files["backend/src/main/resources/application.properties"] = "server.port=8080\n"
    rep = await universal_verifier.verify(user_id="u1", files=files, project_name="no-ds")
    cm = _check_map(rep)
    assert cm["spring_datasource_config"]["passed"] is False
    assert cm["spring_datasource_config"]["required"] is True
    assert rep["verification_status"] == VERIFICATION_FAILED

    react_only = {
        "package.json": json.dumps({"name": "ro", "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"}, "devDependencies": {"vite": "^5.0.0"}}),
        "index.html": "<html><body><div id='root'></div></body></html>",
        "src/index.css": "body { margin: 0; }\n",
        "src/main.jsx": "import React from 'react'; import './index.css'; import App from './App.jsx'; export default App;\n",
        "src/App.jsx": "import React from 'react'; export default function App() { return <h1>Hi</h1>; }\n",
    }
    rep_ro = await universal_verifier.verify(user_id="u1", files=react_only, project_name="react-only")
    assert "spring_datasource_config" not in _check_map(rep_ro)


@pytest.mark.asyncio
async def test_expanded_placeholder_and_stub_detection_blocks_completion():
    files = _make_clean_fullstack_spring_react()
    files["backend/src/main/java/com/app/service/ItemService.java"] = (
        "package com.app.service;\n"
        "public class ItemService {\n"
        "  public Object update(Long id, Object d) {\n"
        "    return null;\n"
        "  }\n"
        "}\n"
    )
    files["frontend/src/context/AuthContext.jsx"] = files["frontend/src/context/AuthContext.jsx"].replace(
        "localStorage.removeItem('token');",
        "localStorage.setItem('token', 'dummy-token'); localStorage.removeItem('token');",
    )
    rep = await universal_verifier.verify(user_id="u1", files=files, project_name="stubs")
    cm = _check_map(rep)
    assert cm["no_placeholders"]["passed"] is False
    assert cm["no_placeholders"]["required"] is True
    assert "ItemService.java" in cm["no_placeholders"]["detail"]
    assert "AuthContext.jsx" in cm["no_placeholders"]["detail"]
    assert rep["verification_status"] == VERIFICATION_FAILED


@pytest.mark.asyncio
async def test_unprotected_private_routes_and_unused_logout_fail():
    files = _make_clean_fullstack_spring_react()
    files["frontend/src/components/Navbar.jsx"] = (
        "import React from 'react';\nimport { Link } from 'react-router-dom';\n"
        "export default function Navbar() { return <nav><Link to='/dashboard'>Dash</Link><Link to='/items'>Items</Link></nav>; }\n"
    )
    files["frontend/src/App.jsx"] = files["frontend/src/App.jsx"].replace(
        "<ProtectedRoute><DashboardPage /></ProtectedRoute>",
        "<DashboardPage />",
    )
    rep = await universal_verifier.verify(user_id="u1", files=files, project_name="auth-gaps")
    cm = _check_map(rep)
    assert cm["auth_logout_used_in_ui"]["passed"] is False
    assert cm["auth_private_routes_protected"]["passed"] is False
    assert "/dashboard" in cm["auth_private_routes_protected"]["detail"]
    assert rep["verification_status"] == VERIFICATION_FAILED


def test_not_verifiable_required_check_blocks_completion_and_uncompiled_blocked_when_strict():
    report_nv = {
        "overall_status": "FAILED",
        "verification_status": VERIFICATION_NEEDS_REVIEW,
        "passed": False,
        "stages": {"static": STATUS_PASSED, "build": STATUS_NOT_EXECUTED},
        "checks": [
            {"name": "backend_check", "status": "NOT_VERIFIABLE", "passed": False, "required": True, "detail": "unsupported"},
        ],
        "issues": [],
        "completeness_summary": {},
    }
    blockers = evaluate_completion_gate(report_nv)
    assert any("not verifiable" in b.lower() for b in blockers)
    assert any("NEEDS_REVIEW" in b for b in blockers)

    report_uncompiled = {
        "overall_status": "PARTIALLY VERIFIED",
        "verification_status": VERIFICATION_UNCOMPILED,
        "passed": True,
        "stages": {"static": STATUS_PASSED, "build": STATUS_NOT_EXECUTED},
        "checks": [{"name": "static_ok", "status": STATUS_PASSED, "passed": True, "required": True, "detail": "ok"}],
        "issues": [],
        "completeness_summary": {},
    }
    strict_blockers = evaluate_completion_gate(report_uncompiled, require_full_verification=True)
    assert any("UNCOMPILED" in b for b in strict_blockers)


@pytest.mark.asyncio
async def test_uncompiled_status_when_docker_unavailable_and_report_sections():
    rep = await universal_verifier.verify(
        user_id="u1",
        files=_make_clean_fullstack_spring_react(),
        project_name="hms-uncompiled",
    )
    assert rep["verification_status"] == VERIFICATION_UNCOMPILED
    assert rep["fully_verified"] is False
    assert rep["stages"]["static"] == STATUS_PASSED
    assert rep["stages"]["build"] == STATUS_NOT_EXECUTED

    md = render_verification_report_markdown(rep)
    for section in (
        "**Verification Status:** UNCOMPILED",
        "## Static Checks Executed",
        "## Build / Tests Executed",
        "## Build / Tests Skipped",
        "## Critical Failures",
        "## Unverified Requirements",
        "## Completion Blockers",
    ):
        assert section in md, f"Missing '{section}' in VERIFICATION_REPORT.md"


def test_fully_verified_report_passes_strict_completion_gate():
    report_full = {
        "overall_status": "FULLY VERIFIED",
        "verification_status": VERIFICATION_FULLY_VERIFIED,
        "passed": True,
        "fully_verified": True,
        "stages": {
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED,
            "dependencies": STATUS_PASSED,
            "build": STATUS_PASSED,
            "tests": STATUS_PASSED,
            "runtime": STATUS_PASSED,
        },
        "checks": [
            {"name": "security_scan", "status": STATUS_PASSED, "passed": True, "required": True, "detail": "ok"},
        ],
        "issues": [],
        "completeness_summary": {},
    }
    assert evaluate_completion_gate(report_full, require_full_verification=True) == []
