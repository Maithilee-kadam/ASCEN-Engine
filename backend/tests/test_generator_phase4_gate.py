"""Generator Phase 4 tests: Unified verification, targeted repair, honest completion gate & resume parity."""

import json

import pytest

from app.agent.autonomous import (
    AutonomousAgentEngine,
    _build_targeted_repair_prompt,
    evaluate_completion_gate,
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


def test_evaluate_completion_gate_rules_and_partially_verified():
    fully_ok = {
        "overall_status": "FULLY VERIFIED",
        "passed": True,
        "stages": {"static": "PASSED", "build": "PASSED", "tests": "PASSED", "runtime": "PASSED"},
        "issues": [],
        "completeness_summary": {
            "missing_required_files": [],
            "empty_essential_files": [],
            "missing_entrypoints": [],
            "missing_dependencies": [],
            "critical_failure_count": 0,
            "warning_count": 1,  # Advisory warnings do NOT block completion
        },
    }
    assert evaluate_completion_gate(fully_ok) == []
    assert evaluate_completion_gate(fully_ok, require_full_verification=True) == []

    partial = {**fully_ok, "overall_status": "PARTIALLY VERIFIED", "stages": {"static": "PASSED", "build": "NOT EXECUTED"}}
    assert evaluate_completion_gate(partial) == []
    strict_blockers = evaluate_completion_gate(partial, require_full_verification=True)
    assert len(strict_blockers) == 1
    assert "PARTIALLY VERIFIED" in strict_blockers[0]

    broken = {
        "overall_status": "FAILED",
        "passed": False,
        "stages": {"static": "FAILED"},
        "issues": ["fastapi_entrypoint: missing"],
        "completeness_summary": {
            "missing_required_files": ["backend/app/main.py"],
            "empty_essential_files": ["backend/app/empty.py"],
            "missing_entrypoints": ["fastapi_entrypoint"],
            "missing_dependencies": ["python_declared_dependencies"],
        },
    }
    blockers = evaluate_completion_gate(broken, truncated_files=["backend/app/orders.py"])
    joined = " | ".join(blockers)
    assert "orders.py" in joined
    assert "main.py" in joined
    assert "empty.py" in joined
    assert "fastapi_entrypoint" in joined
    assert "python_declared_dependencies" in joined


def test_targeted_repair_prompt_includes_diagnosis_warnings_and_preserved_files():
    prompt = _build_targeted_repair_prompt(
        "Build shop",
        {
            "diagnosis": {
                "findings": [
                    {
                        "category": "syntax_error",
                        "name": "python_syntax",
                        "message": "SyntaxError line 4",
                        "affected_files": [{"file": "backend/app/orders.py", "line": 4}],
                        "suggested_fix": "Close parenthesis",
                    }
                ]
            },
            "completeness_summary": {
                "missing_required_files": ["backend/app/main.py"],
                "empty_essential_files": [],
            },
            "integration_warnings": [
                {
                    "category": "unwired_component",
                    "file_path": "frontend/src/components/Cart.jsx",
                    "message": "Not imported.",
                    "suggested_action": "Render Cart in App.jsx.",
                }
            ],
            "issues": ["python_syntax: bad"],
            "execution_logs": [],
        },
        {"backend/app/config.py": "OK"},
        attempt=1,
        max_attempts=2,
        truncated_files=["backend/app/routes/orders.py"],
        blueprint={"entry_points": {"backend": "backend/app/main.py"}},
    )
    assert "backend/app/routes/orders.py" in prompt
    assert "backend/app/main.py" in prompt
    assert "Close parenthesis" in prompt
    assert "Cart.jsx" in prompt
    assert "DO NOT unnecessarily overwrite" in prompt
    assert "backend/app/config.py" in prompt


@pytest.mark.asyncio
async def test_run_goal_repairs_missing_entrypoint_and_dep_honestly(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp4ok@example.com", full_name="GP4 OK", password_hash="x")
    db_session.add(user)
    db_session.commit()

    repair_prompts: list[str] = []

    class RepairingProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(
                    content="Plan: FastAPI notes app.",
                    provider=self.name,
                    model_id=model_id,
                )
            if "repair attempt" in p.lower():
                repair_prompts.append(p)
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\npydantic-settings\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\nfrom app.config import Settings\napp = FastAPI()\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if "readme.md" in p.lower() and "complete project" not in p.lower()[:120]:
                return ProviderChatResponse(
                    content="=== FILE: README.md ===\n```md\n# Notes\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                )
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\n```\n=== END FILE ===\n"
                    "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(RepairingProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for notes",
        generate_assets=False,
    )
    assert len(repair_prompts) == 1
    assert "fastapi_entrypoint" in repair_prompts[0]
    assert "pydantic-settings" in repair_prompts[0]
    assert res.status == "completed_unverified"
    # Honest: Docker unavailable -> PARTIALLY VERIFIED, NEVER falsely marked fully_verified=True
    assert res.verification["verification_level"] == "PARTIALLY VERIFIED"
    assert res.verification["fully_verified"] is False
    assert res.verification["completion_blockers"] == []


@pytest.mark.asyncio
async def test_run_goal_fails_honestly_after_repair_exhaustion_and_preserves_zip(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp4fail@example.com", full_name="GP4 Fail", password_hash="x")
    db_session.add(user)
    db_session.commit()

    repair_calls = {"n": 0}

    class AlwaysBroken(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content="Plan: FastAPI app.", provider=self.name, model_id=model_id)
            if "repair attempt" in p.lower():
                repair_calls["n"] += 1
                # Still omits FastAPI()!
                return ProviderChatResponse(
                    content="=== FILE: backend/app/helper.py ===\n```python\nX = 1\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                )
            if "readme.md" in p.lower() and "complete project" not in p.lower()[:120]:
                return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# Demo\n```\n=== END FILE ===\n", provider=self.name, model_id=model_id)
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\n```\n=== END FILE ===\n"
                    "=== FILE: backend/app/routes.py ===\n```python\nfrom fastapi import APIRouter\nrouter = APIRouter()\n```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(AlwaysBroken("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for tasks",
        generate_assets=False,
    )
    # P0 fingerprint stagnation stops repeated identical no-progress repairs early (after 1 attempt)
    assert repair_calls["n"] == 1
    assert res.status == "failed"
    assert res.verification["fully_verified"] is False
    assert res.verification["completion_blockers"]
    assert "fastapi_entrypoint" in " ".join(res.verification["completion_blockers"])
    # Preserved ZIP artifact for inspection/resume
    assert len(res.files) == 1
    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert parent.result_data["incomplete_reason"]
    pack_sub = (
        db_session.query(Task)
        .filter(Task.parent_task_id == res.goal_task_id, Task.task_type == "tool")
        .first()
    )
    assert pack_sub is not None
    assert pack_sub.checkpoint_json["repair_stop_reason"] == "repeated_failure_fingerprint"


@pytest.mark.asyncio
async def test_resume_goal_uses_same_verify_repair_gate_and_is_idempotent_when_done(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp4res@example.com", full_name="GP4 Res", password_hash="x")
    db_session.add(user)
    db_session.commit()

    # Build a goal where save_verify_project initially stopped before running with a missing FastAPI main.py
    parent = Task(
        user_id=user.id,
        title="Goal: Create a FastAPI API for books",
        description="Create a FastAPI API for books",
        task_type="autonomous_goal",
        status="failed",
        context_json={"dry_run": False, "generate_assets": False},
        checkpoint_json={
            "blueprint": {
                "required_files": [
                    {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
                    {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
                ],
                "entry_points": {"backend": "backend/app/main.py"},
            }
        },
    )
    db_session.add(parent)
    db_session.commit()

    sub_build = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Generate backend files",
        description="Build books backend",
        task_type="code",
        status="completed",
        result_text=(
            "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/routes.py ===\n```python\nfrom fastapi import APIRouter\nrouter = APIRouter()\n```\n=== END FILE ===\n"
        ),
        context_json={"key": "build_project", "tool": None},
    )
    db_session.add(sub_build)
    db_session.commit()

    sub_verify = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Save, verify, and package project ZIP",
        description="Verify books backend",
        task_type="tool",
        status="failed",
        dependencies=[sub_build.id],
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
    )
    db_session.add(sub_verify)
    db_session.commit()

    resumed_repairs = {"n": 0}

    class ResumeRepairProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            resumed_repairs["n"] += 1
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/app/main.py ===\n```python\n"
                    "from fastapi import FastAPI\nfrom app.routes import router\napp = FastAPI()\napp.include_router(router)\n"
                    "```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(ResumeRepairProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert resumed_repairs["n"] == 1
    assert res.status == "completed_unverified"
    assert res.verification["passed"] is True
    assert res.verification["completion_blockers"] == []
    assert res.verification["fully_verified"] is False  # Docker unavailable -> UNCOMPILED/PARTIALLY VERIFIED

    # Repeated resume after completion is a safe no-op (no duplicate LLM repair!)
    res2 = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res2.status == "completed_unverified"
    assert resumed_repairs["n"] == 1
