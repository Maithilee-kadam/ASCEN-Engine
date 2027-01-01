"""Phase P0 regression tests for ASCEN Engine Chat & Project-Generation pipeline.

Covers:
1. 25+ file project completing within valid budgets (per-batch turn budgeting).
2. Strict enforcement of task_tokens, daily_user_tokens, and per-batch turn limits.
3. Framework-specific rules preserved in every build_batch_prompt call.
4. Truncated batches routed to targeted continuation without wasting backup-model retries.
5. Failed verification still exposing ZIP + VERIFICATION_REPORT.md artifacts (status='needs_review').
6. resume_goal() reusing batching, interface context, stack rules, and continuation.
"""

from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.agent.autonomous import AutonomousAgentEngine, compute_step_turn_limit
from app.agent.orchestrator import AscenAgent
from app.agent.project_builder import build_batch_prompt, get_stack_rules
from app.agent.task_failover import SafeFileStaging, TaskFailoverEngine, default_output_validator
from app.core.config import get_settings
from app.core.exceptions import BudgetExceededError, ProviderError
from app.database.models import Conversation, ModelConfiguration, Task, User
from app.integrations.base import ChatMessage, ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.router.quota import quota_tracker
from app.router.token_budget import BudgetLimits, TokenBudgetService
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _make_26_file_blueprint() -> dict:
    req_files = [
        # backend_core (4)
        {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "Python deps"},
        {"path": "backend/app/__init__.py", "layer": "backend_core", "purpose": "Package"},
        {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "Settings"},
        {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "DB setup"},
        # backend_services (7 -> splits into 2 batches of 6 + 1)
        {"path": "backend/app/services/service_1.py", "layer": "backend_services", "purpose": "Svc 1"},
        {"path": "backend/app/services/service_2.py", "layer": "backend_services", "purpose": "Svc 2"},
        {"path": "backend/app/services/service_3.py", "layer": "backend_services", "purpose": "Svc 3"},
        {"path": "backend/app/services/service_4.py", "layer": "backend_services", "purpose": "Svc 4"},
        {"path": "backend/app/services/service_5.py", "layer": "backend_services", "purpose": "Svc 5"},
        {"path": "backend/app/services/service_6.py", "layer": "backend_services", "purpose": "Svc 6"},
        {"path": "backend/app/services/service_7.py", "layer": "backend_services", "purpose": "Svc 7"},
        # backend_entry (2)
        {"path": "backend/app/routes/items.py", "layer": "backend_entry", "purpose": "Items router"},
        {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "FastAPI entry"},
        # frontend_core (4)
        {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node deps"},
        {"path": "frontend/vite.config.js", "layer": "frontend_core", "purpose": "Vite config"},
        {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "React root"},
        {"path": "frontend/src/api/client.js", "layer": "frontend_core", "purpose": "API client"},
        # frontend_ui (8 -> splits into 2 batches of 6 + 2)
        {"path": "frontend/src/components/Comp1.jsx", "layer": "frontend_ui", "purpose": "C1"},
        {"path": "frontend/src/components/Comp2.jsx", "layer": "frontend_ui", "purpose": "C2"},
        {"path": "frontend/src/components/Comp3.jsx", "layer": "frontend_ui", "purpose": "C3"},
        {"path": "frontend/src/components/Comp4.jsx", "layer": "frontend_ui", "purpose": "C4"},
        {"path": "frontend/src/components/Comp5.jsx", "layer": "frontend_ui", "purpose": "C5"},
        {"path": "frontend/src/components/Comp6.jsx", "layer": "frontend_ui", "purpose": "C6"},
        {"path": "frontend/src/components/Comp7.jsx", "layer": "frontend_ui", "purpose": "C7"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Root app"},
        # docs (1) -> total 26 files
        {"path": "README.md", "layer": "docs", "purpose": "Docs"},
    ]
    return {
        "folders": ["backend/app/services", "backend/app/routes", "frontend/src/api", "frontend/src/components"],
        "required_files": req_files,
        "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": ["react", "react-dom", "vite"]},
        "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
        "api_endpoints": [{"method": "GET", "path": "/api/items"}],
        "contracts": ["frontend/src/api/client.js calls /api/items"],
    }


def _file_content_for(path: str) -> str:
    if path == "backend/requirements.txt":
        return "fastapi\nuvicorn\npydantic-settings\n"
    if path == "backend/app/__init__.py":
        return ""
    if path == "backend/app/config.py":
        return "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n"
    if path == "backend/app/database.py":
        return "DB_URL = 'sqlite:///./app.db'\n"
    if path.startswith("backend/app/services/service_"):
        idx = path.rsplit("_", 1)[-1].split(".", 1)[0]
        return f"class Service{idx}:\n    def get_all(self): return []\n"
    if path == "backend/app/routes/items.py":
        return (
            "from fastapi import APIRouter\n"
            + "\n".join(f"from app.services.service_{i} import Service{i}" for i in range(1, 8))
            + "\nrouter = APIRouter(prefix='/api/items')\n"
            "@router.get('')\n"
            "def list_items(): return Service1().get_all()\n"
        )
    if path == "backend/app/main.py":
        return (
            "from fastapi import FastAPI\n"
            "from fastapi.middleware.cors import CORSMiddleware\n"
            "from app.config import Settings\n"
            "from app.database import DB_URL\n"
            "from app.routes.items import router as items_router\n"
            "app = FastAPI()\n"
            "app.add_middleware(CORSMiddleware, allow_origins=['*'])\n"
            "app.include_router(items_router)\n"
        )
    if path == "frontend/package.json":
        return json.dumps({
            "name": "large-fe",
            "dependencies": {"react": "^18.3.1", "react-dom": "^18.3.1"},
            "devDependencies": {"vite": "^5.0.0"},
            "scripts": {"dev": "vite", "build": "vite build"},
        })
    if path == "frontend/vite.config.js":
        return "export default { server: { port: 5173 } };\n"
    if path == "frontend/src/main.jsx":
        return "import App from './App.jsx';\nexport default App;\n"
    if path == "frontend/src/api/client.js":
        return "export const getItems = () => fetch('/api/items');\n"
    if path.startswith("frontend/src/components/Comp"):
        name = path.rsplit("/", 1)[-1].split(".", 1)[0]
        return f"export default function {name}() {{ return <div>{name}</div>; }}\n"
    if path == "frontend/src/App.jsx":
        imports = "\n".join(f"import Comp{i} from './components/Comp{i}.jsx';" for i in range(1, 8))
        return (
            f"{imports}\n"
            "import { getItems } from './api/client.js';\n"
            "export default function App() { getItems(); return <div><Comp1 /><Comp2 /><Comp3 /><Comp4 /><Comp5 /><Comp6 /><Comp7 /></div>; }\n"
        )
    return "# Large Project\n"


def _emit_targets_from_prompt(prompt: str) -> str:
    lines = prompt.splitlines()
    in_targets = False
    targets: list[str] = []
    for ln in lines:
        if ln.startswith("Generate ONLY these target files"):
            in_targets = True
            continue
        if in_targets:
            if ln.startswith("- "):
                targets.append(ln[2:].strip())
            elif ln.strip() == "":
                break
    blocks = []
    for p in targets:
        body = _file_content_for(p)
        # Ensure __init__.py isn't dropped as empty block by parser
        if not body.strip():
            body = '"""Package marker."""\n'
        blocks.append(f"=== FILE: {p} ===\n```text\n{body}```\n=== END FILE ===")
    return "\n\n".join(blocks)


def test_build_batch_prompt_preserves_framework_rules():
    sb_stack = {"slug": "hosp", "languages": ["java", "typescript"], "frontend": "react-vite", "backend": "spring-boot", "databases": ["mysql"], "ai_ml": []}
    fa_stack = {"slug": "shop", "languages": ["python", "javascript"], "frontend": "react-vite", "backend": "fastapi", "databases": ["sqlite"], "ai_ml": []}
    ex_stack = {"slug": "notes", "languages": ["javascript"], "frontend": "react-vite", "backend": "express", "databases": ["mongodb"], "ai_ml": []}

    sb_prompt = build_batch_prompt(
        "Build hospital app", sb_stack, {"required_files": []},
        {"key": "backend_core", "label": "Backend core", "target_files": ["backend/pom.xml"]},
        existing_files=[],
    )
    assert "jakarta.persistence.*" in sb_prompt
    assert "GlobalExceptionHandler" in sb_prompt
    assert "Avoid Lombok" in sb_prompt

    fa_prompt = build_batch_prompt(
        "Build shop app", fa_stack, {"required_files": []},
        {"key": "backend_entry", "label": "Backend entry", "target_files": ["backend/app/main.py"]},
        existing_files=[],
    )
    assert "FastAPI + Pydantic + Uvicorn" in fa_prompt
    assert "CORS" in fa_prompt

    ex_prompt = build_batch_prompt(
        "Build notes app", ex_stack, {"required_files": []},
        {"key": "backend_core", "label": "Backend core", "target_files": ["backend/package.json"]},
        existing_files=[],
    )
    assert "Node.js + Express" in ex_prompt

    fe_prompt = build_batch_prompt(
        "Build shop app", fa_stack, {"required_files": []},
        {"key": "frontend_ui", "label": "Frontend UI", "target_files": ["frontend/src/App.jsx"]},
        existing_files=[],
    )
    assert "NEVER use CDN React/Babel imports" in fe_prompt
    assert "loading/empty/error states" in fe_prompt
    assert get_stack_rules(sb_stack, "backend") in sb_prompt


def test_compute_step_turn_limit_and_per_scope_turn_budget(db_session):
    assert compute_step_turn_limit(1, base_limit=12, max_cont_passes=2) == 12
    assert compute_step_turn_limit(6, base_limit=12, max_cont_passes=2) == 20
    assert compute_step_turn_limit(30, base_limit=12, max_cont_passes=2) == 60

    user = User(email="p0bud@example.com", full_name="P0 Bud", password_hash="x")
    db_session.add(user)
    db_session.commit()
    task = Task(user_id=user.id, title="Large build", description="desc", task_type="code", status="running")
    db_session.add(task)
    db_session.commit()

    budget = TokenBudgetService(tracker=quota_tracker)
    limits = BudgetLimits(max_task_tokens=5000, max_turns_per_task=20, max_user_daily_tokens=10000)

    # Batch scope limit prevents a single runaway batch from looping forever
    with pytest.raises(BudgetExceededError) as exc_scope:
        budget.check_and_reserve(
            db_session,
            user_id=user.id,
            task_id=task.id,
            estimated_input_tokens=100,
            requested_max_output_tokens=200,
            reserve_turn=True,
            limits=limits,
            turn_scope="batch:backend_core",
            turn_scope_used=3,
            max_turns_per_scope=3,
        )
    assert exc_scope.value.budget_type == "batch_turns"

    # Task token limit remains strictly enforced regardless of turn scaling
    quota_tracker.record(
        db_session, provider="gemini", model_id="m", capability="code",
        user_id=user.id, task_id=task.id, tokens_in=3000, tokens_out=2000, success=True,
    )
    with pytest.raises(BudgetExceededError) as exc_task:
        budget.check_and_reserve(
            db_session,
            user_id=user.id,
            task_id=task.id,
            estimated_input_tokens=200,
            requested_max_output_tokens=200,
            reserve_turn=True,
            limits=limits,
            turn_scope="batch:backend_services",
            turn_scope_used=0,
            max_turns_per_scope=3,
        )
    assert exc_task.value.budget_type == "task_tokens"

    # Daily user token limit remains strictly enforced across separate tasks
    task2 = Task(user_id=user.id, title="Task 2", description="desc", task_type="code", status="running")
    db_session.add(task2)
    db_session.commit()
    quota_tracker.record(
        db_session, provider="gemini", model_id="m", capability="code",
        user_id=user.id, task_id=task2.id, tokens_in=3000, tokens_out=2000, success=True,
    )
    with pytest.raises(BudgetExceededError) as exc_daily:
        budget.check_and_reserve(
            db_session,
            user_id=user.id,
            task_id=task2.id,
            estimated_input_tokens=100,
            requested_max_output_tokens=100,
            reserve_turn=True,
            limits=BudgetLimits(max_task_tokens=50000, max_turns_per_task=20, max_user_daily_tokens=10000),
            turn_scope="batch:frontend_core",
            turn_scope_used=0,
            max_turns_per_scope=3,
        )
    assert exc_daily.value.budget_type == "daily_user_tokens"


@pytest.mark.asyncio
async def test_26_file_project_completes_even_with_low_base_turn_limit(
    db_session, restore_providers, tmp_path, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    # Deliberately low base limit (3) to prove per-batch turn scaling works for 26 files
    monkeypatch.setattr(settings, "AGENT_MAX_TURNS_PER_TASK", 3)
    monkeypatch.setattr(settings, "AGENT_MAX_TASK_TOKENS", 120000)
    monkeypatch.setattr(settings, "AGENT_MAX_USER_DAILY_TOKENS", 500000)

    user = User(email="p0large@example.com", full_name="P0 Large", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = _make_26_file_blueprint()
    plan_txt = "=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```\n"
    batch_calls = 0

    class LargeProjectProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            nonlocal batch_calls
            prompt = messages[-1].content
            if "extract structured" in prompt.lower() or "requirements_json" in prompt.lower():
                return ProviderChatResponse(
                    content=(
                        '```json\n{"modules":[{"label":"Items","token":"item","crud":["read"]}],'
                        '"pages":[],"features":[],"auth_capabilities":[],"ui_requirements":["react-vite"],'
                        '"backend_requirements":["fastapi"],"database_requirements":["sqlite"]}\n```'
                    ),
                    provider=self.name,
                    model_id=model_id,
                    tokens_in=80,
                    tokens_out=60,
                )
            if "machine-readable json blueprint" in prompt.lower():
                return ProviderChatResponse(content=plan_txt, provider=self.name, model_id=model_id, tokens_in=200, tokens_out=300)
            if prompt.startswith("STAGE: "):
                batch_calls += 1
                return ProviderChatResponse(
                    content=_emit_targets_from_prompt(prompt),
                    provider=self.name,
                    model_id=model_id,
                    tokens_in=300,
                    tokens_out=400,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# Large Project\n```\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
                tokens_in=100,
                tokens_out=100,
            )

    restore_providers.register(LargeProjectProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a full-stack React Vite and FastAPI SQLite management system",
        generate_assets=False,
    )

    assert res.status == "completed_unverified", res.summary
    assert res.verification["passed"] is True
    assert res.verification["completeness_summary"]["missing_required_files"] == []
    # 4 backend batches + 3 frontend batches = 7 STAGE calls (exceeds base turn limit of 3!)
    assert batch_calls == 7
    assert res.artifacts and res.artifacts[0]["file_count"] >= 26


@pytest.mark.asyncio
async def test_truncated_batch_uses_targeted_continuation_without_backup_retry(
    db_session, restore_providers, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p0trunc@example.com", full_name="P0 Trunc", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = {
        "folders": ["backend/app"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "db"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [],
        "contracts": [],
    }
    plan_txt = "=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```\n"

    primary_calls: list[str] = []
    backup_calls: list[str] = []

    class PrimaryTruncOnce(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            prompt = messages[-1].content
            primary_calls.append(prompt[:60])
            if "extract structured" in prompt.lower() or "requirements_json" in prompt.lower():
                return ProviderChatResponse(
                    content=(
                        '```json\n{"modules":[{"label":"Items","token":"item","crud":["read"]}],'
                        '"pages":[],"features":[],"auth_capabilities":[],"ui_requirements":["react-vite"],'
                        '"backend_requirements":["fastapi"],"database_requirements":["sqlite"]}\n```'
                    ),
                    provider=self.name,
                    model_id=model_id,
                    tokens_in=80,
                    tokens_out=60,
                )
            if "machine-readable json blueprint" in prompt.lower():
                return ProviderChatResponse(content=plan_txt, provider=self.name, model_id=model_id)
            if prompt.startswith("STAGE: Core modules") or prompt.startswith("STAGE: Backend core"):
                # Truncates mid database.py; requirements.txt & config.py are valid and preserved
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\nuvicorn\npydantic-settings\n```\n"
                        "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n```\n"
                        "=== FILE: backend/app/database.py ===\n```python\nDB_URL = 'sqlite"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "length", "truncated": True},
                )
            if "CONTINUATION FOR:" in prompt:
                assert "backend/app/database.py" in prompt
                assert "backend/app/config.py" in prompt  # Listed as already saved
                return ProviderChatResponse(
                    content="=== FILE: backend/app/database.py ===\n```python\nDB_URL = 'sqlite:///./t.db'\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )
            if prompt.startswith("STAGE: Routes, controllers") or prompt.startswith("STAGE: Backend routes"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\nfrom app.config import Settings\nfrom app.database import DB_URL\napp = FastAPI()\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# API\n```\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
            )

    class BackupShouldNotBeWasted(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            backup_calls.append(messages[-1].content[:60])
            return ProviderChatResponse(content="should not be called on truncation", provider=self.name, model_id=model_id)

    restore_providers.register(PrimaryTruncOnce("openrouter", configured=True))
    restore_providers.register(BackupShouldNotBeWasted("gemini", configured=True))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for inventory",
        generate_assets=False,
    )
    assert res.status == "completed_unverified", res.summary
    # Backup model was NEVER wasted retrying the oversized truncated batch prompt!
    assert backup_calls == []
    assert any("CONTINUATION FOR:" in c for c in primary_calls)


@pytest.mark.asyncio
async def test_failed_verification_exposes_needs_review_zip_and_report_artifact(
    db_session, restore_providers, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p0fail@example.com", full_name="P0 Fail", password_hash="x")
    db_session.add(user)
    db_session.commit()
    conv = Conversation(user_id=user.id, title="Broken API")
    db_session.add(conv)
    db_session.commit()

    class BrokenFastAPI(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content="Plan: FastAPI app.", provider=self.name, model_id=model_id)
            if "readme.md" in p.lower() and "repair attempt" not in p.lower():
                return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# Broken\n```\n=== END FILE ===\n", provider=self.name, model_id=model_id)
            # Never defines FastAPI() so verification fails honestly
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\n```\n=== END FILE ===\n"
                    "=== FILE: backend/app/routes.py ===\n```python\nfrom fastapi import APIRouter\nrouter = APIRouter()\n```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(BrokenFastAPI("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    agent = AscenAgent(router=OmniRouter(registry=restore_providers))
    agent_res = await agent.handle_user_request(
        db=db_session,
        user_id=user.id,
        conversation=conv,
        prompt="Create a FastAPI REST API for invoices",
        attached_files=[],
        mode="auto",
    )

    assert agent_res.status == "failed"
    assert len(agent_res.artifacts) == 1
    art = agent_res.artifacts[0]
    assert art["type"] == "project_bundle"
    assert art["status"] == "failed"
    assert art["verification"]["overall_status"] == "FAILED"
    assert art["verification"]["completion_blockers"]
    assert "VERIFICATION_REPORT.md" in art["files"]


@pytest.mark.asyncio
async def test_resume_goal_reuses_batching_interface_context_rules_and_continuation(
    db_session, restore_providers, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p0res@example.com", full_name="P0 Res", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = {
        "folders": ["backend/app/routes", "frontend/src/api", "frontend/src/components"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/routes/products.py", "layer": "backend_entry", "purpose": "routes"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
            {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "fe deps"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "fe entry"},
            {"path": "frontend/src/api/client.js", "layer": "frontend_core", "purpose": "api"},
            {"path": "frontend/src/components/Catalog.jsx", "layer": "frontend_ui", "purpose": "ui"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "app"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn"], "node": ["react", "react-dom", "vite"]},
        "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
        "api_endpoints": [{"method": "GET", "path": "/api/products"}],
        "contracts": ["frontend calls /api/products"],
    }

    parent = Task(
        user_id=user.id,
        title="Goal: Resume fullstack",
        description="Create a full-stack React Vite and FastAPI SQLite store",
        task_type="autonomous_goal",
        status="failed",
        checkpoint_json={"blueprint": bp},
    )
    db_session.add(parent)
    db_session.commit()

    sub_be = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Generate fastapi backend files",
        description="Build backend",
        task_type="code",
        status="completed",
        result_text=(
            "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\nuvicorn\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/routes/products.py ===\n```python\n"
            "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api/products')\n@router.get('')\ndef list_products(): return []\n"
            "```\n=== END FILE ===\n"
            "=== FILE: backend/app/main.py ===\n```python\n"
            "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\n"
            "from app.routes.products import router\napp = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=['*'])\napp.include_router(router)\n"
            "```\n=== END FILE ===\n"
        ),
        context_json={"key": "build_backend"},
    )
    db_session.add(sub_be)
    db_session.commit()

    sub_fe = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Generate react-vite frontend files",
        description="Build frontend",
        task_type="code",
        status="failed",
        dependencies=[sub_be.id],
        context_json={"key": "build_frontend"},
    )
    db_session.add(sub_fe)
    db_session.commit()

    sub_verify = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Save, verify, and package project ZIP",
        description="Verify",
        task_type="tool",
        status="failed",
        dependencies=[sub_be.id, sub_fe.id],
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
    )
    db_session.add(sub_verify)
    db_session.commit()

    seen_prompts: list[str] = []

    class ResumeBatchedProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            seen_prompts.append(p)
            if p.startswith("STAGE: Frontend config"):
                # Verify backend interface summary AND stack rules are injected during resume!
                assert "EXACT INTERFACES OF ALREADY-GENERATED FILES" in p
                assert "backend/app/routes/products.py" in p
                assert "/api/products" in p
                assert "NEVER use CDN React/Babel imports" in p
                # Truncate api/client.js to prove targeted continuation runs inside resume_goal() too!
                return ProviderChatResponse(
                    content=(
                        '=== FILE: frontend/package.json ===\n```json\n{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"dev":"vite","build":"vite build"}}\n```\n=== END FILE ===\n'
                        "=== FILE: frontend/src/main.jsx ===\n```jsx\nimport App from './App.jsx'; export default App;\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/api/client.js ===\n```js\nexport const getProducts = () => fetch('/api"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "length", "truncated": True},
                )
            if "CONTINUATION FOR:" in p:
                assert "frontend/src/api/client.js" in p
                return ProviderChatResponse(
                    content="=== FILE: frontend/src/api/client.js ===\n```js\nexport const getProducts = () => fetch('/api/products');\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )
            if p.startswith("STAGE: Frontend components"):
                assert "frontend/src/api/client.js" in p
                assert "getProducts" in p
                return ProviderChatResponse(
                    content=(
                        "=== FILE: frontend/src/components/Catalog.jsx ===\n```jsx\nexport default function Catalog() { return <div />; }\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport Catalog from './components/Catalog.jsx';\nimport { getProducts } from './api/client.js';\nexport default function App() { getProducts(); return <Catalog />; }\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )
            raise AssertionError(f"Unexpected prompt during resume: {p[:120]}")

    restore_providers.register(ResumeBatchedProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)

    assert res.status == "completed_unverified", res.summary
    assert any(p.startswith("STAGE: Frontend config") for p in seen_prompts)
    assert any("CONTINUATION FOR:" in p for p in seen_prompts)
    assert any(p.startswith("STAGE: Frontend components") for p in seen_prompts)
    db_session.refresh(sub_fe)
    assert sub_fe.checkpoint_json["completed_batches"] == ["frontend_core", "frontend_ui"]
