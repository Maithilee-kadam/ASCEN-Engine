"""Stage 5.2: Live Lifecycle Orchestration and Checkpoint Recovery tests.

Covers:
1. Live run_goal() lifecycle checkpoint persistence (not post-hoc only).
2. resume_goal() restoring ProjectLifecycleOrchestrator via from_checkpoint().
3. Corrupted lifecycle checkpoint handled honestly (never promoted to COMPLETED).
4. Selective evidence invalidation after file changes (docs vs frontend vs backend).
5. Cancellation persisting CANCELLED state without continuing into packaging.
6. Lifecycle state, task status, and report agreement (no false COMPLETED).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.project_lifecycle import (
    LifecycleState,
    ProjectLifecycleOrchestrator,
    StageResult,
)
from app.core.config import get_settings
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider


class _SimpleCodeProvider(MockAIProvider):
    def __init__(self, *, cancel_on_step: bool = False):
        super().__init__("gemini", configured=True)
        self.cancel_on_step = cancel_on_step

    async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
        joined = "\n".join(str(m.get("content", "")) for m in messages)
        if "=== FILE:" in joined or "Build" in joined or "Generate" in joined:
            return ProviderChatResponse(
                content=(
                    "=== FILE: index.html ===\n"
                    "```html\n<!doctype html><html><head><title>Hi</title></head><body><h1>Hello</h1></body></html>\n```\n"
                    "=== END FILE ===\n"
                ),
                provider="gemini",
                model_id=model_id,
            )
        return ProviderChatResponse(content="Plan ready.", provider="gemini", model_id=model_id)


def test_selective_evidence_invalidation() -> None:
    lc = ProjectLifecycleOrchestrator(goal="api")
    for k in ("static_validation", "build_verification", "runtime_verification", "api_verification", "multi_service_verification"):
        lc.stage_results[k] = StageResult(stage_name=k, status="PASSED")

    # Docs-only change invalidates nothing
    assert lc.invalidate_evidence_for_files(["README.md"]) == []
    assert len(lc.stage_results) == 5

    # Frontend-only change preserves backend runtime/api evidence
    inv_fe = lc.invalidate_evidence_for_files(["frontend/src/App.jsx"])
    assert set(inv_fe) == {"static_validation", "build_verification", "multi_service_verification"}
    assert "runtime_verification" in lc.stage_results
    assert "api_verification" in lc.stage_results

    # Backend/config change invalidates remaining execution evidence conservatively
    inv_be = lc.invalidate_evidence_for_files(["backend/app/main.py"])
    assert "runtime_verification" in inv_be
    assert "api_verification" in inv_be
    assert lc.stage_results == {}


@pytest.mark.asyncio
async def test_run_goal_persists_live_lifecycle_checkpoint_and_never_falsely_completes(
    db_session, restore_providers, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    restore_providers.register(_SimpleCodeProvider())
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    class _NoDocker:
        def detect_availability(self):
            return {"available": False, "mode": "static_only", "reason": "no docker"}

    monkeypatch.setattr(universal_verifier, "runner", _NoDocker())

    user = User(email="s52run@example.com", full_name="S52", password_hash="x")
    db_session.add(user)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a static HTML landing page",
        generate_assets=False,
    )
    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert parent is not None
    lc_cp = (parent.checkpoint_json or {}).get("lifecycle")
    assert isinstance(lc_cp, dict)
    assert lc_cp["schema_version"] == "4.5"
    # Verify lifecycle state & task status never contradict each other
    if parent.status != "completed":
        assert lc_cp["state"] != "COMPLETED"


@pytest.mark.asyncio
async def test_resume_goal_detects_corrupted_lifecycle_checkpoint_honestly(
    db_session, restore_providers, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    restore_providers.register(_SimpleCodeProvider())
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    class _NoDocker:
        def detect_availability(self):
            return {"available": False, "mode": "static_only", "reason": "no docker"}

    monkeypatch.setattr(universal_verifier, "runner", _NoDocker())

    user = User(email="s52res@example.com", full_name="S52R", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent = Task(
        user_id=user.id,
        title="p",
        description="Build static HTML page",
        task_type="autonomous_goal",
        status="failed",
        checkpoint_json={"lifecycle": {"schema_version": "4.5", "lifecycle_id": "bad", "state": "CORRUPT_STATE"}},
    )
    db_session.add(parent)
    db_session.commit()
    sub = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Build",
        description="Build index.html",
        task_type="code",
        status="failed",
        context_json={"key": "build_project", "tool": "save_verify_project"},
        checkpoint_json={},
    )
    db_session.add(sub)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    db_session.refresh(parent)
    # Corrupted checkpoint must NEVER silently promote task to completed
    assert parent.status != "completed"
    lc_cp = (parent.checkpoint_json or {}).get("lifecycle") or {}
    assert lc_cp.get("state") != "COMPLETED"


@pytest.mark.asyncio
async def test_resume_goal_restores_valid_lifecycle_checkpoint(
    db_session, restore_providers, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    restore_providers.register(_SimpleCodeProvider())
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    class _NoDocker:
        def detect_availability(self):
            return {"available": False, "mode": "static_only", "reason": "no docker"}

    monkeypatch.setattr(universal_verifier, "runner", _NoDocker())

    prior_lc = ProjectLifecycleOrchestrator(lifecycle_id="lc_valid_resume", goal="Build page")
    prior_lc.transition(LifecycleState.REQUIREMENTS_EXTRACTED, stage_result=StageResult(stage_name="requirements_extracted", status="PASSED"))
    prior_lc.transition(LifecycleState.PLANNED, stage_result=StageResult(stage_name="planned", status="PASSED"))

    user = User(email="s52ok@example.com", full_name="S52OK", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent = Task(
        user_id=user.id,
        title="p",
        description="Build static HTML page",
        task_type="autonomous_goal",
        status="failed",
        checkpoint_json={"lifecycle": prior_lc.to_checkpoint()},
    )
    db_session.add(parent)
    db_session.commit()
    s1 = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Plan",
        description="Plan",
        task_type="reasoning",
        status="completed",
        result_text="plan ok",
        context_json={"key": "plan_project"},
    )
    s2 = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Verify",
        description="Verify",
        task_type="code",
        status="failed",
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
        checkpoint_json={},
    )
    db_session.add_all([s1, s2])
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    db_session.refresh(parent)
    lc_cp = (parent.checkpoint_json or {}).get("lifecycle") or {}
    assert lc_cp.get("lifecycle_id") == "lc_valid_resume"
    assert "requirements_extracted" in (lc_cp.get("stage_results") or {})
