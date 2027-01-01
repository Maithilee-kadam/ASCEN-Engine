"""Generator Phase 3 tests: Structured blueprint, multi-stage batching & safe continuation."""

import json
from types import SimpleNamespace

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.project_builder import (
    build_backend_prompt,
    build_frontend_prompt,
    build_project_plan_prompt,
    compute_file_progress,
    parse_project_blueprint,
    plan_generation_batches,
)
from app.core.exceptions import BudgetExceededError
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from tests.conftest import MockAIProvider
from app.sandbox.universal_verifier import universal_verifier
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


_ECOM_BLUEPRINT = {
    "folders": ["backend/app", "backend/app/services", "backend/app/routes", "frontend/src", "frontend/src/components"],
    "required_files": [
        {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "Python deps"},
        {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "Settings"},
        {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "SQLite session"},
        {"path": "backend/app/services/product_service.py", "layer": "backend_services", "purpose": "Product logic"},
        {"path": "backend/app/routes/products.py", "layer": "backend_entry", "purpose": "Products router"},
        {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "FastAPI app"},
        {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node deps"},
        {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "React root"},
        {"path": "frontend/src/api/client.js", "layer": "frontend_core", "purpose": "API client"},
        {"path": "frontend/src/components/ProductList.jsx", "layer": "frontend_ui", "purpose": "Product list"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Root component"},
    ],
    "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": ["react", "react-dom", "vite"]},
    "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
    "api_endpoints": [{"method": "GET", "path": "/api/products"}],
    "contracts": ["frontend/src/api/client.js fetches /api/products matching backend router prefix"],
}


def _blueprint_plan_text() -> str:
    return (
        "# Shop Architecture Plan\n\nComplete FastAPI + React + SQLite design.\n\n"
        "=== BLUEPRINT_JSON ===\n"
        "```json\n"
        + json.dumps(_ECOM_BLUEPRINT, indent=2)
        + "\n```\n"
    )


def test_parse_project_blueprint_sanitizes_paths_and_handles_legacy():
    bad_bp = json.loads(json.dumps(_ECOM_BLUEPRINT))
    bad_bp["required_files"].append({"path": "../secret.env", "layer": "backend_core", "purpose": "evil"})
    txt = "=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bad_bp) + "\n```"
    parsed = parse_project_blueprint(txt)
    paths = [f["path"] for f in parsed["required_files"]]
    assert "../secret.env" not in paths
    assert "backend/app/main.py" in paths
    assert parsed["dependencies"]["python"] == ["fastapi", "uvicorn", "pydantic-settings"]
    assert parsed["entry_points"]["backend"] == "backend/app/main.py"
    assert parsed["api_endpoints"] == [{"method": "GET", "path": "/api/products"}]

    legacy = parse_project_blueprint("Just prose architecture plan without JSON.")
    assert legacy["required_files"] == []
    assert "Just prose" in legacy["raw_plan"]


def test_prompts_do_not_truncate_long_plans():
    long_plan = "SECTION\n" + ("architecture detail line\n" * 200) + "UNIQUE_END_MARKER"
    assert len(long_plan) > 4500
    assert "BLUEPRINT_JSON" in build_project_plan_prompt("Build shop", {"slug": "shop", "languages": ["python"], "frontend": "react-vite", "backend": "fastapi", "databases": ["sqlite"], "ai_ml": []})
    assert "UNIQUE_END_MARKER" in build_backend_prompt("Build shop", {"backend": "fastapi", "databases": ["sqlite"]}, long_plan)
    assert "UNIQUE_END_MARKER" in build_frontend_prompt("Build shop", {"frontend": "react-vite"}, long_plan)


def test_plan_generation_batches_and_file_progress():
    bp = parse_project_blueprint(_blueprint_plan_text())
    be_batches = plan_generation_batches(bp, "backend")
    fe_batches = plan_generation_batches(bp, "frontend")
    assert [b["key"] for b in be_batches] == ["backend_core", "backend_services", "backend_entry"]
    assert [b["key"] for b in fe_batches] == ["frontend_core", "frontend_ui"]
    assert "backend/app/main.py" in be_batches[2]["target_files"]
    assert "frontend/src/App.jsx" in fe_batches[1]["target_files"]

    prog = compute_file_progress(
        ["a.py", "b.py", "c.py"],
        {"a.py": "ok\n"},
        truncated_files=["b.py"],
    )
    assert prog["generated"] == ["a.py"]
    assert prog["incomplete"] == ["b.py"]
    assert prog["missing"] == ["c.py"]
    assert prog["pending"] == ["b.py", "c.py"]


@pytest.mark.asyncio
async def test_multistage_generation_with_truncation_continuation_and_no_overwrite(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp3@example.com", full_name="GP3", password_hash="x")
    db_session.add(user)
    db_session.commit()

    calls: list[dict] = []
    be_core_attempts = {"n": 0}

    class StagedProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            prompt = messages[-1].content
            calls.append({"stage": prompt[:80], "prompt": prompt})

            if "machine-readable json blueprint" in prompt.lower():
                return ProviderChatResponse(content=_blueprint_plan_text(), provider=self.name, model_id=model_id)

            if prompt.startswith("STAGE: Backend core"):
                be_core_attempts["n"] += 1
                # First call truncates mid-file inside database.py! config.py & requirements.txt must be PRESERVED!
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n"
                        "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n```\n"
                        "=== FILE: backend/app/database.py ===\n```python\nDB_URL = 'sqlite"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "length", "truncated": True},
                )

            if "CONTINUATION FOR:" in prompt and "backend/app/database.py" in prompt:
                # Must NOT ask to overwrite config.py or requirements.txt; lists them as already saved
                assert "Already saved complete files" in prompt
                assert "backend/app/config.py" in prompt
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/database.py ===\n```python\nDB_URL = 'sqlite:///./shop.db'\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )

            if prompt.startswith("STAGE: Backend services"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/services/product_service.py ===\n```python\n"
                        "class ProductService:\n    def list_all(self): return []\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )

            if prompt.startswith("STAGE: Backend routes"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/routes/products.py ===\n```python\n"
                        "from fastapi import APIRouter\nfrom app.services.product_service import ProductService\n"
                        "router = APIRouter(prefix='/api/products')\n@router.get('')\ndef list_p(): return ProductService().list_all()\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\n"
                        "from app.config import Settings\nfrom app.database import DB_URL\n"
                        "from app.routes.products import router as products_router\n"
                        "app = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=['*'])\napp.include_router(products_router)\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )

            if prompt.startswith("STAGE: Frontend config"):
                return ProviderChatResponse(
                    content=(
                        '=== FILE: frontend/package.json ===\n```json\n{"name":"fe","dependencies":{"react":"^18.3.1","react-dom":"^18.3.1"},"devDependencies":{"vite":"^5.0.0"},"scripts":{"dev":"vite","build":"vite build"}}\n```\n=== END FILE ===\n'
                        "=== FILE: frontend/src/main.jsx ===\n```jsx\nimport App from './App.jsx'; export default App;\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/api/client.js ===\n```js\nexport const getProducts = () => fetch('/api/products');\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )

            if prompt.startswith("STAGE: Frontend components"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: frontend/src/components/ProductList.jsx ===\n```jsx\nexport default function ProductList() { return <div />; }\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport ProductList from './components/ProductList.jsx';\nimport { getProducts } from './api/client.js';\nexport default function App() { getProducts(); return <ProductList />; }\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )

            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```markdown\n# Shop\n```\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
                raw_metadata={"finish_reason": "stop", "truncated": False},
            )

    restore_providers.register(StagedProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a full-stack e-commerce app with React Vite frontend, FastAPI backend, and SQLite database.",
        generate_assets=False,
    )

    assert res.status == "completed_unverified", res.summary
    assert res.verification["passed"] is True
    assert res.verification["integration_warnings"] == []
    assert res.verification["completeness_summary"]["missing_required_files"] == []
    # Verify blueprint persisted in plan_project checkpoint
    subtasks = db_session.query(Task).filter(Task.parent_task_id == res.goal_task_id).all()
    by_key = {(t.context_json or {}).get("key"): t for t in subtasks}
    assert "blueprint" in (by_key["plan_project"].checkpoint_json or {})
    assert len(by_key["plan_project"].checkpoint_json["blueprint"]["required_files"]) == 11
    # Verify multi-stage batching executed cleanly (core -> continuation -> services -> entry; fe core -> fe ui)
    assert by_key["build_backend"].checkpoint_json["completed_batches"] == [
        "backend_core",
        "backend_services",
        "backend_entry",
    ]
    assert by_key["build_frontend"].checkpoint_json["completed_batches"] == [
        "frontend_core",
        "frontend_ui",
    ]
    assert any("CONTINUATION FOR:" in c["prompt"] for c in calls)


@pytest.mark.asyncio
async def test_duplicate_batch_skipped_when_files_already_generated(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="nodup@example.com", full_name="NoDup", password_hash="x")
    db_session.add(user)
    db_session.commit()

    fe_ui_calls = {"n": 0}

    class AllInFirstBatch(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=_blueprint_plan_text(), provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Frontend components"):
                fe_ui_calls["n"] += 1
            if p.startswith("STAGE: Frontend config"):
                # Emits ALL frontend files in batch 1 -> batch 2 MUST be skipped!
                return ProviderChatResponse(
                    content=(
                        '=== FILE: frontend/package.json ===\n```json\n{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"dev":"vite","build":"vite build"}}\n```\n=== END FILE ===\n'
                        "=== FILE: frontend/src/main.jsx ===\n```jsx\nimport App from './App.jsx'; export default App;\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/api/client.js ===\n```js\nexport const getProducts = () => fetch('/api/products');\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/components/ProductList.jsx ===\n```jsx\nexport default function ProductList() { return <div />; }\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport ProductList from './components/ProductList.jsx';\nimport { getProducts } from './api/client.js';\nexport default function App() { getProducts(); return <ProductList />; }\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )
            if p.startswith("STAGE: Backend core"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/database.py ===\n```python\nDB_URL = 'sqlite:///./a.db'\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name, model_id=model_id,
                )
            if p.startswith("STAGE: Backend services"):
                return ProviderChatResponse(
                    content="=== FILE: backend/app/services/product_service.py ===\n```python\nclass ProductService:\n    def list_all(self): return []\n```\n=== END FILE ===\n",
                    provider=self.name, model_id=model_id,
                )
            if p.startswith("STAGE: Backend routes"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/routes/products.py ===\n```python\n"
                        "from fastapi import APIRouter\nfrom app.services.product_service import ProductService\n"
                        "router = APIRouter(prefix='/api/products')\n@router.get('')\ndef list_p(): return ProductService().list_all()\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\n"
                        "from app.config import Settings\nfrom app.database import DB_URL\n"
                        "from app.routes.products import router\n"
                        "app = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=['*'])\napp.include_router(router)\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name, model_id=model_id,
                )
            return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# Shop\n```\n=== END FILE ===\n", provider=self.name, model_id=model_id)

    restore_providers.register(AllInFirstBatch("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(db_session, user_id=user.id, goal="Create React Vite FastAPI SQLite shop", generate_assets=False)
    assert res.status == "completed_unverified"
    # Second frontend batch was skipped because all files were already completely generated!
    assert fe_ui_calls["n"] == 0


@pytest.mark.asyncio
async def test_budget_exceeded_not_swallowed_during_batched_generation(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="bud3@example.com", full_name="Bud3", password_hash="x")
    db_session.add(user)
    db_session.commit()

    class BudgetBoom(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            if "machine-readable json blueprint" in messages[-1].content.lower():
                return ProviderChatResponse(content=_blueprint_plan_text(), provider=self.name, model_id=model_id)
            raise BudgetExceededError(message="Daily token limit reached.", budget_type="daily_user_tokens", limit=500000, used=500000)

    restore_providers.register(BudgetBoom("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(db_session, user_id=user.id, goal="Create React Vite FastAPI SQLite shop", generate_assets=False)
    assert res.status == "failed"
    assert "daily token limit" in res.summary.lower()
