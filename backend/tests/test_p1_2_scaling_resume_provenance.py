"""P1-2: Scaling, Resume & Provenance Reliability regression tests (F7-F12).

Covers:
1. F7: Per-model UI quota isolation in model_metadata.enrich_model_configs_with_usage().
2. F8: 55-file continuation prompt includes relevant same-layer paths within strict char budget;
   targeted repair context prioritizes affected & directly imported files within 3000 chars.
3. F10: Resume preserves previously completed_batches, never regenerates them unnecessarily,
   and adaptive re-splitting produces deterministic, unique, non-nested *_part<n> keys.
4. F11: VERIFICATION_REPORT.md renders secret-free generation/repair provenance and degradation avoidance.
5. F12: Non-batched resume steps record provider/model_id in file_provenance (safe 'unknown' fallback).
"""

import json

import pytest

from app.agent.autonomous import AutonomousAgentEngine, _build_targeted_repair_prompt
from app.agent.project_builder import build_continuation_prompt, format_budgeted_file_list
from app.database.models import ModelConfiguration, Task, User, UsageRecord
from app.integrations.base import ProviderChatResponse
from app.router.model_metadata import enrich_model_configs_with_usage
from app.router.omni_router import OmniRouter
from app.router.quota import today_utc_str
from app.sandbox.universal_verifier import (
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_UNCOMPILED,
    render_verification_report_markdown,
    universal_verifier,
)
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


# --- F7: Per-model UI quota isolation ---
@pytest.mark.asyncio
async def test_f7_model_metadata_reports_per_model_quota_isolation(db_session, restore_providers):
    user = User(email="p12_f7@example.com", full_name="F7", password_hash="x")
    db_session.add(user)
    db_session.commit()

    restore_providers.register(MockAIProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    db_session.query(ModelConfiguration).filter(ModelConfiguration.provider == "gemini").delete()
    m_pro = ModelConfiguration(
        provider="gemini", model_id="gemini-2.5-pro", capability="code", priority=1, daily_limit=100, is_enabled=True, tier="free"
    )
    m_lite = ModelConfiguration(
        provider="gemini", model_id="gemini-3.1-flash-lite", capability="code", priority=2, daily_limit=5, is_enabled=True, tier="free"
    )
    db_session.add_all([m_pro, m_lite])
    day = today_utc_str()
    for _ in range(12):
        db_session.add(
            UsageRecord(
                user_id=user.id,
                provider="gemini",
                model_id="gemini-3.1-flash-lite",
                capability="code",
                tier="free",
                usage_date=day,
                tokens_in=10,
                tokens_out=20,
                success=True,
            )
        )
    db_session.commit()

    enriched, _, _ = await enrich_model_configs_with_usage(db_session, user.id, [m_pro, m_lite])
    by_id = {row["model_id"]: row for row in enriched}
    assert by_id["gemini-3.1-flash-lite"]["availability_status"] == "unavailable"
    assert by_id["gemini-3.1-flash-lite"]["availability_reason"] == "Daily quota exhausted"
    assert by_id["gemini-2.5-pro"]["availability_status"] == "ready"


# --- F8: Budgeted continuation & repair file lists ---
def test_f8_continuation_and_repair_budgeted_file_lists_prioritize_relevant_paths():
    files_55 = [f"frontend/src/pages/Page{i:02d}.jsx" for i in range(45)] + [
        f"backend/src/main/java/com/app/service/Svc{i:02d}.java" for i in range(10)
    ]
    # Continuation targeting a backend service MUST include all backend services even though > 40 frontend files sort earlier!
    prompt = build_continuation_prompt(
        "Build HMS",
        missing_files=["backend/src/main/java/com/app/service/Svc09.java"],
        existing_files=files_55,
        max_existing_chars=3000,
    )
    block = prompt.split("Already saved complete files (DO NOT regenerate or overwrite these):\n", 1)[1].split("\n\nGenerate ONLY", 1)[0]
    assert len(block) <= 3000
    for i in range(9):
        assert f"backend/src/main/java/com/app/service/Svc{i:02d}.java" in block

    # Strict budget test on huge file names
    huge_files = [f"deep/nested/module_{i}/submodule/Component{i:03d}.jsx" for i in range(120)]
    formatted = format_budgeted_file_list(huge_files, priority_paths=["deep/nested/module_119/submodule/Component119.jsx"], max_chars=500)
    assert len(formatted) <= 500
    assert "Component119.jsx" in formatted
    assert "omitted for budget" in formatted

    # Repair prompt prioritizes affected & imported files inside budgeted existing-file list
    merged = {p: "export const x = 1;" for p in files_55}
    merged["backend/src/main/java/com/app/service/Svc08.java"] = "public class Svc08 {}"
    repair_prompt = _build_targeted_repair_prompt(
        "Build HMS",
        {
            "diagnosis": {"findings": [{"category": "error", "name": "chk", "message": "err in backend/src/main/java/com/app/service/Svc08.java", "affected_files": [{"file": "backend/src/main/java/com/app/service/Svc08.java"}]}]},
            "issues": [],
            "execution_logs": [],
        },
        merged,
        attempt=1,
        max_attempts=2,
    )
    rblock = repair_prompt.split("Already generated valid files (DO NOT unnecessarily overwrite unaffected files):\n", 1)[1].split("\n\nBlueprint entry points", 1)[0].split("\n\nOutput ONLY", 1)[0]
    assert len(rblock) <= 3000
    assert "backend/src/main/java/com/app/service/Svc08.java" in rblock


# --- F10: Resume preserves completed_batches & non-nested deterministic split keys ---
@pytest.mark.asyncio
async def test_f10_resume_preserves_completed_batches_and_non_nested_split_keys(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p12_f10@example.com", full_name="F10", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = {
        "folders": ["backend/app", "backend/app/models"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/models/a.py", "layer": "backend_core", "purpose": "a"},
            {"path": "backend/app/models/b.py", "layer": "backend_core", "purpose": "b"},
            {"path": "backend/app/models/c.py", "layer": "backend_core", "purpose": "c"},
            {"path": "backend/app/models/d.py", "layer": "backend_core", "purpose": "d"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [],
        "contracts": [],
    }
    parent = Task(
        user_id=user.id,
        title="Goal",
        description="Create a FastAPI API",
        task_type="reasoning",
        status="failed",
        checkpoint_json={"blueprint": bp},
    )
    db_session.add(parent)
    db_session.commit()

    # Subtask already completed 'backend_core' earlier; only 'backend_entry' targets remain
    sub_build = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Build",
        description="Build FastAPI API",
        task_type="code",
        status="failed",
        context_json={"key": "build_project"},
        checkpoint_json={
            "blueprint": bp,
            "completed_batches": ["backend_core"],
            "batch_provenance": [
                {
                    "batch_key": "backend_core",
                    "provider": "gemini",
                    "model_id": "gemini-3.1-flash-lite",
                    "tokens_out": 120,
                    "output_chars": 400,
                    "finish_reason": "STOP",
                    "truncated": False,
                    "files_received": 2,
                    "files_expected": 6,
                }
            ],
        },
    )
    sub_prev = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Prev",
        description="Prev",
        task_type="code",
        status="completed",
        context_json={"key": "prev"},
        result_text=(
            "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    name: str = 'ok'\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/models/a.py ===\n```python\nclass ModelA:\n    id: int = 1\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/models/b.py ===\n```python\nclass ModelB:\n    id: int = 2\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/models/c.py ===\n```python\nclass ModelC:\n    id: int = 3\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/models/d.py ===\n```python\nclass ModelD:\n    id: int = 4\n```\n=== END FILE ===\n"
        ),
    )
    sub_pack = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Pack",
        description="Pack",
        task_type="tool",
        status="failed",
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
    )
    db_session.add_all([sub_prev, sub_build, sub_pack])
    db_session.commit()
    sub_pack.dependencies = [sub_prev.id, sub_build.id]
    db_session.commit()

    calls: list[str] = []

    class ResumeProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            calls.append(messages[-1].content[:60])
            return ProviderChatResponse(
                content="=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\nfrom app.config import Settings\napp = FastAPI()\n```\n=== END FILE ===\n",
                provider="gemini",
                model_id="gemini-2.5-pro",
                tokens_out=150,
            )

    restore_providers.register(ResumeProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "completed_unverified", res.summary
    # Only backend_entry ran (already-completed backend_core files were NOT regenerated!)
    assert len(calls) == 1
    db_session.refresh(sub_build)
    cb = sub_build.checkpoint_json["completed_batches"]
    assert "backend_core" in cb
    assert len(cb) == len(set(cb))
    # Ensure no nested _a/_b/_b_a split keys exist
    assert not any(k.endswith(("_a", "_b")) for k in cb)


# --- F11: VERIFICATION_REPORT.md renders secret-free provenance ---
def test_f11_verification_report_includes_secret_free_provenance():
    report = {
        "project_name": "hms",
        "profile": {"architecture": "fullstack", "languages": ["python"], "frontend_frameworks": ["react"], "backend_frameworks": ["fastapi"]},
        "total_files": 4,
        "overall_status": "PARTIALLY VERIFIED",
        "verification_status": VERIFICATION_UNCOMPILED,
        "label": "Static passed",
        "stages": {"generated": STATUS_PASSED, "static": STATUS_PASSED, "build": STATUS_NOT_EXECUTED},
        "checks": [{"name": "ok", "passed": True, "status": STATUS_PASSED, "required": True, "detail": "ok"}],
        "failed_checks": [],
        "completion_blockers": [],
        "batch_provenance": [
            {
                "batch_key": "backend_core",
                "provider": "openrouter",
                "model_id": "nvidia/nemotron-3-ultra-550b-a55b:free",
                "tokens_out": 1450,
                "files_received": 3,
                "files_expected": 3,
                "truncated": False,
                "api_key": "SHOULD_NEVER_APPEAR",
                "prompt": "SECRET_PROMPT_TEXT",
            },
            {
                "batch_key": "repair:1",
                "provider": "gemini",
                "model_id": "gemini-2.5-pro",
                "tokens_out": 320,
                "files_received": 1,
                "files_expected": 1,
                "truncated": False,
            },
        ],
        "degradation_avoided": [
            {
                "provider": "gemini",
                "model_id": "gemini-3.1-flash-lite",
                "reason": "truncated_output",
                "remaining_seconds": 142.0,
            }
        ],
    }
    md = render_verification_report_markdown(report)
    assert "## Generation & Repair Provenance" in md
    assert "backend_core" in md
    assert "nvidia/nemotron-3-ultra-550b-a55b:free" in md
    assert "repair:1" in md
    assert "gemini-2.5-pro" in md
    assert "1450" in md
    assert "3/3" in md
    assert "### Degradation Avoidance" in md
    assert "truncated_output" in md
    assert "SHOULD_NEVER_APPEAR" not in md
    assert "SECRET_PROMPT_TEXT" not in md


# --- F12: Non-batched resume steps record provider/model provenance (safe 'unknown' fallback) ---
@pytest.mark.asyncio
async def test_f12_non_batched_resume_step_records_file_provenance(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p12_f12@example.com", full_name="F12", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(
        user_id=user.id,
        title="Goal",
        description="Create a FastAPI API",
        task_type="reasoning",
        status="failed",
        checkpoint_json={},
    )
    db_session.add(parent)
    db_session.commit()

    sub_docs = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Docs",
        description="Generate README.md",
        task_type="reasoning",
        status="failed",
        context_json={"key": "build_docs"},
    )
    db_session.add(sub_docs)
    db_session.commit()

    # Case 1: Provider returns explicit provider/model_id
    class DocsProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# Demo\n```\n=== END FILE ===\n",
                provider="cohere",
                model_id="command-a-03-2025",
                tokens_out=50,
            )

    restore_providers.register(DocsProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "completed"
    db_session.refresh(parent)
    fp = parent.checkpoint_json["file_provenance"]["README.md"]
    assert fp["batch_key"] == "build_docs"
    assert fp["provider"] == "cohere"
    assert fp["model_id"] == "command-a-03-2025"

    # Case 2: Missing provider/model metadata safely falls back to "unknown"
    parent2 = Task(user_id=user.id, title="Goal2", description="Create FastAPI API", task_type="reasoning", status="failed", checkpoint_json={})
    db_session.add(parent2)
    db_session.commit()
    sub_docs2 = Task(user_id=user.id, parent_task_id=parent2.id, title="Docs2", description="Generate README.md", task_type="reasoning", status="failed", context_json={"key": "build_docs"})
    db_session.add(sub_docs2)
    db_session.commit()

    class BlankMetaProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# Demo\n```\n=== END FILE ===\n",
                provider="",
                model_id="",
                tokens_out=40,
            )

    restore_providers.register(BlankMetaProvider("gemini", configured=True))
    res2 = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent2.id)
    assert res2.status == "completed"
    db_session.refresh(parent2)
    fp2 = parent2.checkpoint_json["file_provenance"]["README.md"]
    assert fp2["batch_key"] == "build_docs"
    assert fp2["provider"] == "unknown"
    assert fp2["model_id"] == "unknown"
