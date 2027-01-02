from app.agent.project_builder import (
    detect_project_stack,
    extract_structured_requirements,
    validate_frontend_runtime_and_styling,
    validate_generated_modules,
)
from app.sandbox.universal_verifier import (
    ensure_nextjs_use_client,
    is_nextjs_app_router_project,
)


def _base_next_files() -> dict[str, str]:
    return {
        "package.json": '{"dependencies": {"next": "14.1.0", "react": "^18.2.0", "react-dom": "^18.2.0"}}',
        "src/app/layout.tsx": (
            "import './globals.css';\n"
            "export const metadata = { title: 'Test' };\n"
            "export default function RootLayout({ children }: { children: React.ReactNode }) {\n"
            "  return <html><body>{children}</body></html>;\n"
            "}\n"
        ),
        "src/app/globals.css": "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n",
        "tailwind.config.js": "module.exports = { content: ['./src/**/*.{ts,tsx}'] };\n",
        "postcss.config.js": "module.exports = { plugins: { tailwindcss: {}, autoprefixer: {} } };\n",
    }


def _find_check(res: dict, name: str) -> dict | None:
    return next((r for r in res["results"] if r["check"] == name), None)


def test_ensure_nextjs_use_client_fixes_interactive_components_only():
    files = {
        **_base_next_files(),
        "src/components/EmailModule.tsx": (
            "import React from 'react';\n"
            "export const EmailModule = ({ onChange }: { onChange: (v: string) => void }) => (\n"
            "  <input type='email' onChange={(e) => onChange(e.target.value)} />\n"
            ");\n"
        ),
        "src/components/AlreadyClient.tsx": "'use client';\nimport { useState } from 'react';\nexport const A = () => { useState(0); return null; };\n",
        "src/components/PureServer.tsx": "export const PureServer = () => <div>Hello</div>;\n",
        "src/app/page.tsx": "import { PureServer } from '@/components/PureServer';\nexport default function Page() { return <PureServer />; }\n",
        "src/app/api/auth/login/route.ts": "export async function POST() { return new Response('{}'); }\n",
        "src/app/mixed/page.tsx": (
            "import { useState } from 'react';\n"
            "export const metadata = { title: 'Bad' };\n"
            "export default function Mixed() { const [x] = useState(0); return <div>{x}</div>; }\n"
        ),
    }

    assert is_nextjs_app_router_project(files) is True
    updated, changed = ensure_nextjs_use_client(files)

    assert changed == ["src/components/EmailModule.tsx"]
    assert updated["src/components/EmailModule.tsx"].startswith("'use client';\n\n")
    assert updated["src/components/AlreadyClient.tsx"].startswith("'use client';")
    assert "use client" not in updated["src/app/layout.tsx"]
    assert "use client" not in updated["src/components/PureServer.tsx"]
    assert "use client" not in updated["src/app/api/auth/login/route.ts"]
    # Server-only export mixed with hook is left for static check to report
    assert "use client" not in updated["src/app/mixed/page.tsx"]

    fe_res = validate_frontend_runtime_and_styling(updated)
    uc_check = _find_check(fe_res, "nextjs_use_client")
    assert uc_check is not None and uc_check["status"] == "FAIL"
    assert "src/app/mixed/page.tsx" in uc_check["source_files"]
    assert "src/components/EmailModule.tsx" not in uc_check["source_files"]


def test_ensure_nextjs_use_client_noop_for_non_nextjs():
    files = {
        "package.json": '{"dependencies": {"react": "^18.2.0", "vite": "^5.0.0"}}',
        "src/App.jsx": "import { useState } from 'react'; export default function App() { useState(0); return <div />; }",
    }
    assert is_nextjs_app_router_project(files) is False
    updated, changed = ensure_nextjs_use_client(files)
    assert changed == []
    assert updated == files


def test_nextjs_api_routes_exist_check():
    missing_files = {
        **_base_next_files(),
        "src/app/login/page.tsx": (
            "'use client';\n"
            "export default function Login() {\n"
            "  const submit = () => fetch('/api/auth/login', { method: 'POST' });\n"
            "  return <button onClick={submit}>Login</button>;\n"
            "}\n"
        ),
    }
    res_fail = validate_frontend_runtime_and_styling(missing_files)
    api_fail = _find_check(res_fail, "nextjs_api_routes_exist")
    assert api_fail is not None and api_fail["status"] == "FAIL"
    assert "/api/auth/login" in api_fail["reason"]

    ok_files = {
        **missing_files,
        "src/app/api/auth/login/route.ts": "export async function POST() { return new Response('{}'); }\n",
    }
    res_ok = validate_frontend_runtime_and_styling(ok_files)
    api_ok = _find_check(res_ok, "nextjs_api_routes_exist")
    assert api_ok is not None and api_ok["status"] == "PASS"

    # Dynamic route segment support
    dyn_files = {
        **_base_next_files(),
        "src/app/items/page.tsx": (
            "'use client';\n"
            "export default function Items() {\n"
            "  const load = (id: string) => fetch(`/api/items/${id}`);\n"
            "  return <button onClick={() => load('1')}>Load</button>;\n"
            "}\n"
        ),
        "src/app/api/items/[id]/route.ts": "export async function GET() { return new Response('{}'); }\n",
    }
    res_dyn = validate_frontend_runtime_and_styling(dyn_files)
    api_dyn = _find_check(res_dyn, "nextjs_api_routes_exist")
    assert api_dyn is not None and api_dyn["status"] == "PASS"

    # Skipped when separate backend exists
    fullstack_files = {
        **missing_files,
        "backend/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    }
    res_fs = validate_frontend_runtime_and_styling(fullstack_files)
    assert _find_check(res_fs, "nextjs_api_routes_exist") is None


def test_ui_primitives_not_classified_as_crud_modules():
    goal = (
        "Create a simple, clean, and responsive webpage with Login and Register functionality.\n"
        "Requirements:\n"
        "- Email input\n"
        "- Password input\n"
        "- Remember me checkbox\n"
        "- Forgot password link\n"
        "- Submit button\n"
        "- Confirm Password input\n"
        "- Tech stack: Next.js\n"
    )
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    tokens = {m.token for m in reqs.modules}
    assert "submit" not in tokens
    assert "button" not in tokens
    assert "checkbox" not in tokens
    assert "tech" not in tokens

    # Real domain modules are still extracted
    real_goal = "Build a hospital app with:\n- Patient Management with complete CRUD.\n- Submit button"
    real_reqs = extract_structured_requirements(real_goal)
    real_tokens = {m.token for m in real_reqs.modules}
    assert "patient" in real_tokens
    assert "submit" not in real_tokens

    # Even if a UI primitive token is passed directly, validate_generated_modules skips CRUD checks on it
    files = {
        **_base_next_files(),
        "src/components/SubmitButton.tsx": "export const SubmitButton = () => <button type='submit'>Go</button>;\n",
    }
    val = validate_generated_modules(files, goal, stack)
    assert not any("SubmitButton.tsx" in iss for iss in (val.get("issues") or []))


def test_inject_ui_starter_files_adds_use_client_for_nextjs():
    from app.agent.ui_design_system import inject_ui_starter_files

    files = _base_next_files()
    out = inject_ui_starter_files(
        files,
        "Build a Next.js login page",
        {"frontend": "nextjs", "has_frontend": True},
        fetch_official=False,
    )
    assert out["src/components/gluestack/index.jsx"].startswith("'use client';")
    assert out["src/components/ui/SpotlightCard.jsx"].startswith("'use client';")
    fe_res = validate_frontend_runtime_and_styling(out)
    uc_check = _find_check(fe_res, "nextjs_use_client")
    assert uc_check is not None and uc_check["status"] == "PASS", uc_check


def test_prefer_warm_npm_install_rewrites_only_when_node_modules_exists(tmp_path):
    from app.sandbox.service_manager import _prefer_warm_npm_install

    # Cold workspace: keep npm ci as-is
    assert _prefer_warm_npm_install("npm ci && npm run dev", tmp_path, ".") == "npm ci && npm run dev"
    # Warm workspace: rewrite npm ci to npm install --no-audit --no-fund
    (tmp_path / "node_modules").mkdir()
    assert (
        _prefer_warm_npm_install("npm ci && npm run dev", tmp_path, ".")
        == "npm install --no-audit --no-fund && npm run dev"
    )
    # Leaves non-ci commands alone
    assert _prefer_warm_npm_install("npm run dev", tmp_path, ".") == "npm run dev"


def test_gluestack_primitives_excluded_from_crud_checks():
    from app.agent.project_builder import _FRONTEND_ONLY_MODULE_TOKENS

    for tok in ("formcontrol", "formcontrollabeltext", "formcont", "vstack", "hstack", "spotlightcard"):
        assert tok in _FRONTEND_ONLY_MODULE_TOKENS


def test_nextjs_auth_blueprint_preview_and_validation_end_to_end():
    from app.agent.project_builder import validate_blueprint_for_stack
    from app.api.agent import BlueprintPreviewRequest, preview_project_blueprint

    prompt = (
        "Create a simple, clean, and responsive Next.js App Router webpage with Login and Register "
        "functionality using TypeScript and Tailwind CSS.\n\n"
        "Requirements:\n"
        "- A centered card layout on the home page with toggle/tabs to switch between Login and Register forms.\n"
        "- Login form:\n"
        "  - Email input\n"
        "  - Password input (with show/hide toggle)\n"
        "  - Remember me checkbox\n"
        "  - Forgot password link\n"
        "  - Submit button\n"
        "- Register form:\n"
        "  - Full Name input\n"
        "  - Email input\n"
        "  - Password input (with show/hide toggle)\n"
        "  - Confirm Password input\n"
        "  - Submit button\n"
        "- Auth backend:\n"
        "  - Implement Next.js App Router API routes (POST /api/auth/register, POST /api/auth/login, and GET /api/auth/me) "
        "using an in-memory store with password hashing, or use localStorage cleanly so there are zero 404 requests.\n"
        "  - After login/register, redirect to a dashboard page showing \"Welcome, <user's name>\" and a Logout button.\n"
        "- Validation & UX:\n"
        "  - Client-side validation (required fields, valid email format, minimum 8-character password, matching confirm password).\n"
        "  - Inline error messages and loading state on the submit button.\n"
        "  - Add `'use client';` to every interactive component/page and keep component props consistent across files."
    )

    preview = preview_project_blueprint(BlueprintPreviewRequest(prompt=prompt), current_user=None)
    assert preview["is_project_goal"] is True
    assert "Next" not in preview["modules"]
    assert "Submit" not in preview["modules"]

    req_paths = [f["path"] for f in preview["required_files"]]
    assert not any(p.startswith("frontend/src/pages/") for p in req_paths), req_paths
    assert "src/app/page.tsx" in req_paths
    assert "src/app/login/page.tsx" in req_paths
    assert "src/app/register/page.tsx" in req_paths
    assert "src/app/dashboard/page.tsx" in req_paths

    stack = detect_project_stack(prompt)
    reqs = extract_structured_requirements(prompt, stack)
    bp = {
        "folders": ["src/app", "src/components", "src/lib"],
        "required_files": preview["required_files"],
        "dependencies": {"python": [], "node": ["next", "react", "react-dom", "typescript"]},
        "entry_points": {"frontend": "src/app/layout.tsx"},
        "api_endpoints": [],
        "contracts": [],
    }
    val = validate_blueprint_for_stack(bp, stack, goal=prompt, requirements=reqs)
    assert val["valid"] is True, val["issues"]


def test_layer1_repair_targets_execution_log_files_and_props_contracts():
    from app.agent.autonomous import _build_targeted_repair_prompt, _collect_repair_context_files

    files = {
        "src/components/SubmitButton.tsx": (
            "export interface SubmitButtonProps {\n"
            "  isLoading: boolean;\n"
            "  label: string;\n"
            "}\n"
            "export const SubmitButton = ({ isLoading, label }: SubmitButtonProps) => (\n"
            "  <button disabled={isLoading}>{label}</button>\n"
            ");\n"
        ),
        "src/app/register/page.tsx": (
            "'use client';\n"
            "import { SubmitButton } from '@/components/SubmitButton';\n"
            "export default function RegisterPage() {\n"
            "  return <SubmitButton loading={true}>Register</SubmitButton>;\n"
            "}\n"
        ),
    }
    report = {
        "failed_checks": [],
        "diagnosis": {"findings": [], "targeted_files": []},
        "execution_logs": [
            {
                "stage": "build",
                "label": "next build",
                "status": "failed",
                "stderr": "",
                "stdout": (
                    "Type error: Property 'loading' does not exist on type 'SubmitButtonProps'.\n"
                    "  at src/app/register/page.tsx:4:24\n"
                ),
            }
        ],
    }

    ctx = _collect_repair_context_files(report, files)
    ctx_paths = [p for p, _ in ctx]
    assert "src/app/register/page.tsx" in ctx_paths

    # Also test props contract injection when dependency is directly in context
    report["diagnosis"]["targeted_files"] = ["src/components/SubmitButton.tsx"]
    prompt_txt = _build_targeted_repair_prompt(
        "Fix build",
        report,
        files,
        attempt=1,
        max_attempts=3,
        blueprint=None,
    )
    assert "Property 'loading' does not exist" in prompt_txt
    assert "SubmitButtonProps" in prompt_txt
    assert "isLoading: boolean" in prompt_txt


def test_layer1_heuristic_fe_crud_advisory_only_when_build_passed():
    from app.agent.autonomous import _apply_requirement_coverage_check

    goal = "Build a React + Vite app with:\n- Patient Management with complete CRUD."
    stack = detect_project_stack(goal)
    files = {
        "package.json": '{"dependencies": {"react": "^18.2.0", "vite": "^5.0.0"}}',
        "src/pages/PatientPage.jsx": "export default function PatientPage() { return <div>Patients</div>; }\n",
    }

    # Build NOT EXECUTED -> stays blocking FAILED
    report_unbuilt = {"stages": {"static": "PASSED", "build": "NOT EXECUTED"}, "passed": True, "overall_status": "PASSED", "checks": [], "failed_checks": [], "issues": []}
    out_unbuilt = _apply_requirement_coverage_check(report_unbuilt, files, goal, stack)
    assert out_unbuilt["passed"] is False
    assert out_unbuilt["stages"]["static"] == "FAILED"

    # Build PASSED -> heuristic frontend.crud.* downgraded to advisory warning
    report_built = {"stages": {"static": "PASSED", "build": "PASSED"}, "passed": True, "overall_status": "PASSED", "checks": [], "failed_checks": [], "issues": []}
    out_built = _apply_requirement_coverage_check(report_built, files, goal, stack)
    assert out_built["passed"] is True
    assert out_built["stages"]["static"] == "PASSED"
    assert any(w.get("category") == "advisory_crud_heuristic" for w in (out_built.get("integration_warnings") or []))



