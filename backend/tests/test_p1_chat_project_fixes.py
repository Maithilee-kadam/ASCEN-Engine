"""Phase P1 regression tests for ASCEN Engine Chat & Project-Generation pipeline.

Covers:
1. Framework-specific blueprint detection & validation for Next.js, Vue, Angular, Svelte, Rust, NestJS, ASP.NET Core.
2. Zero React-specific files injected into non-React projects.
3. Root-level config, Docker, and test files included in full-stack generation batches.
4. Dependency-aware file generation ordering inside oversized batches.
5. Enriched interface summaries (endpoint paths, request/response schemas, field types, router priority).
6. API contract verification inside completion & repair loop (unmatched calls trigger targeted repair).
7. Intent classification guards for project requests mentioning bugs, SQL, tests, or Docker.
"""

from __future__ import annotations

import json
import re

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.coding_classifier import classify_coding_request
from app.agent.project_builder import (
    _summarize_existing_interfaces,
    build_project_plan_prompt,
    check_frontend_backend_contract,
    detect_project_stack,
    enrich_blueprint_with_missing,
    infer_layer_for_path,
    plan_generation_batches,
    validate_blueprint_for_stack,
)
from app.core.config import get_settings
from app.database.models import User
from app.integrations.base import ProviderChatResponse
from app.router.classifier import is_full_project_goal
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _extract_bp(prompt: str) -> dict:
    m = re.search(r"=== BLUEPRINT_JSON ===\s*```json\s*(\{[\s\S]*?\})\s*```", prompt)
    assert m, "BLUEPRINT_JSON missing"
    return json.loads(m.group(1))


def test_p1_seven_new_frameworks_detected_validated_and_no_react_injection():
    cases = [
        ("Build a dashboard app with Next.js", "nextjs", None, "src/app/layout.tsx", False),
        ("Build a task tracker web app with Vue", "vue", None, "src/main.js", False),
        ("Build an admin portal using Angular", "angular", None, "src/main.ts", False),
        ("Build a notes app with Svelte", "svelte", None, "src/main.js", False),
        ("Build a REST API using NestJS", None, "nestjs", "src/main.ts", False),
        ("Build a REST API using Rust Axum", None, "rust-web", "src/main.rs", False),
        ("Build a REST API using ASP.NET Core", None, "aspnet-core", "Program.cs", False),
    ]
    for prompt, exp_fe, exp_be, exp_entry, allow_jsx in cases:
        stack = detect_project_stack(prompt)
        assert stack["frontend"] == exp_fe, f"{prompt}: {stack}"
        assert stack["backend"] == exp_be, f"{prompt}: {stack}"

        bp = _extract_bp(build_project_plan_prompt(prompt, stack))
        val = validate_blueprint_for_stack(bp, stack)
        assert val["valid"] is True, f"{prompt}: {val['issues']}"
        if exp_fe:
            assert bp["entry_points"]["frontend"] == exp_entry
        if exp_be:
            assert bp["entry_points"]["backend"] == exp_entry

        # Defective empty-ish blueprint MUST NOT inject React src/main.jsx or src/App.jsx!
        defective = {"required_files": [{"path": "README.md", "layer": "docs", "purpose": "docs"}], "entry_points": {}}
        dval = validate_blueprint_for_stack(defective, stack)
        assert dval["valid"] is False
        enriched = enrich_blueprint_with_missing(defective, dval)
        epaths = [f["path"] for f in enriched["required_files"]]
        if not allow_jsx:
            assert not any(p.endswith(("main.jsx", "App.jsx", "AppView.jsx")) for p in epaths), (
                f"React file leaked into {prompt}: {epaths}"
            )
        assert exp_entry in epaths, f"{prompt}: expected {exp_entry} in {epaths}"


def test_p1_fullstack_vue_nestjs_and_angular_aspnet_validation():
    vue_nest = detect_project_stack("Build a full-stack task tracker with Vue, NestJS, and PostgreSQL")
    assert vue_nest["frontend"] == "vue"
    assert vue_nest["backend"] == "nestjs"
    assert vue_nest["is_fullstack"] is True
    v = validate_blueprint_for_stack({"required_files": [], "entry_points": {}}, vue_nest)
    enriched = enrich_blueprint_with_missing({"required_files": [], "entry_points": {}}, v)
    paths = [f["path"] for f in enriched["required_files"]]
    assert "backend/src/main.ts" in paths
    assert "backend/src/app.module.ts" in paths
    assert "frontend/src/main.js" in paths
    assert "frontend/src/App.vue" in paths
    assert not any(p.endswith(".jsx") for p in paths)

    ng_cs = detect_project_stack("Build a full-stack inventory system with Angular, ASP.NET Core, and SQLite")
    assert ng_cs["frontend"] == "angular"
    assert ng_cs["backend"] == "aspnet-core"
    v2 = validate_blueprint_for_stack({"required_files": [], "entry_points": {}}, ng_cs)
    enriched2 = enrich_blueprint_with_missing({"required_files": [], "entry_points": {}}, v2)
    paths2 = [f["path"] for f in enriched2["required_files"]]
    assert "backend/Program.cs" in paths2
    assert "backend/App.csproj" in paths2
    assert "frontend/angular.json" in paths2
    assert "frontend/src/main.ts" in paths2
    assert "frontend/src/app/app.component.ts" in paths2
    assert not any(p.endswith(".jsx") for p in paths2)


def test_p1_root_config_docker_and_tests_included_in_fullstack_batches():
    assert infer_layer_for_path("docker-compose.yml") == "config"
    assert infer_layer_for_path("Dockerfile") == "config"
    assert infer_layer_for_path(".env.example") == "config"
    assert infer_layer_for_path("tests/test_api.py") == "tests"
    assert infer_layer_for_path("frontend/src/App.test.jsx") == "tests"

    bp = {
        "required_files": [
            {"path": "docker-compose.yml", "layer": "config", "purpose": "compose"},
            {"path": ".env.example", "layer": "config", "purpose": "env"},
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
            {"path": "tests/test_integration.py", "layer": "tests", "purpose": "e2e"},
            {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "fe deps"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "root"},
            {"path": "frontend/src/App.test.jsx", "layer": "tests", "purpose": "fe test"},
        ]
    }
    be_targets = [p for b in plan_generation_batches(bp, "backend") for p in b["target_files"]]
    fe_targets = [p for b in plan_generation_batches(bp, "frontend") for p in b["target_files"]]

    assert "docker-compose.yml" in be_targets
    assert ".env.example" in be_targets
    assert "tests/test_integration.py" in be_targets
    assert "frontend/src/App.test.jsx" in fe_targets


def test_p1_dependency_aware_ordering_puts_leaf_modules_before_aggregators():
    bp = {
        "required_files": [
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
            {"path": "backend/app/routers/r1.py", "layer": "backend_entry", "purpose": "r1"},
            {"path": "backend/app/routers/r2.py", "layer": "backend_entry", "purpose": "r2"},
            {"path": "backend/app/routers/r3.py", "layer": "backend_entry", "purpose": "r3"},
            {"path": "backend/app/routers/r4.py", "layer": "backend_entry", "purpose": "r4"},
            {"path": "backend/app/routers/r5.py", "layer": "backend_entry", "purpose": "r5"},
            {"path": "backend/app/routers/r6.py", "layer": "backend_entry", "purpose": "r6"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "root"},
            {"path": "frontend/src/pages/P1.jsx", "layer": "frontend_ui", "purpose": "p1"},
            {"path": "frontend/src/pages/P2.jsx", "layer": "frontend_ui", "purpose": "p2"},
            {"path": "frontend/src/pages/P3.jsx", "layer": "frontend_ui", "purpose": "p3"},
            {"path": "frontend/src/pages/P4.jsx", "layer": "frontend_ui", "purpose": "p4"},
            {"path": "frontend/src/pages/P5.jsx", "layer": "frontend_ui", "purpose": "p5"},
            {"path": "frontend/src/components/Navbar.jsx", "layer": "frontend_ui", "purpose": "nav"},
            {"path": "frontend/src/index.css", "layer": "frontend_ui", "purpose": "css"},
        ]
    }
    be_batches = plan_generation_batches(bp, "backend")
    be_order = [p for b in be_batches for p in b["target_files"]]
    assert be_order[-1] == "backend/app/main.py"
    assert "backend/app/main.py" in be_batches[-1]["target_files"]

    fe_batches = plan_generation_batches(bp, "frontend")
    fe_order = [p for b in fe_batches for p in b["target_files"]]
    assert fe_order[0] == "frontend/src/index.css"
    assert fe_order[-1] == "frontend/src/App.jsx"
    assert "frontend/src/App.jsx" in fe_batches[-1]["target_files"]


def test_p1_interface_summary_includes_types_schemas_and_prioritizes_routers():
    files = {
        "backend/app/utils/a_filler.py": "\n".join(f"def util_{i}(): return {i}" for i in range(40)),
        "backend/app/schemas/product.py": (
            "from pydantic import BaseModel\n"
            "class ProductCreate(BaseModel):\n    name: str\n    price: float\n"
            "class ProductOut(BaseModel):\n    id: int\n    name: str\n    price: float\n"
        ),
        "backend/app/routers/products.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/api/products')\n"
            "@router.post('', response_model=ProductOut)\n"
            "def create_product(payload: ProductCreate):\n    return payload\n"
        ),
        "backend/src/items/items.controller.ts": (
            "@Controller('api/items')\nexport class ItemsController {\n  @Get(':id')\n  findOne() {}\n}\n"
        ),
        "backend/internal/models/order.go": "type Order struct {\n  ID int\n  Total float64\n}\n",
        "backend/src/models.rs": "pub struct TaskItem {\n  pub id: u64,\n  pub title: String,\n}\n",
        "backend/Controllers/OrdersController.cs": (
            "[Route(\"api/orders\")]\npublic class OrdersController {\n  [HttpGet(\"{id}\")]\n  public object GetById() => null;\n}\n"
        ),
        "frontend/src/components/Card.vue": "<script setup lang='ts'>defineProps<{ title: string; count: number }>()</script>",
    }
    summary = _summarize_existing_interfaces(files, max_chars=9000)
    assert "ProductCreate{name: str, price: float}" in summary
    assert "POST /api/products(payload: ProductCreate) -> ProductOut" in summary
    assert "GET /api/items/:id" in summary
    assert "Order{ID: int, Total: float64}" in summary
    assert "TaskItem{id: u64, title: String}" in summary
    assert "GET /api/orders/{id}" in summary
    assert "title: string; count: number" in summary

    # Under a tight cap, routers MUST appear before utils/a_filler.py
    tight = _summarize_existing_interfaces(files, max_chars=350)
    assert "backend/app/routers/products.py" in tight
    assert "backend/app/utils/a_filler.py" not in tight


def test_p1_api_contract_checker_resolves_axios_baseurl_and_multilang_routes():
    fs_stack = {"is_fullstack": True}
    files_ok = {
        "backend/app/routers/products.py": "router = APIRouter(prefix='/api/v1/products')\n@router.get('')\ndef list_p(): pass\n",
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8000/api/v1' });\n"
            "export const fetchProducts = () => api.get('/products');\n"
        ),
    }
    assert check_frontend_backend_contract(files_ok, fs_stack)["passed"] is True

    files_bad = {
        "backend/app/routers/products.py": "router = APIRouter(prefix='/api/v1/products')\n@router.get('')\ndef list_p(): pass\n",
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: '/api/v1' });\n"
            "export const fetchOrders = () => api.get('/orders');\n"
        ),
    }
    rep_bad = check_frontend_backend_contract(files_bad, fs_stack)
    assert rep_bad["passed"] is False
    assert "/api/v1/orders" in rep_bad["unmatched_frontend_calls"]


@pytest.mark.asyncio
async def test_p1_unmatched_api_call_blocks_and_triggers_targeted_repair(
    db_session, restore_providers, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p1api@example.com", full_name="P1 API", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = {
        "folders": ["backend/app/routes", "backend/app/services", "frontend/src/services", "frontend/src/components"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "db"},
            {"path": "backend/app/services/app_service.py", "layer": "backend_services", "purpose": "svc"},
            {"path": "backend/app/routes/products.py", "layer": "backend_entry", "purpose": "products"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
            {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "fe deps"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "fe entry"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "client"},
            {"path": "frontend/src/components/AppView.jsx", "layer": "frontend_ui", "purpose": "view"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "root"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn"], "node": ["react", "react-dom", "vite"]},
        "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
        "api_endpoints": [{"method": "GET", "path": "/api/products"}],
        "contracts": [],
    }
    plan_txt = "=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```\n"
    repair_prompts: list[str] = []

    class MismatchThenFixed(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            pl = p.lower()
            if "machine-readable json blueprint" in pl or "blueprint correction required" in pl:
                return ProviderChatResponse(content=plan_txt, provider=self.name, model_id=model_id)
            if "repair attempt" in pl:
                repair_prompts.append(p)
                assert "/api/items-wrong" in p
                return ProviderChatResponse(
                    content=(
                        "=== FILE: frontend/src/services/api.js ===\n```js\n"
                        "export const getItems = () => fetch('/api/products');\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if p.startswith("STAGE: Backend core"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\nuvicorn\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/database.py ===\n```python\nDATABASE_URL = 'sqlite:///./app.db'\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name, model_id=model_id,
                )
            if p.startswith("STAGE: Backend services"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/services/app_service.py ===\n```python\ndef list_products(): return []\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name, model_id=model_id,
                )
            if p.startswith("STAGE: Backend routes"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/routes/products.py ===\n```python\n"
                        "from fastapi import APIRouter\nfrom app.services.app_service import list_products\nrouter = APIRouter(prefix='/api/products')\n@router.get('')\ndef list_p(): return list_products()\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\nfrom app.routes.products import router\n"
                        "app = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=['*'])\napp.include_router(router)\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name, model_id=model_id,
                )
            if p.startswith("STAGE: Frontend config"):
                return ProviderChatResponse(
                    content=(
                        '=== FILE: frontend/package.json ===\n```json\n{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"dev":"vite","build":"vite build"}}\n```\n=== END FILE ===\n'
                        "=== FILE: frontend/src/services/api.js ===\n```js\n"
                        "export const getItems = () => fetch('/api/items-wrong');\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/main.jsx ===\n```jsx\nimport App from './App.jsx'; export default App;\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name, model_id=model_id,
                )
            if p.startswith("STAGE: Frontend components"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: frontend/src/components/AppView.jsx ===\n```jsx\nexport default function AppView() { return <div />; }\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport { getItems } from './services/api.js'; import AppView from './components/AppView.jsx'; export default function App() { getItems(); return <AppView />; }\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name, model_id=model_id,
                )
            return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# App\n```\n=== END FILE ===\n", provider=self.name, model_id=model_id)

    restore_providers.register(MismatchThenFixed("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a full-stack React Vite and FastAPI SQLite shop",
        generate_assets=False,
    )
    assert len(repair_prompts) == 1
    assert res.status == "completed_unverified", res.summary
    assert res.verification["api_contract"]["passed"] is True


def test_p1_intent_classification_guards_project_prompts_and_keeps_standalone_intents():
    project_prompts = [
        "Build a task management app with unit tests and Dockerfile",
        "Build a bug tracker web app that logs error in orders with PostgreSQL",
        "Create a hospital management system using Spring Boot with SQL joins and Jest tests",
        "Develop a full-stack e-commerce app with Docker Compose, pytest, and fix error handling",
    ]
    for p in project_prompts:
        intent = classify_coding_request(p)
        assert intent.is_project_generation is True, f"Misclassified as {intent.category}: {p}"
        assert is_full_project_goal(p) is True, f"is_full_project_goal False: {p}"

    # Standalone non-project intents remain unchanged
    assert classify_coding_request("Fix the bug in my Python script").category == "debugging"
    assert classify_coding_request("Write unit tests for UserService").category == "testing"
    assert classify_coding_request("Generate unit tests for a FastAPI API").category == "testing"
    assert classify_coding_request("Create a Dockerfile for FastAPI").category == "deployment"
    assert classify_coding_request("Write a SQL query with GROUP BY to find duplicate records").category == "sql"
