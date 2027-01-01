"""Stage 5.1: P0 Critical Correctness Fixes regression tests.

Covers:
1. Requirement traceability with real Pydantic ProjectRequirements, legacy dicts,
   multiple modules, missing modules, partial implementation, missing verification
   evidence, fully verified requirements, and malformed requirement objects.
2. Unsafe packaging blocking ZIP creation and downloadable artifact emission when
   pkg_check['ok'] is False (missing required file, empty package, secret/unsafe paths).
3. Authoritative Stage 4.4 repair eligibility (legacy diagnosis['can_auto_repair']=True
   cannot override unsafe or downstream-only Stage 4.4 diagnoses).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agent.autonomous import (
    AutonomousAgentEngine,
    REPAIR_STATUS_REQUIRED,
    _evaluate_repair_eligibility,
)
from app.agent.project_builder import (
    ModuleRequirement,
    ProjectRequirements,
)
from app.agent.project_lifecycle import (
    build_requirement_traceability,
    filter_and_validate_package_files,
)
from app.agent.task_failover import SafeFileStaging
from app.core.config import get_settings
from app.database.models import Task, User
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider


# ---------------------------------------------------------------------------
# 1. Requirement traceability (ProjectRequirements + legacy dict + malformed)
# ---------------------------------------------------------------------------


def test_traceability_real_project_requirements_multi_module() -> None:
    reqs = ProjectRequirements(
        modules=[
            ModuleRequirement(label="Tasks", token="task", crud_operations=["create", "read"]),
            ModuleRequirement(label="Invoices", token="invoice", crud_operations=["read"]),
        ]
    )
    files = {
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/models/task.py": "class Task:\n    title: str\n",
        "backend/routes/tasks.py": "# tasks route\n",
    }
    # When API verification passed for /api/tasks and invoices files are missing:
    ver_ok = {
        "runtime_required": True,
        "runtime_verified": True,
        "api_runtime_required": True,
        "api_runtime_verified": True,
        "stages": {"static": "PASSED", "runtime": "PASSED", "api_runtime": "PASSED"},
        "api_runtime_verification": {
            "checks": [
                {"method": "GET", "path": "/api/tasks", "status": "PASSED"},
            ]
        },
    }
    tr = build_requirement_traceability("Build tasks and invoices API", files, ver_ok, requirements=reqs)
    by_name = {i["extracted_requirement"]: i for i in tr["items"]}
    assert "Tasks" in by_name
    assert "Invoices" in by_name
    assert by_name["Tasks"]["status"] == "FULLY_IMPLEMENTED"
    assert by_name["Tasks"]["relevant_files"]
    assert by_name["Tasks"]["related_api_endpoints"] == ["GET /api/tasks"]
    assert by_name["Invoices"]["status"] == "NOT_IMPLEMENTED"
    assert tr["all_required_complete"] is False

    # Missing API evidence -> file existence alone MUST NOT mark Tasks FULLY_IMPLEMENTED
    ver_no_api = {
        "runtime_required": True,
        "runtime_verified": False,
        "api_runtime_required": True,
        "api_runtime_verified": False,
        "stages": {"static": "PASSED", "runtime": "NOT EXECUTED", "api_runtime": "NOT EXECUTED"},
        "api_runtime_verification": {"checks": []},
    }
    tr_no_api = build_requirement_traceability("Build tasks API", files, ver_no_api, requirements=reqs)
    by_no_api = {i["extracted_requirement"]: i for i in tr_no_api["items"]}
    assert by_no_api["Tasks"]["status"] == "NOT_VERIFIABLE"
    assert tr_no_api["all_required_complete"] is False


def test_traceability_legacy_dict_and_malformed_inputs() -> None:
    files = {"app/tasks.py": "x = 1\n"}
    ver = {
        "runtime_required": False,
        "api_runtime_required": False,
        "stages": {"static": "PASSED"},
    }
    tr_dict = build_requirement_traceability(
        "Tasks app",
        files,
        ver,
        requirements={"modules": [{"name": "Tasks"}]},
    )
    assert tr_dict["items"][0]["extracted_requirement"] == "Tasks"
    assert tr_dict["items"][0]["status"] == "FULLY_IMPLEMENTED"

    # Malformed requirement object must NOT crash or falsely mark complete
    tr_bad = build_requirement_traceability(
        "Bad reqs",
        files,
        ver,
        requirements={"modules": "not-a-list"},
    )
    assert tr_bad["all_required_complete"] is False
    assert tr_bad["items"][0]["status"] == "NOT_VERIFIABLE"
    assert tr_bad["malformed_reason"]


def test_traceability_failed_endpoint_marks_partial() -> None:
    reqs = ProjectRequirements(
        modules=[ModuleRequirement(label="Users", token="user", crud_operations=["read"])]
    )
    ver_fail = {
        "runtime_required": True,
        "runtime_verified": True,
        "api_runtime_required": True,
        "api_runtime_verified": False,
        "stages": {"static": "PASSED", "runtime": "PASSED", "api_runtime": "FAILED"},
        "api_runtime_verification": {
            "checks": [{"method": "GET", "path": "/api/users", "status": "FAILED"}]
        },
    }
    tr = build_requirement_traceability("Users API", {"backend/users.py": "x"}, ver_fail, requirements=reqs)
    assert tr["items"][0]["status"] == "PARTIALLY_IMPLEMENTED"
    assert tr["all_required_complete"] is False


# ---------------------------------------------------------------------------
# 2. Unsafe packaging blocks ZIP creation & download artifact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_packaging_blocks_zip_when_required_file_missing(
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

    user = User(email="s51pkg@example.com", full_name="S51", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent = Task(user_id=user.id, title="p", task_type="autonomous_goal", status="running")
    db_session.add(parent)
    db_session.commit()
    sub = Task(user_id=user.id, parent_task_id=parent.id, title="v", task_type="code", status="running", checkpoint_json={})
    db_session.add(sub)
    db_session.commit()

    staging = SafeFileStaging()
    staging.stage_and_merge(
        task_id="t1",
        candidate_files={"app/main.py": "print('hi')\n"},
    )
    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    _summary, meta, rep, zip_rec, art, blockers = await engine._verify_repair_and_package(
        db_session,
        db_lock=asyncio.Lock(),
        user_id=user.id,
        task_obj=sub,
        parent_task=parent,
        cleaned_goal="Simple script",
        stack={"slug": "s51-pkg"},
        staging=staging,
        dep_context={},
        blueprint={"required_files": [{"path": "app/main.py"}, {"path": "MISSING_REQUIRED.py"}]},
        plan_snapshot=[],
        completed_keys=[],
    )
    assert zip_rec is None
    assert art == {}
    assert meta["packaging_failed"] is True
    assert rep["packaging_failed"] is True
    assert rep["overall_status"] == "FAILED"
    assert rep["fully_verified"] is False
    assert any("MISSING_REQUIRED.py" in b for b in blockers)
    assert sub.checkpoint_json["file_id"] is None
    assert sub.checkpoint_json["packaging_failed"] is True


def test_filter_and_validate_package_empty_and_secrets() -> None:
    empty = filter_and_validate_package_files({".env": "KEY=1\n", "../x.py": "bad"})
    assert empty["ok"] is False
    assert empty["clean_files"] == {}


# ---------------------------------------------------------------------------
# 3. Authoritative Stage 4.4 repair eligibility
# ---------------------------------------------------------------------------


def test_repair_eligibility_stage4_overrides_legacy_flag() -> None:
    # Unsafe Stage 4.4 diagnosis MUST NOT be overridden by legacy can_auto_repair=True
    unsafe = {
        "diagnosis": {
            "can_auto_repair": True,
            "stage4_diagnoses": [
                {"failure_category": "service_startup_failure", "can_auto_repair": False, "is_downstream": False},
            ],
        }
    }
    allowed, reason = _evaluate_repair_eligibility(unsafe)
    assert allowed is False
    assert reason == "no_safe_root_cause_auto_repair"

    # Downstream-only diagnosis MUST NOT trigger independent repair even with legacy True
    downstream_only = {
        "diagnosis": {
            "can_auto_repair": True,
            "stage4_diagnoses": [
                {"failure_category": "inter_service_failure", "can_auto_repair": True, "is_downstream": True},
            ],
        }
    }
    allowed2, reason2 = _evaluate_repair_eligibility(downstream_only)
    assert allowed2 is False
    assert reason2 == "downstream_only_diagnoses"

    # Mixed safe root + unsafe/downstream -> eligible for the safe root cause only
    mixed = {
        "diagnosis": {
            "can_auto_repair": False,
            "stage4_diagnoses": [
                {"failure_category": "import_error", "can_auto_repair": True, "is_downstream": False},
                {"failure_category": "inter_service_failure", "can_auto_repair": False, "is_downstream": True},
            ],
        }
    }
    allowed3, reason3 = _evaluate_repair_eligibility(mixed)
    assert allowed3 is True
    assert "eligible_root_cause_diagnoses:1" == reason3

    # Missing diagnosis -> not eligible
    allowed4, reason4 = _evaluate_repair_eligibility({"diagnosis": {}})
    assert allowed4 is False
    assert reason4 == "missing_or_non_repairable_diagnosis"

    # Legacy-only diagnosis (no stage4_diagnoses) -> honors legacy flag
    allowed5, reason5 = _evaluate_repair_eligibility({"diagnosis": {"can_auto_repair": True}})
    assert allowed5 is True
    assert reason5 == "eligible_legacy_diagnosis"
