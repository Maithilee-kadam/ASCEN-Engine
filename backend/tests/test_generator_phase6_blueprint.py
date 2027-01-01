"""Generator Phase 6 tests: Blueprint completeness, validation, correction retry & enrichment."""

import json

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.project_builder import (
    _merge_blueprints,
    build_blueprint_correction_prompt,
    build_project_plan_prompt,
    enrich_blueprint_with_missing,
    infer_layer_for_path,
    parse_project_blueprint,
    plan_generation_batches,
    validate_blueprint_for_stack,
)
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from tests.conftest import MockAIProvider
from app.sandbox.universal_verifier import universal_verifier
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


_FULLSTACK_STACK = {
    "slug": "commerce-web",
    "category": "fullstack",
    "languages": ["python", "javascript"],
    "frontend": "react-vite",
    "backend": "fastapi",
    "databases": ["sqlite"],
    "ai_ml": [],
    "has_frontend": True,
    "has_backend": True,
    "is_fullstack": True,
    "is_spring_react": False,
}

# Exact defective 4-file blueprint reproduced from the isolated UI test
_DEFECTIVE_4FILE_BP = {
    "folders": [
        "backend/app/models",
        "backend/app/routers",
        "backend/app/schemas",
        "frontend/src/components",
        "frontend/src/pages",
        "frontend/src/services",
    ],
    "required_files": [
        {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "App init"},
        {"path": "backend/.env.example", "layer": "backend_core", "purpose": "Env template"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Root app"},
        {"path": "frontend/src/services/api.js", "layer": "frontend_ui", "purpose": "Axios client"},
    ],
    "dependencies": {
        "python": ["fastapi", "uvicorn", "sqlalchemy"],
        "node": ["react", "react-router-dom", "axios"],
    },
    "entry_points": {},
    "api_endpoints": [{"method": "GET", "path": "/api/products"}],
    "contracts": [],
}

_COMPLETE_ECOM_BP = {
    "folders": [
        "backend/app/models",
        "backend/app/schemas",
        "backend/app/services",
        "backend/app/routers",
        "frontend/src/services",
        "frontend/src/contexts",
        "frontend/src/components",
        "frontend/src/pages",
    ],
    "required_files": [
        {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "Python deps"},
        {"path": "backend/.env.example", "layer": "backend_core", "purpose": "Env template"},
        {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "Settings"},
        {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "SQLite session"},
        {"path": "backend/app/models/entities.py", "layer": "backend_core", "purpose": "ORM models"},
        {"path": "backend/app/schemas/schemas.py", "layer": "backend_core", "purpose": "Pydantic schemas"},
        {"path": "backend/app/services/auth_service.py", "layer": "backend_services", "purpose": "Auth logic"},
        {"path": "backend/app/services/product_service.py", "layer": "backend_services", "purpose": "Product logic"},
        {"path": "backend/app/routers/auth.py", "layer": "backend_entry", "purpose": "Auth router"},
        {"path": "backend/app/routers/products.py", "layer": "backend_entry", "purpose": "Products router"},
        {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "FastAPI app"},
        {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node deps"},
        {"path": "frontend/vite.config.js", "layer": "frontend_core", "purpose": "Vite config"},
        {"path": "frontend/index.html", "layer": "frontend_core", "purpose": "HTML entry"},
        {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "React root"},
        {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "API client"},
        {"path": "frontend/src/contexts/AuthContext.jsx", "layer": "frontend_core", "purpose": "Auth state"},
        {"path": "frontend/src/index.css", "layer": "frontend_ui", "purpose": "Global CSS"},
        {"path": "frontend/src/components/Navbar.jsx", "layer": "frontend_ui", "purpose": "Navbar"},
        {"path": "frontend/src/pages/HomePage.jsx", "layer": "frontend_ui", "purpose": "Home page"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Root component"},
        {"path": "README.md", "layer": "docs", "purpose": "Setup docs"},
    ],
    "dependencies": {
        "python": ["fastapi", "uvicorn", "sqlalchemy", "pydantic-settings"],
        "node": ["react", "react-dom", "react-router-dom", "axios", "vite"],
    },
    "entry_points": {
        "backend": "backend/app/main.py",
        "frontend": "frontend/src/main.jsx",
    },
    "api_endpoints": [{"method": "GET", "path": "/api/products"}],
    "contracts": ["frontend/src/services/api.js matches FastAPI /api routes"],
}


def test_build_project_plan_prompt_lists_complete_fullstack_categories():
    prompt = build_project_plan_prompt("Build e-commerce store with React Vite FastAPI SQLite", _FULLSTACK_STACK)
    for token in (
        "backend/requirements.txt",
        "backend/app/main.py",
        "backend/app/database.py",
        "models",
        "schemas",
        "auth",
        "services",
        "routers",
        "frontend/package.json",
        "frontend/index.html",
        "frontend/src/main.jsx",
        "frontend/src/App.jsx",
        "frontend/src/services/api.js",
        "contexts",
        "components",
        "pages",
        "index.css",
        "vite.config.js",
        "README.md",
        "BLUEPRINT_JSON",
    ):
        assert token.lower() in prompt.lower(), f"Missing prompt token: {token}"


def test_defective_4file_blueprint_is_rejected_with_exact_missing_categories():
    val = validate_blueprint_for_stack(_DEFECTIVE_4FILE_BP, _FULLSTACK_STACK)
    assert val["valid"] is False
    cats = set(val["missing_categories"])
    for expected in (
        "backend_manifest",
        "database_config",
        "backend_routers",
        "backend_services",
        "frontend_manifest",
        "frontend_entrypoint",
        "frontend_ui_components",
        "entry_points",
    ):
        assert expected in cats, f"Expected missing category {expected}, got {cats}"
    assert "frontend_pages" in val["recommended_categories"]
    assert "frontend_index_html" in val["recommended_categories"]
    assert val["missing_entry_points"]["backend"] == "backend/app/main.py"
    assert val["missing_entry_points"]["frontend"] == "frontend/src/main.jsx"


def test_individual_missing_items_detected_precisely():
    def _without(predicate):
        bp = json.loads(json.dumps(_COMPLETE_ECOM_BP))
        bp["required_files"] = [f for f in bp["required_files"] if not predicate(f["path"])]
        return bp

    # Missing requirements.txt
    v = validate_blueprint_for_stack(_without(lambda p: p == "backend/requirements.txt"), _FULLSTACK_STACK)
    assert not v["valid"] and "backend_manifest" in v["missing_categories"]

    # Missing package.json
    v = validate_blueprint_for_stack(_without(lambda p: p == "frontend/package.json"), _FULLSTACK_STACK)
    assert not v["valid"] and "frontend_manifest" in v["missing_categories"]

    # Missing backend entry point
    v = validate_blueprint_for_stack(_without(lambda p: p == "backend/app/main.py"), _FULLSTACK_STACK)
    assert not v["valid"] and "backend_entrypoint" in v["missing_categories"]

    # Missing frontend entry point
    v = validate_blueprint_for_stack(_without(lambda p: p == "frontend/src/main.jsx"), _FULLSTACK_STACK)
    assert not v["valid"] and "frontend_entrypoint" in v["missing_categories"]

    # Empty entry_points
    bp_empty_ep = json.loads(json.dumps(_COMPLETE_ECOM_BP))
    bp_empty_ep["entry_points"] = {}
    v = validate_blueprint_for_stack(bp_empty_ep, _FULLSTACK_STACK)
    assert not v["valid"] and "entry_points" in v["missing_categories"]
    assert v["missing_entry_points"] == {
        "backend": "backend/app/main.py",
        "frontend": "frontend/src/main.jsx",
    }

    # Missing routers, database, components, and pages
    bp_missing_layers = _without(
        lambda p: "/routers/" in p or p.endswith("database.py") or "/components/" in p or "/pages/" in p
    )
    v = validate_blueprint_for_stack(bp_missing_layers, _FULLSTACK_STACK)
    assert not v["valid"]
    assert "backend_routers" in v["missing_categories"]
    assert "database_config" in v["missing_categories"]
    assert "frontend_ui_components" in v["missing_categories"]
    assert "frontend_pages" in v["recommended_categories"]


def test_complete_blueprint_passes_validation_and_batches_correctly():
    val = validate_blueprint_for_stack(_COMPLETE_ECOM_BP, _FULLSTACK_STACK)
    assert val["valid"] is True
    assert val["issues"] == []
    assert val["missing_files"] == []
    assert val["missing_entry_points"] == {}

    # frontend/src/services/api.js must be classified in frontend_core (before frontend_ui)
    assert infer_layer_for_path("frontend/src/services/api.js") == "frontend_core"

    be_batches = plan_generation_batches(_COMPLETE_ECOM_BP, "backend")
    fe_batches = plan_generation_batches(_COMPLETE_ECOM_BP, "frontend")
    assert "backend/requirements.txt" in be_batches[0]["target_files"]
    assert "backend/app/database.py" in be_batches[0]["target_files"]
    assert "backend/app/main.py" in be_batches[2]["target_files"]
    assert "frontend/package.json" in fe_batches[0]["target_files"]
    assert "frontend/src/main.jsx" in fe_batches[0]["target_files"]
    assert "frontend/src/services/api.js" in fe_batches[0]["target_files"]
    assert "frontend/src/App.jsx" in fe_batches[1]["target_files"]


def test_enrichment_and_merge_are_duplicate_free():
    val = validate_blueprint_for_stack(_DEFECTIVE_4FILE_BP, _FULLSTACK_STACK)
    enriched = enrich_blueprint_with_missing(_DEFECTIVE_4FILE_BP, val)
    paths = [f["path"] for f in enriched["required_files"]]
    assert len(paths) == len(set(paths)), "Duplicate paths found after enrichment"
    assert len(enriched["folders"]) == len(set(enriched["folders"])), "Duplicate folders found"
    assert validate_blueprint_for_stack(enriched, _FULLSTACK_STACK)["valid"] is True

    # Calling merge twice yields zero duplicates
    merged = _merge_blueprints(enriched, _COMPLETE_ECOM_BP)
    m_paths = [f["path"] for f in merged["required_files"]]
    assert len(m_paths) == len(set(m_paths))
    assert "backend/app/routers/products.py" in m_paths
    assert "backend/.env.example" in m_paths

    corr_prompt = build_blueprint_correction_prompt("Build shop", _FULLSTACK_STACK, _DEFECTIVE_4FILE_BP, val)
    assert "BLUEPRINT CORRECTION REQUIRED" in corr_prompt
    assert "backend/requirements.txt" in corr_prompt
    assert "frontend/package.json" in corr_prompt
    assert "frontend/src/main.jsx" in corr_prompt


@pytest.mark.asyncio
async def test_run_goal_retries_incomplete_4file_blueprint_and_passes_complete_batches(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp6@example.com", full_name="GP6", password_hash="x")
    db_session.add(user)
    db_session.commit()

    correction_seen = {"n": 0}
    batch_targets_seen: list[str] = []

    class CorrectingPlannerProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "BLUEPRINT CORRECTION REQUIRED" in p:
                correction_seen["n"] += 1
                assert "backend/requirements.txt" in p
                assert "frontend/package.json" in p
                return ProviderChatResponse(
                    content="Corrected plan.\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(_COMPLETE_ECOM_BP) + "\n```",
                    provider=self.name,
                    model_id=model_id,
                )
            if "BLUEPRINT_JSON" in p and "STAGE:" not in p:
                # Initially return the exact defective 4-file blueprint!
                return ProviderChatResponse(
                    content="Initial prose.\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(_DEFECTIVE_4FILE_BP) + "\n```",
                    provider=self.name,
                    model_id=model_id,
                )
            if p.startswith("STAGE: "):
                batch_targets_seen.append(p)
                if "Backend core" in p:
                    return ProviderChatResponse(
                        content=(
                            "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\nuvicorn\nsqlalchemy\npydantic-settings\n```\n=== END FILE ===\n"
                            "=== FILE: backend/.env.example ===\n```txt\nDATABASE_URL=sqlite:///./app.db\n```\n=== END FILE ===\n"
                            "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n```\n=== END FILE ===\n"
                            "=== FILE: backend/app/database.py ===\n```python\nfrom sqlalchemy import create_engine\nengine = create_engine('sqlite:///./app.db')\n```\n=== END FILE ===\n"
                            "=== FILE: backend/app/models/entities.py ===\n```python\nclass Product: pass\n```\n=== END FILE ===\n"
                            "=== FILE: backend/app/schemas/schemas.py ===\n```python\nclass ProductOut: pass\n```\n=== END FILE ===\n"
                        ),
                        provider=self.name,
                        model_id=model_id,
                    )
                if "Backend services" in p:
                    return ProviderChatResponse(
                        content=(
                            "=== FILE: backend/app/services/auth_service.py ===\n```python\nclass AuthService: pass\n```\n=== END FILE ===\n"
                            "=== FILE: backend/app/services/product_service.py ===\n```python\nclass ProductService: pass\n```\n=== END FILE ===\n"
                        ),
                        provider=self.name,
                        model_id=model_id,
                    )
                if "Backend routes" in p:
                    return ProviderChatResponse(
                        content=(
                            "=== FILE: backend/app/routers/auth.py ===\n```python\nfrom fastapi import APIRouter\nfrom app.services.auth_service import AuthService\nrouter = APIRouter(prefix='/api/auth')\n```\n=== END FILE ===\n"
                            "=== FILE: backend/app/routers/products.py ===\n```python\nfrom fastapi import APIRouter\nfrom app.services.product_service import ProductService\nrouter = APIRouter(prefix='/api/products')\n@router.get('')\ndef list_p(): return []\n```\n=== END FILE ===\n"
                            "=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\nfrom app.routers import auth, products\napp = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=['*'])\napp.include_router(auth.router)\napp.include_router(products.router)\n```\n=== END FILE ===\n"
                        ),
                        provider=self.name,
                        model_id=model_id,
                    )
                if "Frontend config" in p:
                    return ProviderChatResponse(
                        content=(
                            '=== FILE: frontend/package.json ===\n```json\n{"name":"fe","dependencies":{"react":"^18.3.1","react-dom":"^18.3.1","react-router-dom":"^6.0.0","axios":"^1.6.0"},"devDependencies":{"vite":"^5.0.0"},"scripts":{"dev":"vite","build":"vite build"}}\n```\n=== END FILE ===\n'
                            "=== FILE: frontend/vite.config.js ===\n```js\nexport default {};\n```\n=== END FILE ===\n"
                            "=== FILE: frontend/index.html ===\n```html\n<!doctype html><html><body><div id='root'></div></body></html>\n```\n=== END FILE ===\n"
                            "=== FILE: frontend/src/main.jsx ===\n```jsx\nimport App from './App.jsx'; export default App;\n```\n=== END FILE ===\n"
                            "=== FILE: frontend/src/services/api.js ===\n```js\nimport axios from 'axios'; export const getProducts = () => axios.get('/api/products');\n```\n=== END FILE ===\n"
                            "=== FILE: frontend/src/contexts/AuthContext.jsx ===\n```jsx\nexport const AuthProvider = ({children}) => children;\n```\n=== END FILE ===\n"
                        ),
                        provider=self.name,
                        model_id=model_id,
                    )
                if "Frontend components" in p:
                    return ProviderChatResponse(
                        content=(
                            "=== FILE: frontend/src/index.css ===\n```css\nbody { margin: 0; }\n```\n=== END FILE ===\n"
                            "=== FILE: frontend/src/components/Navbar.jsx ===\n```jsx\nexport default function Navbar() { return <nav />; }\n```\n=== END FILE ===\n"
                            "=== FILE: frontend/src/pages/HomePage.jsx ===\n```jsx\nexport default function HomePage() { return <main />; }\n```\n=== END FILE ===\n"
                            "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport './index.css'; import { AuthProvider } from './contexts/AuthContext.jsx'; import Navbar from './components/Navbar.jsx'; import HomePage from './pages/HomePage.jsx'; import { getProducts } from './services/api.js'; export default function App() { getProducts(); return <AuthProvider><Navbar /><HomePage /></AuthProvider>; }\n```\n=== END FILE ===\n"
                        ),
                        provider=self.name,
                        model_id=model_id,
                    )
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# Shop\n```\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(CorrectingPlannerProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a complete full-stack E-Commerce app using React (Vite), FastAPI, and SQLite.",
        generate_assets=False,
    )
    assert correction_seen["n"] == 1
    assert res.status == "completed_unverified", res.summary
    assert res.verification["passed"] is True
    assert res.verification["completeness_summary"]["missing_required_files"] == []
    # Confirm manifests & routers were actually passed into generation batches
    joined_batches = "\n".join(batch_targets_seen)
    for req_p in (
        "backend/requirements.txt",
        "backend/app/database.py",
        "backend/app/routers/products.py",
        "frontend/package.json",
        "frontend/src/main.jsx",
        "frontend/src/services/api.js",
        "frontend/src/pages/HomePage.jsx",
    ):
        assert req_p in joined_batches, f"{req_p} was not passed into generation batches"

    plan_task = (
        db_session.query(Task)
        .filter(Task.parent_task_id == res.goal_task_id)
        .all()
    )
    plan_sub = next(t for t in plan_task if (t.context_json or {}).get("key") == "plan_project")
    assert plan_sub.checkpoint_json["blueprint_validation"]["valid"] is True
    assert plan_sub.checkpoint_json["blueprint"]["entry_points"] == {
        "backend": "backend/app/main.py",
        "frontend": "frontend/src/main.jsx",
    }
