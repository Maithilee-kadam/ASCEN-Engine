"""P0-4: Frontend Runtime and Styling Validation regression tests.

Covers negative fixtures from actual HMS 48-file defects:
- Nested BrowserRouter across main.jsx & App.jsx.
- Missing Tailwind dependencies and tailwind/postcss config files.
- CSS file never imported by entry point.
- Hardcoded dummy-token fake authentication.
- Missing navigation links across >2 pages.
- Unreachable page not wired into router.
- Login not calling auth API, logout not clearing state, bad ProtectedRoute.

And positive fixtures:
- Correctly configured React Router + Tailwind CSS + Auth UI + Navigation.
- Plain CSS project (does NOT require Tailwind).
- Blueprint example & stack rules alignment for plain CSS vs Tailwind.
- Integration with universal_verifier.verify() blocking completion on critical failures.
"""

import json

import pytest

from app.agent.project_builder import (
    _build_blueprint_example_for_stack,
    detect_project_stack,
    get_stack_rules,
    validate_frontend_runtime_and_styling,
)
from app.sandbox.universal_verifier import universal_verifier
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _make_positive_tailwind_app() -> dict[str, str]:
    return {
        "frontend/package.json": json.dumps({
            "name": "hms-fe",
            "dependencies": {
                "react": "^18.2.0",
                "react-dom": "^18.2.0",
                "react-router-dom": "^6.18.0",
                "axios": "^1.6.0",
            },
            "devDependencies": {
                "vite": "^5.0.0",
                "@vitejs/plugin-react": "^4.2.0",
                "tailwindcss": "^3.4.0",
                "postcss": "^8.4.0",
                "autoprefixer": "^10.4.0",
            },
        }),
        "frontend/vite.config.js": "export default {};",
        "frontend/tailwind.config.js": "export default { content: ['./src/**/*.{js,jsx}'] };",
        "frontend/postcss.config.js": "export default { plugins: { tailwindcss: {}, autoprefixer: {} } };",
        "frontend/index.html": "<!doctype html><html><body><div id='root'></div></body></html>",
        "frontend/src/index.css": "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n",
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
            "export const authService = { login: (c) => api.post('/auth/login', c) };\n"
        ),
        "frontend/src/context/AuthContext.jsx": (
            "import React, { createContext, useState } from 'react';\n"
            "import { authService } from '../services/api';\n"
            "const AuthContext = createContext(null);\n"
            "export function AuthProvider({ children }) {\n"
            "  const [user, setUser] = useState(null);\n"
            "  const login = async (creds) => { const r = await authService.login(creds); setUser(r.data.user); localStorage.setItem('token', r.data.token); };\n"
            "  const logout = () => { setUser(null); localStorage.removeItem('token'); };\n"
            "  return <AuthContext.Provider value={{ user, login, logout }}>{children}</AuthContext.Provider>;\n"
            "}\n"
        ),
        "frontend/src/components/Navbar.jsx": (
            "import React from 'react';\n"
            "import { Link } from 'react-router-dom';\n"
            "export default function Navbar() {\n"
            "  return <nav><Link to='/dashboard'>Dashboard</Link><Link to='/patients'>Patients</Link><Link to='/doctors'>Doctors</Link></nav>;\n"
            "}\n"
        ),
        "frontend/src/components/ProtectedRoute.jsx": (
            "import React from 'react';\n"
            "import { Navigate } from 'react-router-dom';\n"
            "export default function ProtectedRoute({ user, children }) { return user ? children : <Navigate to='/login' />; }\n"
        ),
        "frontend/src/pages/LoginPage.jsx": (
            "import React from 'react';\n"
            "import { authService } from '../services/api';\n"
            "export default function LoginPage() { const onSubmit = () => authService.login({}); return <form onSubmit={onSubmit} />; }\n"
        ),
        "frontend/src/pages/DashboardPage.jsx": "import React from 'react';\nexport default function DashboardPage() { return <div>Dashboard</div>; }\n",
        "frontend/src/pages/PatientsPage.jsx": "import React from 'react';\nexport default function PatientsPage() { return <div>Patients</div>; }\n",
        "frontend/src/pages/DoctorsPage.jsx": "import React from 'react';\nexport default function DoctorsPage() { return <div>Doctors</div>; }\n",
        "frontend/src/main.jsx": (
            "import React from 'react';\n"
            "import ReactDOM from 'react-dom/client';\n"
            "import './index.css';\n"
            "import App from './App.jsx';\n"
            "ReactDOM.createRoot(document.getElementById('root')).render(<App />);\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import { BrowserRouter, Routes, Route } from 'react-router-dom';\n"
            "import { AuthProvider } from './context/AuthContext.jsx';\n"
            "import Navbar from './components/Navbar.jsx';\n"
            "import ProtectedRoute from './components/ProtectedRoute.jsx';\n"
            "import LoginPage from './pages/LoginPage.jsx';\n"
            "import DashboardPage from './pages/DashboardPage.jsx';\n"
            "import PatientsPage from './pages/PatientsPage.jsx';\n"
            "import DoctorsPage from './pages/DoctorsPage.jsx';\n"
            "export default function App() {\n"
            "  return (<AuthProvider><BrowserRouter><Navbar /><Routes>"
            "<Route path='/login' element={<LoginPage />} />"
            "<Route path='/dashboard' element={<ProtectedRoute><DashboardPage /></ProtectedRoute>} />"
            "<Route path='/patients' element={<ProtectedRoute><PatientsPage /></ProtectedRoute>} />"
            "<Route path='/doctors' element={<ProtectedRoute><DoctorsPage /></ProtectedRoute>} />"
            "</Routes></BrowserRouter></AuthProvider>);\n"
            "}\n"
        ),
    }


def _by_check(res: dict, name: str) -> dict:
    for r in res["results"]:
        if r["check"] == name:
            return r
    raise AssertionError(f"Check '{name}' missing from {res['results']}")


def test_positive_tailwind_react_app_passes():
    res = validate_frontend_runtime_and_styling(_make_positive_tailwind_app())
    assert res["valid"] is True, f"Expected pass, got: {res['failed_results']}"
    assert res["summary"]["fail"] == 0
    assert _by_check(res, "react_router_no_nesting")["status"] == "PASS"
    assert _by_check(res, "css_imported")["status"] == "PASS"
    assert _by_check(res, "tailwind_config")["status"] == "PASS"
    assert _by_check(res, "auth_ui_login_api")["status"] == "PASS"
    assert _by_check(res, "auth_ui_logout_clears_state")["status"] == "PASS"
    assert _by_check(res, "auth_ui_protected_routes")["status"] == "PASS"
    assert _by_check(res, "navigation_present")["status"] == "PASS"
    assert _by_check(res, "pages_routed")["status"] == "PASS"
    assert _by_check(res, "jsx_undefined_components")["status"] == "PASS"


def test_jsx_undefined_component_check_catches_missing_badge_import():
    files = _make_positive_tailwind_app()
    files["frontend/src/pages/HomePage.jsx"] = (
        "import React from 'react';\n"
        "export default function HomePage() { return <div><Badge>New</Badge></div>; }\n"
    )
    res = validate_frontend_runtime_and_styling(files)
    chk = _by_check(res, "jsx_undefined_components")
    assert chk["status"] == "FAIL"
    assert "Badge" in chk["reason"]
    assert "HomePage.jsx" in chk["reason"]


def test_jsx_undefined_component_allows_dynamic_tag_alias_and_ts_generics():
    files = _make_positive_tailwind_app()
    files["frontend/src/components/AnimatedText.jsx"] = (
        "import React from 'react';\n"
        "export function AnimatedText({ text, tag: Tag = 'h1' }) { return <Tag>{text}</Tag>; }\n"
    )
    files["frontend/src/pages/Typed.tsx"] = (
        "import React, { useState } from 'react';\n"
        "export function Typed() { const [u] = useState<UserRecord | null>(null); return <div>{String(u)}</div>; }\n"
    )
    res = validate_frontend_runtime_and_styling(files)
    assert _by_check(res, "jsx_undefined_components")["status"] == "PASS"


def test_ensure_preview_router_basename_injects_safely_and_is_idempotent():
    from app.sandbox.universal_verifier import ensure_preview_router_basename

    files = {
        "frontend/src/main.jsx": (
            "import { BrowserRouter } from 'react-router-dom';\n"
            "root.render(<BrowserRouter><App /></BrowserRouter>);\n"
        ),
        "frontend/src/other.jsx": "<BrowserRouter basename='/custom'><App /></BrowserRouter>\n",
    }
    updated, changed = ensure_preview_router_basename(files)
    assert changed == ["frontend/src/main.jsx"]
    assert "basename=" in updated["frontend/src/main.jsx"]
    assert "/api\\/v1\\/workspaces\\/" in updated["frontend/src/main.jsx"]
    assert updated["frontend/src/other.jsx"] == files["frontend/src/other.jsx"]

    again, changed_again = ensure_preview_router_basename(updated)
    assert changed_again == []
    assert again == updated


def test_positive_plain_css_app_does_not_require_tailwind():
    files = _make_positive_tailwind_app()
    del files["frontend/tailwind.config.js"]
    del files["frontend/postcss.config.js"]
    files["frontend/src/index.css"] = "body { margin: 0; font-family: sans-serif; }\n.card { padding: 1rem; }\n"
    pkg = json.loads(files["frontend/package.json"])
    for dep in ("tailwindcss", "postcss", "autoprefixer"):
        pkg["devDependencies"].pop(dep, None)
    files["frontend/package.json"] = json.dumps(pkg)

    res = validate_frontend_runtime_and_styling(files)
    assert res["valid"] is True, f"Plain CSS app should not require Tailwind: {res['failed_results']}"
    assert _by_check(res, "tailwind_config")["status"] == "PASS"
    assert "Plain CSS" in _by_check(res, "tailwind_config")["reason"]


def test_negative_hms_48_frontend_defects_all_caught():
    files = _make_positive_tailwind_app()
    # 1. Nested BrowserRouter (both main.jsx and App.jsx)
    files["frontend/src/main.jsx"] = (
        "import React from 'react';\n"
        "import { BrowserRouter } from 'react-router-dom';\n"
        "import App from './App.jsx';\n"
        "export default () => <BrowserRouter><App /></BrowserRouter>;\n"
    )
    # 2. Missing Tailwind deps & config files
    del files["frontend/tailwind.config.js"]
    del files["frontend/postcss.config.js"]
    pkg = json.loads(files["frontend/package.json"])
    for dep in ("tailwindcss", "postcss", "autoprefixer"):
        pkg["devDependencies"].pop(dep, None)
    files["frontend/package.json"] = json.dumps(pkg)
    # 3. CSS not imported (main.jsx above omits import './index.css')
    # 4. Fake dummy-token & broken logout & non-API login
    files["frontend/src/context/AuthContext.jsx"] = (
        "export function AuthProvider({ children }) {\n"
        "  const login = (u) => { localStorage.setItem('token', 'dummy-token'); };\n"
        "  const logout = () => {};\n"
        "  return children;\n"
        "}\n"
    )
    files["frontend/src/pages/LoginPage.jsx"] = "export default function LoginPage() { return <form />; }\n"
    # 5. Missing navigation links
    files["frontend/src/components/Navbar.jsx"] = "export default function Navbar() { return <nav>Logo</nav>; }\n"
    # 6. Unreachable page not wired into App.jsx
    files["frontend/src/pages/BillingPage.jsx"] = "export default function BillingPage() { return <div>Billing</div>; }\n"
    # 7. Broken ProtectedRoute
    files["frontend/src/components/ProtectedRoute.jsx"] = "export default function ProtectedRoute({ children }) { return children; }\n"

    res = validate_frontend_runtime_and_styling(files)
    assert res["valid"] is False
    assert _by_check(res, "react_router_no_nesting")["status"] == "FAIL"
    assert _by_check(res, "css_imported")["status"] == "FAIL"
    assert _by_check(res, "tailwind_config")["status"] == "FAIL"
    assert _by_check(res, "auth_ui_no_fake_token")["status"] == "FAIL"
    assert _by_check(res, "auth_ui_login_api")["status"] == "FAIL"
    assert _by_check(res, "auth_ui_logout_clears_state")["status"] == "FAIL"
    assert _by_check(res, "auth_ui_protected_routes")["status"] == "FAIL"
    assert _by_check(res, "navigation_present")["status"] == "FAIL"
    assert _by_check(res, "pages_routed")["status"] == "FAIL"
    assert "frontend/src/pages/BillingPage.jsx" in _by_check(res, "pages_routed")["source_files"]


def test_blueprint_and_stack_rules_align_plain_css_vs_tailwind():
    stack = detect_project_stack("Create a Hospital Management System using React + Vite, Spring Boot and SQLite.")
    plain_bp, _ = _build_blueprint_example_for_stack(stack, use_tailwind=False)
    plain_paths = [f["path"] for f in plain_bp["required_files"]]
    assert "frontend/tailwind.config.js" not in plain_paths
    assert "frontend/postcss.config.js" not in plain_paths
    assert "tailwindcss" not in plain_bp["dependencies"]["node"]
    assert "plain CSS" in get_stack_rules(stack, "frontend", use_tailwind=False)

    tw_bp, _ = _build_blueprint_example_for_stack(stack, use_tailwind=True)
    tw_paths = [f["path"] for f in tw_bp["required_files"]]
    assert "frontend/tailwind.config.js" in tw_paths
    assert "frontend/postcss.config.js" in tw_paths
    for dep in ("tailwindcss", "postcss", "autoprefixer"):
        assert dep in tw_bp["dependencies"]["node"]
    assert "tailwind.config.js" in get_stack_rules(stack, "frontend", use_tailwind=True)


@pytest.mark.asyncio
async def test_universal_verifier_blocks_completion_on_frontend_runtime_failures():
    files = _make_positive_tailwind_app()
    files["frontend/src/main.jsx"] = (
        "import React from 'react';\n"
        "import { BrowserRouter } from 'react-router-dom';\n"
        "import App from './App.jsx';\n"
        "export default () => <BrowserRouter><App /></BrowserRouter>;\n"
    )
    report = await universal_verifier.verify(
        user_id="test-user",
        files=files,
        project_name="hms-broken-router",
        allow_network=False,
    )
    assert report["passed"] is False
    assert report["overall_status"] == "FAILED"
    failed_names = {c["name"] for c in report["failed_checks"]}
    assert "react_router_no_nesting" in failed_names
    assert "css_imported" in failed_names
