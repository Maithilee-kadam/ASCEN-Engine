"""P2-1: Core Behavior Parity regression tests (C1, H1, H2, H3, M2).

Covers:
1. C1: save_project_bundle() honest status mapping across all 5 verification statuses.
2. H1: Resumed planning rejects ambiguous requirements (422 invalid_requirements) and runs bounded blueprint correction.
3. H2: Re-verification via verify_goal_bundle() cannot bypass API contract, requirement coverage,
       functional validation, or completion gate (never upgrades broken bundles to FULLY_VERIFIED).
4. H3: Non-batched resume rejects stub/TODO outputs, preserves valid files & provenance,
       and records degradation failures.
5. M2: _compute_step_token_budget() matches identically between run_goal and resume_goal.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.autonomous import AutonomousAgentEngine, _compute_step_token_budget
from app.agent.project_builder import save_project_bundle
from app.agent.task_failover import model_degradation_tracker
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import (
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_FAILED,
    VERIFICATION_FULLY_VERIFIED,
    VERIFICATION_NEEDS_REVIEW,
    VERIFICATION_PARTIALLY_VERIFIED,
    VERIFICATION_UNCOMPILED,
    universal_verifier,
)
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _fake_report(overall: str, v_status: str, *, passed: bool = True, blockers=None) -> dict:
    return {
        "project_name": "demo",
        "profile": {"architecture": "backend", "languages": ["python"], "frontend_frameworks": [], "backend_frameworks": ["fastapi"]},
        "total_files": 2,
        "overall_status": overall,
        "verification_status": v_status,
        "fully_verified": v_status == VERIFICATION_FULLY_VERIFIED and not blockers,
        "passed": passed,
        "label": v_status,
        "stages": {
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED if passed else "FAILED",
            "dependencies": STATUS_PASSED if v_status == VERIFICATION_FULLY_VERIFIED else STATUS_NOT_EXECUTED,
            "build": STATUS_PASSED if v_status in (VERIFICATION_FULLY_VERIFIED, VERIFICATION_PARTIALLY_VERIFIED) else STATUS_NOT_EXECUTED,
            "tests": STATUS_PASSED if v_status == VERIFICATION_FULLY_VERIFIED else STATUS_NOT_EXECUTED,
            "runtime": STATUS_PASSED if v_status == VERIFICATION_FULLY_VERIFIED else STATUS_NOT_EXECUTED,
        },
        "checks": [{"name": "ok", "passed": passed, "status": STATUS_PASSED if passed else "FAILED", "required": True, "detail": "ok"}],
        "failed_checks": [] if passed else [{"name": "ok", "passed": False, "status": "FAILED", "required": True, "detail": "bad"}],
        "issues": [] if passed else ["ok: bad"],
        "completion_blockers": list(blockers or []),
        "completeness_summary": {},
        "diagnosis": {"primary_category": "none", "findings": []},
        "not_executed_reasons": [] if v_status == VERIFICATION_FULLY_VERIFIED else ["Docker unavailable."],
        "execution_logs": [],
    }


# --- C1: save_project_bundle() honest status mapping ---
@pytest.mark.parametrize(
    "overall,v_status,passed,blockers,expected_status",
    [
        ("FULLY VERIFIED", VERIFICATION_FULLY_VERIFIED, True, [], "completed"),
        ("FULLY VERIFIED", VERIFICATION_FULLY_VERIFIED, True, ["blocker"], "needs_review"),
        ("PARTIALLY VERIFIED", VERIFICATION_UNCOMPILED, True, [], "completed_unverified"),
        ("PARTIALLY VERIFIED", VERIFICATION_PARTIALLY_VERIFIED, True, [], "completed_unverified"),
        ("FAILED", VERIFICATION_NEEDS_REVIEW, False, ["review"], "needs_review"),
        ("FAILED", VERIFICATION_FAILED, False, ["err"], "failed"),
    ],
)
def test_c1_save_project_bundle_honest_artifact_status(
    db_session, tmp_path, monkeypatch, overall, v_status, passed, blockers, expected_status
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email=f"c1_{expected_status}_{v_status}_{len(blockers)}@example.com", full_name="C1", password_hash="x")
    db_session.add(user)
    db_session.commit()

    _, art = save_project_bundle(
        db_session,
        user_id=user.id,
        project_slug="demo",
        files={"backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n"},
        verification=_fake_report(overall, v_status, passed=passed, blockers=blockers),
    )
    assert art["status"] == expected_status
    assert art["download_url"]


# --- H1: Resumed planning enforces requirements & bounded blueprint correction ---
@pytest.mark.asyncio
async def test_h1_resumed_planning_rejects_ambiguous_requirements(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p21_h1a@example.com", full_name="H1A", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(
        user_id=user.id,
        title="Goal",
        description="Build a React Spring Boot management system",
        task_type="reasoning",
        status="failed",
    )
    db_session.add(parent)
    db_session.commit()
    sub_plan = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Plan",
        description="Plan architecture",
        task_type="reasoning",
        status="failed",
        context_json={"key": "plan_project"},
    )
    db_session.add(sub_plan)
    db_session.commit()

    class EmptyReqProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(content='{"modules": []}', provider="gemini", model_id=model_id)

    restore_providers.register(EmptyReqProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "failed"
    assert "ambiguous" in res.summary.lower() or "requirement" in res.summary.lower()


@pytest.mark.asyncio
async def test_h1_resumed_planning_runs_bounded_blueprint_correction(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p21_h1b@example.com", full_name="H1B", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(
        user_id=user.id,
        title="Goal",
        description="Create a FastAPI API for notes",
        task_type="reasoning",
        status="failed",
    )
    db_session.add(parent)
    db_session.commit()
    sub_plan = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Plan",
        description="Design BLUEPRINT_JSON plan",
        task_type="reasoning",
        status="failed",
        context_json={"key": "plan_project"},
    )
    db_session.add(sub_plan)
    db_session.commit()

    bad_bp = {
        "folders": ["backend/app"],
        "required_files": [{"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"}],
        "dependencies": {"python": ["fastapi"], "node": []},
        "entry_points": {},
        "api_endpoints": [],
        "contracts": [],
    }
    good_bp = {
        "folders": ["backend/app"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [{"method": "GET", "path": "/api/notes"}],
        "contracts": [],
    }
    seen_max_tokens: list[int] = []
    calls = {"n": 0}

    class CorrectingPlanner(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            seen_max_tokens.append(max_tokens)
            calls["n"] += 1
            bp = bad_bp if calls["n"] == 1 else good_bp
            return ProviderChatResponse(
                content="=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```",
                provider="gemini",
                model_id=model_id,
                tokens_out=200,
            )

    restore_providers.register(CorrectingPlanner("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "completed"
    assert calls["n"] == 2  # Triggered bounded correction retry!
    assert seen_max_tokens[0] == 4500  # M2: parity with run_goal!
    db_session.refresh(parent)
    assert len(parent.checkpoint_json["blueprint"]["required_files"]) == 3


# --- H2: verify_goal_bundle cannot bypass API contract or functional validation ---
@pytest.mark.asyncio
async def test_h2_reverify_cannot_bypass_api_contract_or_functional_validation(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p21_h2@example.com", full_name="H2", password_hash="x")
    db_session.add(user)
    db_session.commit()

    # Fullstack bundle claims FULLY_VERIFIED from Docker/static, but frontend calls /api/missing & HMS lacks CRUD!
    files = {
        "backend/pom.xml": "<project><artifactId>hms</artifactId></project>",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:h2:mem:hms",
        "backend/src/main/java/com/app/Application.java": "public class Application {}",
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18"}}',
        "frontend/src/App.jsx": "export function load() { return fetch('/api/missing'); }",
    }
    zip_rec, art = save_project_bundle(
        db_session,
        user_id=user.id,
        project_slug="hms",
        files=files,
        verification=_fake_report("PARTIALLY VERIFIED", VERIFICATION_UNCOMPILED, passed=True),
    )
    parent = Task(
        user_id=user.id,
        title="Goal: HMS",
        description="Create a Hospital Management System using React and Spring Boot.\n- Patient management with full CRUD.",
        task_type="reasoning",
        status="completed_unverified",
        result_data={"file_ids": [zip_rec.id], "artifacts": [art]},
    )
    db_session.add(parent)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    full_rep = _fake_report("FULLY VERIFIED", VERIFICATION_FULLY_VERIFIED, passed=True)
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=full_rep)):
        out = await engine.verify_goal_bundle(db_session, user_id=user.id, goal_task_id=parent.id)

    assert out["status"] != "completed"
    assert out["fully_verified"] is False
    assert out["verification"]["completion_blockers"]
    db_session.refresh(parent)
    assert parent.status == "needs_review"


# --- H3: Non-batched resume rejects stub/TODO outputs and preserves valid files + provenance ---
@pytest.mark.asyncio
async def test_h3_non_batched_resume_rejects_stub_and_preserves_valid_file(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p21_h3@example.com", full_name="H3", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(
        user_id=user.id,
        title="Goal",
        description="Create a FastAPI API",
        task_type="reasoning",
        status="failed",
        checkpoint_json={
            "file_provenance": {
                "backend/app/main.py": {
                    "batch_key": "backend_entry",
                    "provider": "openrouter",
                    "model_id": "nvidia/nemotron-3-ultra-550b-a55b:free",
                    "version": 1,
                }
            }
        },
    )
    db_session.add(parent)
    db_session.commit()

    sub_prev = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Prev",
        description="Prev",
        task_type="code",
        status="completed",
        context_json={"key": "prev"},
        result_text="=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI(title='kept')\n```\n=== END FILE ===\n",
    )
    sub_docs = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Docs",
        description="Generate docs",
        task_type="reasoning",
        status="failed",
        context_json={"key": "build_docs"},
    )
    db_session.add_all([sub_prev, sub_docs])
    db_session.commit()

    seen_docs_budget: list[int] = []

    class StubDocsProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            seen_docs_budget.append(max_tokens)
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/app/main.py ===\n```python\n# TODO implement me\npass\n```\n=== END FILE ===\n"
                    "=== FILE: backend/app/helper.py ===\n```python\ndef helper_fn():\n    return 'valid'\n```\n=== END FILE ===\n"
                ),
                provider="cohere",
                model_id="command-a-03-2025",
                tokens_out=60,
            )

    restore_providers.register(StubDocsProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    db_session.refresh(parent)
    db_session.refresh(sub_docs)

    # M2: build_docs received 3000 token budget on resume
    assert seen_docs_budget == [3000]
    # Stub main.py rejected, original openrouter provenance preserved, valid helper.py accepted with cohere provenance!
    fp = parent.checkpoint_json["file_provenance"]
    assert fp["backend/app/main.py"]["provider"] == "openrouter"
    assert fp["backend/app/helper.py"]["provider"] == "cohere"
    assert fp["backend/app/helper.py"]["model_id"] == "command-a-03-2025"
    assert sub_docs.checkpoint_json.get("batch_quality_issues")
    assert model_degradation_tracker.get_status("cohere", "command-a-03-2025")["recent_failure_count"] >= 1


# --- M2: Shared step token budgets ---
def test_m2_compute_step_token_budget():
    assert _compute_step_token_budget("plan_project", "reasoning") == 4500
    assert _compute_step_token_budget("build_docs", "reasoning") == 3000
    assert _compute_step_token_budget("build_backend", "code") == 8000
    assert _compute_step_token_budget("build_frontend", "code") == 8000
    assert _compute_step_token_budget("build_project", "code") == 8000
    assert _compute_step_token_budget("custom_step", "code") == 5000
    assert _compute_step_token_budget("custom_step", "reasoning") == 1800
