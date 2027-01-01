"""P0-5.1: Honest Project Completion Status regression tests.

Proves that:
1. UNCOMPILED projects expose parent_task.status == 'completed_unverified' (never 'completed').
2. PARTIALLY_VERIFIED projects expose parent_task.status == 'completed_unverified' (never 'completed').
3. FULLY_VERIFIED projects expose parent_task.status == 'completed' with fully_verified=True.
4. NEEDS_REVIEW and FAILED never expose 'completed', while preserving partial artifact downloads.
5. verification_status, completion_status, fully_verified, and incomplete_reason are preserved.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import (
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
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


def _make_provider():
    class SimpleFastAPIProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(
                    content="Plan: FastAPI notes API.",
                    provider=self.name,
                    model_id=model_id,
                )
            if "readme.md" in p.lower() and "complete project" not in p.lower()[:120]:
                return ProviderChatResponse(
                    content="=== FILE: README.md ===\n```md\n# Notes API\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                )
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\nuvicorn\n```\n=== END FILE ===\n"
                    "=== FILE: backend/app/main.py ===\n```python\n"
                    "from fastapi import FastAPI\n"
                    "app = FastAPI()\n"
                    "@app.get('/api/notes')\n"
                    "def list_notes():\n"
                    "    return [{'id': 1, 'title': 'ok'}]\n"
                    "```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    return SimpleFastAPIProvider("gemini", configured=True)


def _setup_registry(restore_providers):
    restore_providers.register(_make_provider())
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))


def _fake_verify_report(
    overall_status: str,
    v_status: str,
    *,
    passed: bool = True,
    build: str = STATUS_NOT_EXECUTED,
    tests: str = STATUS_NOT_EXECUTED,
    runtime: str = STATUS_NOT_EXECUTED,
) -> dict:
    return {
        "project_name": "notes-api",
        "profile": {
            "architecture": "backend",
            "languages": ["python"],
            "frontend_frameworks": [],
            "backend_frameworks": ["fastapi"],
        },
        "total_files": 3,
        "overall_status": overall_status,
        "verification_status": v_status,
        "fully_verified": v_status == VERIFICATION_FULLY_VERIFIED,
        "passed": passed,
        "label": v_status,
        "stages": {
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED,
            "dependencies": STATUS_PASSED if build == STATUS_PASSED else STATUS_NOT_EXECUTED,
            "build": build,
            "tests": tests,
            "runtime": runtime,
        },
        "checks": [
            {"name": "static_ok", "passed": True, "status": STATUS_PASSED, "required": True, "detail": "ok"}
        ],
        "failed_checks": [],
        "issues": [],
        "completeness_summary": {},
        "diagnosis": {"primary_category": "none", "findings": []},
        "not_executed_reasons": [] if v_status == VERIFICATION_FULLY_VERIFIED else ["Docker unavailable."],
        "execution_logs": [],
    }


@pytest.mark.asyncio
async def test_uncompiled_project_exposes_completed_unverified_and_preserves_zip(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    _setup_registry(restore_providers)
    user = User(email="p051_unc@example.com", full_name="P051", password_hash="x")
    db_session.add(user)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for notes",
        generate_assets=False,
    )
    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert res.status == "completed_unverified"
    assert parent.status == "completed_unverified"
    assert parent.status != "completed"
    assert parent.result_data["verification_status"] == VERIFICATION_UNCOMPILED
    assert parent.result_data["completion_status"] == "completed_unverified"
    assert parent.result_data["fully_verified"] is False
    assert parent.result_data["incomplete_reason"]
    assert len(res.files) == 1
    assert res.artifacts[0]["status"] == "completed_unverified"
    assert res.artifacts[0]["download_url"]


@pytest.mark.asyncio
async def test_partially_verified_project_exposes_completed_unverified(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    _setup_registry(restore_providers)
    user = User(email="p051_part@example.com", full_name="P051", password_hash="x")
    db_session.add(user)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    rep = _fake_verify_report(
        "PARTIALLY VERIFIED",
        VERIFICATION_PARTIALLY_VERIFIED,
        build=STATUS_PASSED,
        tests=STATUS_NOT_EXECUTED,
    )
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=rep)):
        res = await engine.run_goal(
            db_session,
            user_id=user.id,
            goal="Create a FastAPI API for notes",
            generate_assets=False,
        )
    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert res.status == "completed_unverified"
    assert parent.status == "completed_unverified"
    assert parent.result_data["verification_status"] == VERIFICATION_PARTIALLY_VERIFIED
    assert parent.result_data["completion_status"] == "completed_unverified"
    assert parent.result_data["fully_verified"] is False
    assert len(res.files) == 1


@pytest.mark.asyncio
async def test_fully_verified_project_exposes_completed(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    _setup_registry(restore_providers)
    user = User(email="p051_full@example.com", full_name="P051", password_hash="x")
    db_session.add(user)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    rep = _fake_verify_report(
        "FULLY VERIFIED",
        VERIFICATION_FULLY_VERIFIED,
        build=STATUS_PASSED,
        tests=STATUS_PASSED,
        runtime=STATUS_PASSED,
    )
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=rep)):
        res = await engine.run_goal(
            db_session,
            user_id=user.id,
            goal="Create a FastAPI API for notes",
            generate_assets=False,
        )
    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert res.status == "completed"
    assert parent.status == "completed"
    assert parent.result_data["verification_status"] == VERIFICATION_FULLY_VERIFIED
    assert parent.result_data["completion_status"] == "completed"
    assert parent.result_data["fully_verified"] is True
    assert parent.result_data["incomplete_reason"] is None


@pytest.mark.asyncio
async def test_needs_review_never_exposes_completed_and_preserves_artifact(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    _setup_registry(restore_providers)
    user = User(email="p051_nr@example.com", full_name="P051", password_hash="x")
    db_session.add(user)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    rep = _fake_verify_report("FAILED", VERIFICATION_NEEDS_REVIEW, passed=False)
    rep["checks"] = [
        {
            "name": "req_check",
            "passed": False,
            "status": "NOT_VERIFIABLE",
            "required": True,
            "detail": "unverifiable",
        }
    ]
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=rep)):
        res = await engine.run_goal(
            db_session,
            user_id=user.id,
            goal="Create a FastAPI API for notes",
            generate_assets=False,
        )
    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert res.status == "needs_review"
    assert parent.status == "needs_review"
    assert parent.result_data["verification_status"] == VERIFICATION_NEEDS_REVIEW
    assert parent.result_data["completion_status"] == "needs_review"
    assert parent.result_data["fully_verified"] is False
    assert len(res.files) == 1
    assert res.artifacts[0]["status"] == "needs_review"
    assert res.artifacts[0]["download_url"]
