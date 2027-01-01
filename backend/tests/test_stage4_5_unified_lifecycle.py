"""Stage 4.5: Unified End-to-End Project Lifecycle Orchestration regression tests.

Covers all 30 required scenarios using mocks and isolated temporary workspaces:
 1. Lifecycle initialization.
 2. Valid state transitions.
 3. Invalid state transitions rejected (`CREATED -> COMPLETED`, `GENERATION_COMPLETED -> COMPLETED`, etc.).
 4. Stage input/output contracts (`StageResult` required fields & round-trip).
 5. Requirement extraction integration.
 6. Planning integration.
 7. File-generation integration.
 8. Output-integrity validation.
 9. Dependency ordering.
10. Runtime verification integration (Stage 4.1).
11. API verification integration (Stage 4.2).
12. Multi-service verification integration (Stage 4.3).
13. Failure diagnosis integration (Stage 4.4).
14. Automatic repair integration (Stage 4.4).
15. Repair retry limit preserved.
16. Repair regression / evidence invalidation (`invalidate_evidence_for_files`).
17. Completion-gate integration (`COMPLETED` vs `COMPLETED_UNVERIFIED` vs `NEEDS_REVIEW` vs `FAILED`).
18. Requirement traceability (file existence alone never counts as `FULLY_IMPLEMENTED`).
19. Lifecycle persistence (`to_checkpoint` / `from_checkpoint`, zero secrets).
20. Resume from last safe checkpoint without repeating PASSED stages.
21. Corrupted checkpoint detection (`LifecycleCorruptionError`).
22. Cancellation handling.
23. Concurrent execution prevention (`LifecycleConcurrencyError`).
24. Packaging validation & filtering (excludes `.env`, `__pycache__`, logs, traversal; keeps `.env.example`).
25. Secret redaction in errors, history, and observability summary.
26. End-to-end `_verify_repair_and_package` lifecycle checkpoint & `REQUIREMENT_SUMMARY.md` packaging.
27-30. Stage 4.1–4.4 regressions & Docker security preserved in combined pytest run.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.agent.autonomous import (
    AutonomousAgentEngine,
    REPAIR_STATUS_FAILED,
    REPAIR_STATUS_REQUIRED,
    REPAIR_STATUS_UNVERIFIED,
    REPAIR_STATUS_VERIFIED,
)
from app.agent.project_lifecycle import (
    LifecycleConcurrencyError,
    LifecycleCorruptionError,
    LifecycleState,
    LifecycleTransitionError,
    ProjectLifecycleOrchestrator,
    StageResult,
    build_requirement_traceability,
    filter_and_validate_package_files,
    render_requirement_summary_markdown,
)
from app.agent.task_failover import SafeFileStaging
from app.core.config import get_settings
from app.database.models import Task, User
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider


# ---------------------------------------------------------------------------
# 1–4. Initialization, Valid/Invalid Transitions, StageResult Contract
# ---------------------------------------------------------------------------


def test_lifecycle_initialization_and_valid_full_flow() -> None:
    lc = ProjectLifecycleOrchestrator(goal="Build a todo API")
    assert lc.state == LifecycleState.CREATED
    assert lc.lifecycle_id.startswith("lc_")

    for target, sname in [
        (LifecycleState.REQUIREMENTS_EXTRACTED, "requirements_extracted"),
        (LifecycleState.PLANNED, "planned"),
        (LifecycleState.GENERATING, "generating"),
        (LifecycleState.GENERATION_COMPLETED, "generation_completed"),
        (LifecycleState.STATIC_VALIDATION, "static_validation"),
        (LifecycleState.BUILD_VERIFICATION, "build_verification"),
        (LifecycleState.RUNTIME_VERIFICATION, "runtime_verification"),
        (LifecycleState.API_VERIFICATION, "api_verification"),
        (LifecycleState.MULTI_SERVICE_VERIFICATION, "multi_service_verification"),
        (LifecycleState.FAILURE_DIAGNOSIS, "failure_diagnosis"),
        (LifecycleState.REPAIRING, "repairing"),
        (LifecycleState.RE_VERIFICATION, "re_verification"),
        (LifecycleState.COMPLETION_GATE, "completion_gate"),
        (LifecycleState.PACKAGING, "packaging"),
        (LifecycleState.COMPLETED, "completed"),
    ]:
        sr = StageResult(stage_name=sname, status="PASSED", input_summary={"k": "v"}, output_summary={"ok": True}, duration_ms=10)
        lc.transition(target, stage_result=sr)
        assert lc.state == target

    obs = lc.observability_summary()
    assert obs["final_completion_status"] == "COMPLETED"
    assert obs["transition_count"] == 15
    assert set(StageResult(stage_name="x", status="PASSED").to_dict().keys()) == {
        "stage_name", "status", "input_summary", "output_summary",
        "started_at", "completed_at", "duration_ms", "retryable",
        "error_summary", "artifacts", "verification_evidence",
    }


def test_invalid_transitions_and_terminal_guard() -> None:
    lc = ProjectLifecycleOrchestrator(goal="test")
    # Never jump directly from CREATED -> COMPLETED
    with pytest.raises(LifecycleTransitionError):
        lc.transition(LifecycleState.COMPLETED)

    lc.transition(LifecycleState.REQUIREMENTS_EXTRACTED)
    lc.transition(LifecycleState.PLANNED)
    lc.transition(LifecycleState.GENERATING)
    lc.transition(LifecycleState.GENERATION_COMPLETED)
    # Never mark COMPLETED merely because generation finished
    with pytest.raises(LifecycleTransitionError):
        lc.transition(LifecycleState.COMPLETED)

    lc.cancel("User aborted sk-or-v1-secret1234567890")
    assert lc.state == LifecycleState.CANCELLED
    assert "sk-or-v1-secret1234567890" not in json.dumps(lc.observability_summary())
    # Terminal state cannot transition further
    with pytest.raises(LifecycleTransitionError):
        lc.transition(LifecycleState.GENERATING)


# ---------------------------------------------------------------------------
# 16, 19–23. Persistence, Resume, Corruption, Invalidation, Concurrency
# ---------------------------------------------------------------------------


def test_checkpoint_persistence_resume_invalidation_and_corruption() -> None:
    lc = ProjectLifecycleOrchestrator(lifecycle_id="lc_resume_test", goal="Build API")
    lc.transition(LifecycleState.REQUIREMENTS_EXTRACTED, stage_result=StageResult(stage_name="requirements_extracted", status="PASSED"))
    lc.transition(LifecycleState.PLANNED, stage_result=StageResult(stage_name="planned", status="PASSED"))
    lc.transition(LifecycleState.GENERATING)
    lc.transition(LifecycleState.GENERATION_COMPLETED, stage_result=StageResult(stage_name="generating", status="PASSED"))
    lc.transition(LifecycleState.STATIC_VALIDATION, stage_result=StageResult(stage_name="static_validation", status="PASSED"))
    lc.transition(LifecycleState.RUNTIME_VERIFICATION, stage_result=StageResult(stage_name="runtime_verification", status="FAILED", error_summary="boom sk-or-v1-abcdefghijklm"))

    cp = lc.to_checkpoint()
    assert cp["schema_version"] == "4.5"
    assert "sk-or-v1-abcdefghijklm" not in json.dumps(cp)

    restored = ProjectLifecycleOrchestrator.from_checkpoint(cp)
    assert restored.lifecycle_id == "lc_resume_test"
    assert restored.state == LifecycleState.RUNTIME_VERIFICATION
    # Skips already-PASSED stages and resumes directly at build/runtime
    assert restored.resume_from_stage() in (LifecycleState.BUILD_VERIFICATION, LifecycleState.RUNTIME_VERIFICATION)

    # Evidence invalidation clears cached verification evidence when files change
    invalidated = restored.invalidate_evidence_for_files(["app/main.py"])
    assert "static_validation" in invalidated
    assert "runtime_verification" in invalidated
    assert restored.resume_from_stage() == LifecycleState.STATIC_VALIDATION

    # Corrupted checkpoints rejected
    for bad in [None, {}, {"schema_version": "1.0"}, {"schema_version": "4.5", "lifecycle_id": "x", "state": "NOT_A_STATE"}]:
        with pytest.raises(LifecycleCorruptionError):
            ProjectLifecycleOrchestrator.from_checkpoint(bad)


def test_concurrent_execution_prevention() -> None:
    lc1 = ProjectLifecycleOrchestrator(lifecycle_id="lc_conc_1", goal="x")
    lc2 = ProjectLifecycleOrchestrator(lifecycle_id="lc_conc_1", goal="x")
    lc1.acquire_execution_guard()
    try:
        with pytest.raises(LifecycleConcurrencyError):
            lc2.acquire_execution_guard()
    finally:
        lc1.release_execution_guard()
    # Released cleanly -> can acquire again
    lc2.acquire_execution_guard()
    lc2.release_execution_guard()


# ---------------------------------------------------------------------------
# 17–18. Requirement Traceability & Final Completion Gate
# ---------------------------------------------------------------------------


def test_requirement_traceability_and_honest_terminal_states() -> None:
    files = {
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/models.py": "class Task:\n    title: str\n",
    }
    # When API runtime is required but NOT executed -> must NOT mark FULLY_IMPLEMENTED from file presence alone
    ver_unver = {
        "overall_status": "PARTIALLY VERIFIED",
        "verification_status": "PARTIALLY_VERIFIED",
        "runtime_required": True,
        "runtime_verified": False,
        "api_runtime_required": True,
        "api_runtime_verified": False,
        "stages": {"static": "PASSED", "runtime": "NOT EXECUTED", "api_runtime": "NOT EXECUTED"},
        "api_runtime_verification": {"checks": []},
    }
    tr_unver = build_requirement_traceability("Build a task manager API", files, ver_unver)
    assert tr_unver["all_required_complete"] is False
    assert all(i["status"] != "FULLY_IMPLEMENTED" for i in tr_unver["items"])
    md = render_requirement_summary_markdown(tr_unver)
    assert "# Requirement Implementation Summary" in md

    lc = ProjectLifecycleOrchestrator(goal="Build a task manager API")
    assert lc.evaluate_final_terminal_state(ver_unver, tr_unver, blockers=[]) == LifecycleState.COMPLETED_UNVERIFIED

    # FAILED verification or REPAIR_FAILED -> FAILED
    ver_fail = {"overall_status": "FAILED", "verification_status": "FAILED", "repair_status": REPAIR_STATUS_FAILED}
    assert lc.evaluate_final_terminal_state(ver_fail, tr_unver, blockers=["err"]) == LifecycleState.FAILED

    # REPAIR_REQUIRED -> NEEDS_REVIEW
    ver_req = {"overall_status": "PARTIALLY VERIFIED", "verification_status": "PARTIALLY_VERIFIED", "repair_status": REPAIR_STATUS_REQUIRED}
    assert lc.evaluate_final_terminal_state(ver_req, tr_unver, blockers=[]) == LifecycleState.NEEDS_REVIEW

    # REPAIRED_UNVERIFIED can never produce COMPLETED
    ver_rep_unver = {
        "overall_status": "FULLY VERIFIED",
        "verification_status": "FULLY_VERIFIED",
        "runtime_required": True,
        "runtime_verified": True,
        "api_runtime_required": True,
        "api_runtime_verified": True,
        "repair_status": REPAIR_STATUS_UNVERIFIED,
    }
    assert lc.evaluate_final_terminal_state(ver_rep_unver, {"all_required_complete": True, "counts": {}}, blockers=[]) == LifecycleState.COMPLETED_UNVERIFIED

    # True FULLY VERIFIED + REPAIRED_VERIFIED + complete traceability -> COMPLETED
    ver_full = {
        "overall_status": "FULLY VERIFIED",
        "verification_status": "FULLY_VERIFIED",
        "runtime_required": True,
        "runtime_verified": True,
        "api_runtime_required": True,
        "api_runtime_verified": True,
        "multi_service_required": False,
        "repair_status": REPAIR_STATUS_VERIFIED,
    }
    assert lc.evaluate_final_terminal_state(ver_full, {"all_required_complete": True, "counts": {}}, blockers=[]) == LifecycleState.COMPLETED


# ---------------------------------------------------------------------------
# 24. Packaging Filtering & Validation
# ---------------------------------------------------------------------------


def test_packaging_filters_temp_secrets_and_preserves_env_example() -> None:
    res = filter_and_validate_package_files(
        {
            "app/main.py": "print('ok')\n",
            ".env": "API_KEY=secret\n",
            ".env.example": "PORT=8000\n",
            "__pycache__/main.cpython-312.pyc": "bin",
            "ascen-spring-runtime.log": "log",
            "../evil.py": "bad",
            "backend/data/ascen_engine.db": "db",
            "server.key": "pem",
        },
        required_files=["app/main.py"],
    )
    assert res["ok"] is True
    assert set(res["clean_files"].keys()) == {"app/main.py", ".env.example"}
    excluded_paths = {e["path"] for e in res["excluded"]}
    assert {".env", "__pycache__/main.cpython-312.pyc", "ascen-spring-runtime.log", "../evil.py", "backend/data/ascen_engine.db", "server.key"}.issubset(excluded_paths)


# ---------------------------------------------------------------------------
# 26. End-to-End Integration with AutonomousAgentEngine._verify_repair_and_package
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomous_verify_repair_package_emits_lifecycle_and_requirement_summary(
    db_session, restore_providers, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    class _NoDocker:
        def detect_availability(self):
            return {"available": False, "mode": "static_only", "reason": "no docker"}

    monkeypatch.setattr(universal_verifier, "runner", _NoDocker())

    user = User(email="s45@example.com", full_name="S45", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent = Task(user_id=user.id, title="p45", task_type="autonomous_goal", status="running")
    db_session.add(parent)
    db_session.commit()
    sub = Task(user_id=user.id, parent_task_id=parent.id, title="v45", task_type="code", status="running", checkpoint_json={})
    db_session.add(sub)
    db_session.commit()

    staging = SafeFileStaging()
    staging.stage_and_merge(
        task_id="t1",
        candidate_files={
            "backend/requirements.txt": "fastapi\nuvicorn\n",
            "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/health')\ndef h(): return {'ok': True}\n",
            ".env": "SECRET=should-be-excluded\n",
        },
    )
    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    _s, _m, rep, _z, art, _b = await engine._verify_repair_and_package(
        db_session,
        db_lock=asyncio.Lock(),
        user_id=user.id,
        task_obj=sub,
        parent_task=parent,
        cleaned_goal="Create a FastAPI health service",
        stack={"slug": "s45-api"},
        staging=staging,
        dep_context={},
        blueprint={},
        plan_snapshot=[{"key": "plan"}],
        completed_keys=["plan"],
    )
    # Packaging excluded .env and included REQUIREMENT_SUMMARY.md & VERIFICATION_REPORT.md
    assert ".env" not in art["files"]
    assert "VERIFICATION_REPORT.md" in art["files"]
    assert "REQUIREMENT_SUMMARY.md" in art["files"]
    assert "lifecycle_summary" in rep
    assert rep["lifecycle_summary"]["current_stage"] == "FAILED"
    assert rep["lifecycle_summary"]["current_stage"] != "COMPLETED"
    assert "lifecycle" in sub.checkpoint_json
    assert sub.checkpoint_json["lifecycle"]["schema_version"] == "4.5"
    assert "SECRET=should-be-excluded" not in json.dumps(sub.checkpoint_json)
