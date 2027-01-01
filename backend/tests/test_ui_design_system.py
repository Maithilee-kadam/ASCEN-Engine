from app.agent.project_builder import detect_project_stack, get_stack_rules
from app.agent.task_failover import _check_single_generated_file_quality
from app.agent.ui_design_system import (
    UI_DESIGN_TOKENS_CSS,
    build_ui_enhancement_rules,
    detect_ui_library_preference,
    get_curated_ui_components,
)


def test_default_react_vite_gets_design_tokens_and_reactbits_rules():
    goal = "Create a Library Management System using React, FastAPI, and SQLite."
    stack = detect_project_stack(goal)
    prefs = detect_ui_library_preference(goal, stack)
    assert prefs["use_gluestack"] is False
    assert prefs["use_reactbits_patterns"] is True

    rules = get_stack_rules(stack, "frontend", goal=goal)
    assert "gluestack-inspired design tokens" in rules
    assert "React Bits-style polish" in rules
    assert "prefers-reduced-motion" in rules
    assert "Do NOT install heavy WebGL" in rules


def test_tailwind_project_gets_tailwind_token_hint():
    goal = "Create a dashboard using React, Vite, and Tailwind CSS."
    stack = detect_project_stack(goal)
    rules = build_ui_enhancement_rules(goal, stack, use_tailwind=True)
    assert "Tailwind utility classes" in rules
    assert "React Bits-style polish" in rules


def test_explicit_gluestack_or_react_native_activates_gluestack_components():
    for prompt in (
        "Build a mobile app with React Native, Expo, and gluestack-ui.",
        "Create a dashboard using React with gluestack.",
    ):
        prefs = detect_ui_library_preference(prompt)
        assert prefs["use_gluestack"] is True
        rules = build_ui_enhancement_rules(prompt)
        assert "@gluestack-ui/themed" in rules
        assert "VStack" in rules and "HStack" in rules


def test_no_animations_opts_out_of_reactbits_motion():
    prompt = "Create a simple React app with no animations."
    prefs = detect_ui_library_preference(prompt)
    assert prefs["use_reactbits_patterns"] is False
    rules = build_ui_enhancement_rules(prompt)
    assert "React Bits-style polish" not in rules
    assert "gluestack-inspired design tokens" in rules


def test_curated_ui_components_and_css_pass_batch_quality_gates():
    components = get_curated_ui_components()
    assert len(components) == 3
    for path, content in components.items():
        issue = _check_single_generated_file_quality(path, content)
        assert issue is None, f"{path} failed quality gate: {issue}"
    css_issue = _check_single_generated_file_quality("frontend/src/index.css", UI_DESIGN_TOKENS_CSS)
    assert css_issue is None, css_issue


def test_inject_ui_starter_files_is_idempotent_and_preserves_tailwind():
    from app.agent.ui_design_system import inject_ui_starter_files

    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/main.jsx": "import './index.css';\n",
        "frontend/src/index.css": "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n",
    }
    out = inject_ui_starter_files(files, "Build a React dashboard", {"frontend": "react-vite"})
    assert "frontend/src/components/ui/SpotlightCard.jsx" in out
    assert "frontend/src/components/ui/AnimatedText.jsx" in out
    assert "frontend/src/components/ui/StatCard.jsx" in out
    assert out["frontend/src/index.css"].startswith("@tailwind base;")
    assert ".rb-spotlight-card" in out["frontend/src/index.css"]

    # Idempotent: running twice does not duplicate CSS utilities
    out2 = inject_ui_starter_files(out, "Build a React dashboard", {"frontend": "react-vite"})
    assert out2["frontend/src/index.css"].count(".rb-spotlight-card {") == 1


def test_blueprint_preview_endpoint_returns_editable_blueprint(client):
    from tests.conftest import register_and_login

    headers, _ = register_and_login(client, email="bpprev@example.com", name="BP Preview")

    r_chat = client.post("/api/v1/agent/blueprint-preview", json={"prompt": "What is Python?"}, headers=headers)
    assert r_chat.status_code == 200
    assert r_chat.json()["is_project_goal"] is False

    r_proj = client.post(
        "/api/v1/agent/blueprint-preview",
        json={
            "prompt": (
                "Create a complete Student Course Portal using React + Vite, FastAPI, and SQLite. "
                "Include login, registration, dashboard with statistics, course management, "
                "student enrollment, and progress tracking."
            )
        },
        headers=headers,
    )
    assert r_proj.status_code == 200
    data = r_proj.json()
    assert data["is_project_goal"] is True
    assert data["stack"]["frontend"] == "react-vite"
    assert data["stack"]["backend"] == "fastapi"
    assert data["ui_style"]["reactbits"] is True
    assert data["ui_style"]["gluestack"] is True
    paths = [f["path"] for f in data["required_files"]]
    assert "backend/app/routers/items.py" not in paths
    assert any("course" in p.lower() for p in paths if p.startswith("frontend/"))
    assert any("student" in p.lower() or "enrollment" in p.lower() for p in paths if p.startswith("frontend/"))
    assert any("progress" in p.lower() for p in paths if p.startswith("frontend/"))

    # The previewed blueprint itself MUST pass validate_blueprint_for_stack out of the box
    from app.agent.project_builder import detect_project_stack, validate_blueprint_for_stack

    prompt_txt = (
        "Create a complete Student Course Portal using React + Vite, FastAPI, and SQLite. "
        "Include login, registration, dashboard with statistics, course management, "
        "student enrollment, and progress tracking."
    )
    bp_check = {
        "required_files": data["required_files"],
        "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
        "dependencies": data["dependencies"],
    }
    val = validate_blueprint_for_stack(bp_check, detect_project_stack(prompt_txt), goal=prompt_txt)
    assert val["valid"] is True, val["issues"]


def test_official_reactbits_registry_injection_and_components_json(monkeypatch):
    import json
    from unittest.mock import MagicMock

    import app.agent.ui_design_system as uds

    uds._REGISTRY_CACHE.clear()

    def fake_get(url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        if "SpotlightCard-JS-TW" in url:
            resp.json.return_value = {
                "name": "SpotlightCard",
                "dependencies": [],
                "files": [
                    {"path": "SpotlightCard/SpotlightCard.jsx", "content": "export default function SpotlightCard() { return null; }\n"},
                ],
            }
        elif "BlurText-JS-TW" in url:
            resp.json.return_value = {
                "name": "BlurText",
                "dependencies": ["motion@^12.23.12"],
                "files": [
                    {"path": "BlurText/BlurText.jsx", "content": "export default function BlurText() { return null; }\n"},
                ],
            }
        else:
            resp.status_code = 404
        return resp

    monkeypatch.setattr(uds.httpx, "get", fake_get)

    files = {
        "frontend/package.json": json.dumps({"name": "demo", "dependencies": {"react": "^18.2.0", "tailwindcss": "^3.4.0"}}),
        "frontend/tailwind.config.js": "export default {};\n",
        "frontend/src/main.jsx": "import './index.css';\n",
        "frontend/src/index.css": "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n",
    }
    out = uds.inject_ui_starter_files(
        files,
        "Build a React Tailwind dashboard",
        {"frontend": "react-vite", "use_tailwind": True},
        fetch_official=True,
    )
    comp_cfg = json.loads(out["frontend/components.json"])
    assert comp_cfg["registries"]["@react-bits"] == "https://reactbits.dev/r/{name}.json"
    assert "frontend/src/components/reactbits/SpotlightCard/SpotlightCard.jsx" in out
    assert "frontend/src/components/reactbits/BlurText/BlurText.jsx" in out

    pkg = json.loads(out["frontend/package.json"])
    assert pkg["dependencies"]["motion"] == "^12.23.12"
    assert pkg["dependencies"]["react"] == "^18.2.0"

    # Security: invalid component names and variants are rejected before network fetch
    assert uds.fetch_reactbits_component("../evil") is None
    assert uds.fetch_reactbits_component("SpotlightCard", variant="BAD") is None


def test_jsx_tailwind_usage_auto_wires_tailwind_and_accent_color():
    import json

    from app.agent.project_builder import validate_frontend_runtime_and_styling
    from app.agent.ui_design_system import detect_jsx_tailwind_usage, inject_ui_starter_files

    broken_files = {
        "frontend/package.json": json.dumps({"name": "edu", "type": "module", "dependencies": {"react": "^18.2.0"}}),
        "frontend/src/main.jsx": "import './index.css';\n",
        "frontend/src/index.css": ":root { --bg: #0f172a; --surface: #1e293b; --text: #f8fafc; --border: #334155; --radius: 12px; }\n",
        "frontend/src/components/Navbar.jsx": (
            "export default function Navbar() {\n"
            "  return <nav className='sticky top-0 z-50 p-4 flex justify-between items-center px-8'>EduPortal</nav>;\n"
            "}\n"
        ),
        "frontend/src/pages/LoginPage.jsx": (
            "export default function LoginPage() {\n"
            "  return <div className='form-container'><form className='auth-form'><input type='email' /></form></div>;\n"
            "}\n"
        ),
    }

    # Static verifier MUST catch unstyled Tailwind utility classes in JSX before auto-wiring
    pre_check = validate_frontend_runtime_and_styling(broken_files)
    tw_pre = next(r for r in pre_check["results"] if r["check"] == "tailwind_config")
    assert tw_pre["status"] == "FAIL"
    assert "Navbar.jsx" in tw_pre["reason"]

    # detect_jsx_tailwind_usage finds Navbar.jsx and ignores plain CSS LoginPage.jsx
    hits = detect_jsx_tailwind_usage(broken_files)
    assert "frontend/src/components/Navbar.jsx" in hits
    assert "frontend/src/pages/LoginPage.jsx" not in hits

    # Auto-wiring repairs package.json, tailwind.config.js, postcss.config.js, and index.css
    fixed = inject_ui_starter_files(
        broken_files,
        "Create EduPortal with primary accent color Rose (#e11d48)",
        {"frontend": "react-vite"},
    )
    pkg = json.loads(fixed["frontend/package.json"])
    assert "tailwindcss" in pkg["devDependencies"]
    assert "postcss" in pkg["devDependencies"]
    assert "autoprefixer" in pkg["devDependencies"]
    assert "frontend/tailwind.config.js" in fixed
    assert "frontend/postcss.config.js" in fixed
    assert fixed["frontend/src/index.css"].startswith("@tailwind base;")
    assert ".auth-form" in fixed["frontend/src/index.css"]
    assert ".hero-section" in fixed["frontend/src/index.css"]
    assert "@layer components" in fixed["frontend/src/index.css"]

    # After auto-wiring, tailwind_config MUST PASS
    post_check = validate_frontend_runtime_and_styling(fixed)
    tw_post = next(r for r in post_check["results"] if r["check"] == "tailwind_config")
    assert tw_post["status"] == "PASS", tw_post


def test_accent_color_applied_when_no_root_exists():
    from app.agent.ui_design_system import inject_ui_starter_files

    files = {
        "frontend/package.json": '{"name": "demo", "dependencies": {"react": "^18.2.0"}}',
        "frontend/src/main.jsx": "import './index.css';\n",
    }
    out = inject_ui_starter_files(
        files,
        "Build a React dashboard with primary accent color Rose (#e11d48)",
        {"frontend": "react-vite"},
    )
    assert "--primary: #e11d48;" in out["frontend/src/index.css"]
    assert ".auth-form" in out["frontend/src/index.css"]


def test_web_gluestack_rules_forbid_rn_import_and_require_rendering_components():
    from app.agent.task_failover import _check_single_generated_file_quality
    from app.agent.ui_design_system import (
        GLUESTACK_COMPONENTS_JSX,
        build_ui_enhancement_rules,
        inject_ui_starter_files,
    )

    rules = build_ui_enhancement_rules("Build a React web portal with gluestack and React Bits", {"frontend": "react-vite"})
    assert "do NOT import `@gluestack-ui/themed`" in rules
    assert "https://gluestack.io/ui/docs/components/all-components" in rules
    assert "https://reactbits.dev/get-started/index" in rules
    assert "SpotlightCard" in rules and "AnimatedText" in rules and "StatCard" in rules
    assert "NEVER mix a dark `body`" in rules

    assert _check_single_generated_file_quality("frontend/src/components/gluestack/index.jsx", GLUESTACK_COMPONENTS_JSX) is None
    out = inject_ui_starter_files(
        {
            "frontend/package.json": '{"name": "demo", "dependencies": {"react": "^18.2.0"}}',
            "frontend/src/main.jsx": "import './index.css';\n",
        },
        "Build a React web app with gluestack and React Bits",
        {"frontend": "react-vite"},
    )
    gs = out["frontend/src/components/gluestack/index.jsx"]
    for symbol in (
        "Box", "VStack", "HStack", "Heading", "Text", "Button", "InputField",
        "FormControl", "FormControlLabelText", "FormControlHelper", "FormControlHelperText",
        "FormControlErrorText", "Card", "Badge", "Alert", "Progress", "ProgressFilledTrack", "Spinner",
    ):
        assert f"export function {symbol}" in gs
    assert "Do NOT import unlisted gluestack sub-components" in rules
    assert ".gs-vstack" in out["frontend/src/index.css"]


