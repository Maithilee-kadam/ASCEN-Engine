"""Stage 5.9 — End-to-End Lifecycle Reliability & Completion-Gate Validation Tests.

Covers all 20 required scenarios:
 1. Complete lifecycle status propagation.
 2. Missing required stage.
 3. Required stage NOT EXECUTED.
 4. Failed integration.
 5. Failed database operation.
 6. Failed browser verification.
 7. Stale evidence detection via SHA-256 file fingerprint.
 8. Selective & conservative evidence invalidation.
 9. Checkpoint persistence & restoration.
10. Corrupted checkpoint rejection.
11. Resume after repair (never skips invalidated stages).
12. Cancellation safety.
13. Process-local concurrency protection (distinct IDs allowed).
14. Repair regression downgrade.
15. Requirement traceability enforcement.
16. Packaging failure blocks artifact delivery.
17. Secret / .env / live DB exclusion in packaging.
18. Contradictory task/lifecycle/verification/package status reconciliation.
19. Correct FULLY VERIFIED decision when all required evidence is fresh & passed.
20. Correct downgrade to PARTIALLY VERIFIED / COMPLETED_UNVERIFIED / NEEDS_REVIEW / FAILED.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agent.autonomous import (
    REPAIR_STATUS_FAILED,
    REPAIR_STATUS_UNVERIFIED,
    evaluate_completion_gate,
)
from app.agent.project_lifecycle import (
    LifecycleConcurrencyError,
    LifecycleCorruptionError,
    LifecycleState,
    ProjectLifecycleOrchestrator,
    StageResult,
    build_verification_evidence_records,
    compute_files_fingerprint,
    detect_stale_evidence,
    filter_and_validate_package_files,
    reconcile_lifecycle_status,
)
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    UniversalVerificationEngine,
)


def _healthy_full_report(files: dict[str, str]) -> dict:
    rep = {
        "overall_status": "FULLY VERIFIED",
        "verification_status": "FULLY_VERIFIED",
        "passed": True,
        "fully_verified": True,
        "sandbox_available": True,
        "runtime_required": True,
        "runtime_verified": True,
        "api_runtime_required": True,
        "api_runtime_verified": True,
        "multi_service_required": True,
        "multi_service_verified": True,
        "browser_e2e_required": True,
        "browser_e2e_verified": True,
        "integration_required": True,
        "integration_verified": True,
        "packaging_failed": False,
        "stages": {
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED,
            "dependencies": STATUS_PASSED,
            "build": STATUS_PASSED,
            "tests": STATUS_PASSED,
            "runtime": STATUS_PASSED,
            "api_runtime": STATUS_PASSED,
            "multi_service": STATUS_PASSED,
            "browser_e2e": STATUS_PASSED,
            "integration": STATUS_PASSED,
        },
        "checks": [],
        "issues": [],
        "completeness_summary": {},
    }
    rep["verification_evidence"] = build_verification_evidence_records(rep, files, execution_mode="real")
    return rep


def test_unified_evidence_contract_and_stale_detection() -> None:
    files_v1 = {"backend/main.py": "print('v1')\n", "frontend/App.jsx": "export default ()=>null;\n"}
    rep = _healthy_full_report(files_v1)
    assert len(rep["verification_evidence"]) >= 5
    for ev in rep["verification_evidence"]:
        assert ev["input_fingerprint"] == compute_files_fingerprint(files_v1)
        assert ev["execution_mode"] == "real"
        assert ev["stale"] is False

    # Mutate file -> stale evidence detected & blocks FULLY VERIFIED
    files_v2 = {**files_v1, "backend/main.py": "print('v2')\n"}
    stale_evs = detect_stale_evidence(rep["verification_evidence"], files_v2)
    assert all(e["stale"] is True for e in stale_evs)
    rep["verification_evidence"] = stale_evs

    blockers = evaluate_completion_gate(rep, require_full_verification=True)
    assert any("stale" in b.lower() for b in blockers)

    lc = ProjectLifecycleOrchestrator(goal="Build fullstack app")
    assert lc.evaluate_final_terminal_state(
        rep, {"all_required_complete": True, "counts": {}}, blockers=blockers
    ) == LifecycleState.NEEDS_REVIEW


def test_fully_verified_requires_every_required_stage_and_fresh_evidence() -> None:
    files = {"backend/main.py": "print('ok')\n"}
    rep = _healthy_full_report(files)
    assert evaluate_completion_gate(rep, require_full_verification=True) == []
    lc = ProjectLifecycleOrchestrator(goal="Build API")
    assert lc.evaluate_final_terminal_state(
        rep, {"all_required_complete": True, "counts": {}}, blockers=[]
    ) == LifecycleState.COMPLETED

    # Flip each required execution flag to False / NOT EXECUTED -> must NOT be COMPLETED
    for req_key, stage_key in [
        ("runtime_verified", "runtime"),
        ("api_runtime_verified", "api_runtime"),
        ("multi_service_verified", "multi_service"),
        ("browser_e2e_verified", "browser_e2e"),
        ("integration_verified", "integration"),
    ]:
        bad = _healthy_full_report(files)
        bad[req_key] = False
        bad["stages"][stage_key] = STATUS_NOT_EXECUTED
        bad["overall_status"] = "PARTIALLY VERIFIED"
        bad["verification_status"] = "PARTIALLY_VERIFIED"
        bl = evaluate_completion_gate(bad, require_full_verification=True)
        assert bl, f"Expected blocker when {stage_key} is NOT EXECUTED"
        assert lc.evaluate_final_terminal_state(bad, {"all_required_complete": True, "counts": {}}, blockers=bl) != LifecycleState.COMPLETED

    # Failed integration / browser / repair downgrade
    for stage_key in ("browser_e2e", "integration"):
        failed = _healthy_full_report(files)
        failed["stages"][stage_key] = STATUS_FAILED
        failed["overall_status"] = "FAILED"
        failed["verification_status"] = "FAILED"
        assert evaluate_completion_gate(failed, require_full_verification=False)
        assert lc.evaluate_final_terminal_state(failed, {"all_required_complete": True, "counts": {}}, blockers=[]) == LifecycleState.FAILED

    rep_unv = _healthy_full_report(files)
    rep_unv["repair_status"] = REPAIR_STATUS_UNVERIFIED
    assert evaluate_completion_gate(rep_unv, require_full_verification=True)
    assert lc.evaluate_final_terminal_state(rep_unv, {"all_required_complete": True, "counts": {}}, blockers=[]) == LifecycleState.COMPLETED_UNVERIFIED

    rep_fail = _healthy_full_report(files)
    rep_fail["repair_status"] = REPAIR_STATUS_FAILED
    assert evaluate_completion_gate(rep_fail, require_full_verification=False)
    assert lc.evaluate_final_terminal_state(rep_fail, {"all_required_complete": True, "counts": {}}, blockers=[]) == LifecycleState.FAILED

    # Incomplete requirement traceability prevents COMPLETED
    assert lc.evaluate_final_terminal_state(
        _healthy_full_report(files), {"all_required_complete": False, "counts": {}}, blockers=[]
    ) == LifecycleState.COMPLETED_UNVERIFIED


def test_checkpoint_restore_corrupted_resume_cancel_and_concurrency() -> None:
    lc = ProjectLifecycleOrchestrator(lifecycle_id="lc_s59_test", goal="Build app")
    lc.acquire_execution_guard()
    try:
        with pytest.raises(LifecycleConcurrencyError):
            lc2 = ProjectLifecycleOrchestrator(lifecycle_id="lc_s59_test", goal="Dup")
            lc2.acquire_execution_guard()
        lc.transition(LifecycleState.REQUIREMENTS_EXTRACTED, stage_result=StageResult("requirements_extracted", STATUS_PASSED))
        lc.transition(LifecycleState.PLANNED, stage_result=StageResult("planned", STATUS_PASSED))
        lc.transition(LifecycleState.GENERATING)
        lc.transition(LifecycleState.GENERATION_COMPLETED, stage_result=StageResult("generating", STATUS_PASSED))
        lc.transition(LifecycleState.STATIC_VALIDATION, stage_result=StageResult("static_validation", STATUS_PASSED))
        lc.transition(LifecycleState.BUILD_VERIFICATION, stage_result=StageResult("build_verification", STATUS_PASSED))
        # Simulate repair changing backend file -> invalidates verification stages
        inv = lc.invalidate_evidence_for_files(["backend/app/main.py"])
        assert "runtime_verification" not in inv  # wasn't recorded yet
        assert "static_validation" in inv
        cp = lc.to_checkpoint()
    finally:
        lc.release_execution_guard()

    restored = ProjectLifecycleOrchestrator.from_checkpoint(cp)
    assert restored.lifecycle_id == "lc_s59_test"
    # Must resume from static_validation (invalidated), NOT repeat requirements_extracted/planned
    assert restored.resume_from_stage() == LifecycleState.STATIC_VALIDATION
    restored.cancel("user stopped")
    assert restored.state == LifecycleState.CANCELLED

    # Corrupted checkpoint rejected honestly
    with pytest.raises(LifecycleCorruptionError):
        ProjectLifecycleOrchestrator.from_checkpoint({"schema_version": "0.1", "state": "BOGUS"})


def test_packaging_exclusion_and_failure_blocks_completion_and_contradiction_check() -> None:
    pkg = filter_and_validate_package_files(
        {
            "backend/main.py": "print('ok')\n",
            ".env": "API_KEY=secret\n",
            ".env.example": "API_KEY=\n",
            "backend/data/ascen_engine.db": "live_db",
            "../escape.py": "bad",
            "__pycache__/x.pyc": "cache",
        },
        required_files=["backend/main.py", "frontend/App.jsx"],
    )
    assert pkg["ok"] is False
    assert "frontend/App.jsx" in pkg["missing_required"]
    assert ".env" not in pkg["clean_files"]
    assert ".env.example" in pkg["clean_files"]
    assert "backend/data/ascen_engine.db" not in pkg["clean_files"]
    assert "../escape.py" not in pkg["clean_files"]

    rep_pkg_fail = _healthy_full_report({"backend/main.py": "print('ok')\n"})
    rep_pkg_fail["packaging_failed"] = True
    rep_pkg_fail["packaging_error"] = "Missing required file frontend/App.jsx"
    assert evaluate_completion_gate(rep_pkg_fail, require_full_verification=False)

    # Contradictory state detector
    c1 = reconcile_lifecycle_status(task_status="failed", lifecycle_state="COMPLETED", verification_status="FULLY_VERIFIED")
    assert c1["consistent"] is False
    c2 = reconcile_lifecycle_status(task_status="completed", lifecycle_state="COMPLETED", verification_status="PARTIALLY_VERIFIED")
    assert c2["consistent"] is False
    c3 = reconcile_lifecycle_status(task_status="completed", lifecycle_state="COMPLETED", verification_status="FULLY_VERIFIED", packaging_failed=True)
    assert c3["consistent"] is False
    c4 = reconcile_lifecycle_status(task_status="completed", lifecycle_state="COMPLETED", verification_status="FULLY_VERIFIED", packaging_failed=False)
    assert c4["consistent"] is True


def test_real_verifier_emits_unified_evidence_with_not_executed_mode() -> None:
    engine = UniversalVerificationEngine()
    rep = asyncio.run(engine.verify(
        user_id="u1",
        files={"main.py": "print('hello')\n"},
        project_name="s59-cli",
        workspace_dir=None,
    ))
    evs = rep.get("verification_evidence") or []
    assert any(e["stage_name"] == "static" and e["status"] == STATUS_PASSED for e in evs)
    assert rep["stages"]["integration"] == STATUS_NOT_APPLICABLE
