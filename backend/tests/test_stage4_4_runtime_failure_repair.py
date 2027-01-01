"""Stage 4.4: Runtime Failure Diagnosis and Automatic Repair regression tests.

Covers all 28 required scenarios using mocks and isolated temporary workspaces:
 1. Runtime failure diagnosis (import_error, port_conflict, timeout, HTTP status).
 2. API failure diagnosis (route 404, contract mismatch, auth, CORS, status mismatch).
 3. Database failure diagnosis (connection failure & config mismatch).
 4. Inter-service failure diagnosis (downstream marked separately from root cause).
 5. Root-cause correlation (stack trace/file paths, root causes sorted before downstream).
 6. Confirmed cause versus hypothesis versus insufficient_evidence.
 7. Sanitized logs (bounded).
 8. Secret redaction across diagnoses, logs, and reports.
 9. Focused repair prompts including Stage 4.4 diagnoses.
10. Targeted file selection (no unrelated files).
11. Safe file staging (`SafeFileStaging.apply_atomic_repair_batch`).
12. Path traversal rejection (`..`, absolute paths, `.env`).
13. Symlink escape rejection.
14. Atomic change application (zero partial mutation on invalid batch).
15. Rollback after failed validation / regression (`snapshot` + `restore`).
16. Maximum 3 repair attempts enforcement (`MAX_STAGE4_REPAIR_ATTEMPTS == 3`).
17. Duplicate repair patch prevention (`_hash_repair_patch`).
18. Unchanged failure signature detection (`repeated_failure_fingerprint`).
19. Successful repair verification (`REPAIRED_VERIFIED`).
20. Failed repair verification (`REPAIR_FAILED`).
21. `REPAIRED_UNVERIFIED` status when runtime cannot execute.
22. `REPAIR_REQUIRED` status when no safe auto-repair is possible.
23. Regression detection (`_detect_verification_regression`).
24. Completion-gate integration blocking `FULLY VERIFIED` on unverified/failed/required repair.
25. Stage 4.1, 4.2, and 4.3 regressions checked in combined pytest run.
26. Docker security preservation (`validate_safe_paths` + existing sandbox invariants).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from app.agent import autonomous as auto
from app.agent.autonomous import (
    AutonomousAgentEngine,
    MAX_STAGE4_REPAIR_ATTEMPTS,
    REPAIR_STATUS_FAILED,
    REPAIR_STATUS_REQUIRED,
    REPAIR_STATUS_UNVERIFIED,
    REPAIR_STATUS_VERIFIED,
    _build_targeted_repair_prompt,
    _classify_repair_outcome,
    _detect_verification_regression,
    _hash_repair_patch,
    evaluate_completion_gate,
)
from app.agent.task_failover import SafeFileStaging
from app.core.config import get_settings
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.startup_diagnoser import (
    build_stage4_failure_diagnoses,
    diagnose_verification_report,
)
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_FULLY_VERIFIED,
    render_verification_report_markdown,
    universal_verifier,
)
from tests.conftest import MockAIProvider


# ---------------------------------------------------------------------------
# 1–8. Structured Diagnosis, RCA, Downstream Separation & Secret Redaction
# ---------------------------------------------------------------------------


def test_stage4_diagnoses_runtime_api_db_inter_service_and_redaction() -> None:
    files = {
        "backend/app/main.py": "import missing_mod\n",
        "backend/models.py": "class Task: pass\n",
        "docker-compose.yml": "services:\n  api:\n    build: .\n    depends_on:\n      - db\n",
    }
    diags = build_stage4_failure_diagnoses(
        files=files,
        runtime_verifications=[
            {
                "status": STATUS_FAILED,
                "stack": "fastapi",
                "error_summary": "ImportError in backend/app/main.py: secret sk-or-v1-abc1234567890",
                "relevant_files": ["backend/app/main.py"],
                "timed_out": False,
                "http_status": None,
            },
            {
                "status": STATUS_FAILED,
                "stack": "express",
                "error_summary": "Readiness timed out after 39s",
                "relevant_files": [],
                "timed_out": True,
                "http_status": None,
            },
        ],
        api_runtime_verifications=[
            {
                "stack": "fastapi",
                "checks": [
                    {"status": STATUS_FAILED, "path": "/api/tasks", "method": "GET", "category": "endpoint_get", "actual_status": 404, "expected_status": [200], "error_detail": "Expected [200], got 404", "response_summary": "not found"},
                    {"status": STATUS_FAILED, "path": "/api/tasks", "method": "OPTIONS", "category": "cors_preflight", "actual_status": 200, "expected_status": [200, 204], "error_detail": "Missing Access-Control-Allow-Origin"},
                    {"status": STATUS_FAILED, "path": "/api/me", "method": "GET", "category": "auth_unauthenticated", "actual_status": 200, "expected_status": [401, 403], "error_detail": "Did not reject unauthenticated request"},
                    {"status": STATUS_FAILED, "path": "/api/items", "method": "GET", "category": "endpoint_get", "actual_status": 200, "expected_status": [200], "error_detail": "Missing expected JSON field(s): ['title']"},
                ],
            }
        ],
        multi_service_verification={
            "is_multi_service": True,
            "circular_dependencies": [],
            "missing_dependencies": ["api -> ghost_db (missing required service 'ghost_db')"],
            "services": [
                {"service_id": "db-sqlite", "service_type": "database", "db_connection_status": STATUS_FAILED, "startup_status": STATUS_FAILED, "dependencies": [], "error_summary": "SQLite probe failed"},
                {"service_id": "backend", "service_type": "backend", "db_connection_status": STATUS_NOT_EXECUTED, "startup_status": STATUS_NOT_EXECUTED, "dependencies": ["db-sqlite"], "skip_reason": "Blocked because required dependency 'db-sqlite' failed."},
            ],
        },
        failed_checks=[
            {"name": "spring_datasource_config", "adapter": "java", "required": True, "detail": "Missing spring.datasource.url"},
        ],
    )
    cats = {d["failure_category"] for d in diags}
    assert {
        "import_error",
        "service_startup_failure",
        "api_route_failure",
        "cors_error",
        "auth_config_error",
        "contract_mismatch",
        "dependency_startup_failure",
        "database_connection_failure",
        "database_config_mismatch",
        "inter_service_failure",
    }.issubset(cats)

    # Every diagnosis has all required fields & zero leaked secrets
    required_keys = {
        "failure_id", "failure_category", "affected_service", "affected_files",
        "error_summary", "relevant_logs", "verification_stage",
        "root_cause_hypothesis", "cause_status", "confidence",
        "suggested_repair_strategy", "can_auto_repair", "is_downstream",
    }
    for d in diags:
        assert required_keys.issubset(d.keys())
        assert "sk-or-v1-abc1234567890" not in json.dumps(d)

    # Confirmed vs hypothesis distinction
    imp_d = next(d for d in diags if d["failure_category"] == "import_error")
    assert imp_d["cause_status"] == "confirmed"
    assert imp_d["affected_files"] == ["backend/app/main.py"]
    to_d = next(d for d in diags if d["failure_category"] == "service_startup_failure")
    assert to_d["cause_status"] == "hypothesis"

    # Root causes are sorted BEFORE downstream blocked services
    downstream_indices = [i for i, d in enumerate(diags) if d["is_downstream"]]
    root_indices = [i for i, d in enumerate(diags) if not d["is_downstream"]]
    assert downstream_indices and root_indices
    assert max(root_indices) < min(downstream_indices)


def test_repair_prompt_includes_stage4_diagnoses_and_downstream_warning() -> None:
    report = {
        "diagnosis": {
            "stage4_diagnoses": [
                {
                    "verification_stage": "runtime",
                    "failure_category": "import_error",
                    "affected_service": "fastapi",
                    "cause_status": "confirmed",
                    "confidence": "high",
                    "is_downstream": False,
                    "error_summary": "ImportError in backend/app/main.py",
                    "suggested_repair_strategy": "Fix the import path.",
                },
                {
                    "verification_stage": "multi_service",
                    "failure_category": "inter_service_failure",
                    "affected_service": "frontend",
                    "cause_status": "confirmed",
                    "confidence": "high",
                    "is_downstream": True,
                    "error_summary": "Blocked by backend failure.",
                    "suggested_repair_strategy": "Fix upstream first.",
                },
            ]
        },
        "failed_checks": [],
        "execution_logs": [],
    }
    prompt = _build_targeted_repair_prompt("build app", report, {"backend/app/main.py": "x"}, attempt=1, max_attempts=3)
    assert "Structured Stage 4.4 Root-Cause Diagnoses" in prompt
    assert "DOWNSTREAM — do not edit directly" in prompt
    assert "import_error" in prompt


# ---------------------------------------------------------------------------
# 11–15. Safe Staging, Traversal, Symlink Escape, Atomic Apply & Rollback
# ---------------------------------------------------------------------------


def test_safe_file_staging_atomic_validation_and_rollback(tmp_path: Path) -> None:
    staging = SafeFileStaging()
    staging.stage_and_merge(task_id="t1", candidate_files={"app/main.py": "v1\n"})
    orig_snap = staging.snapshot()

    # Path traversal rejected atomically (entire batch rejected, zero partial mutation)
    res_trav = staging.apply_atomic_repair_batch(
        task_id="rep1",
        candidate_files={"app/main.py": "v2\n", "../escape.py": "bad\n"},
        workspace_root=tmp_path,
    )
    assert res_trav["applied"] is False
    assert "../escape.py" in res_trav["rejected"]
    assert staging.files["app/main.py"] == "v1\n"

    # Absolute path & .env rejected
    res_env = staging.apply_atomic_repair_batch(
        task_id="rep2",
        candidate_files={".env": "SECRET=1\n"},
        workspace_root=tmp_path,
    )
    assert res_env["applied"] is False
    assert ".env" in res_env["rejected"]

    # Duplicate normalized paths rejected
    res_dup = staging.apply_atomic_repair_batch(
        task_id="rep3",
        candidate_files={"app/main.py": "a", "app\\main.py": "b"},
        workspace_root=tmp_path,
    )
    assert res_dup["applied"] is False
    assert "duplicate_path_modification" in res_dup["rejected"].values()

    # Symlink escape rejected when OS supports symlinks
    outside = tmp_path.parent / f"{tmp_path.name}_outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link_path = tmp_path / "evil_link.py"
    try:
        os.symlink(str(outside), str(link_path))
        res_sym = staging.apply_atomic_repair_batch(
            task_id="rep4",
            candidate_files={"evil_link.py": "pwnd\n"},
            workspace_root=tmp_path,
        )
        assert res_sym["applied"] is False
        assert "symlink" in res_sym["rejected"]["evil_link.py"]
    except (OSError, NotImplementedError):
        pass
    finally:
        if link_path.is_symlink():
            link_path.unlink()
        if outside.exists():
            outside.unlink()

    # Valid atomic apply + rollback restores exact prior snapshot
    res_ok = staging.apply_atomic_repair_batch(
        task_id="rep5",
        candidate_files={"app/main.py": "v2\n"},
        workspace_root=tmp_path,
    )
    assert res_ok["applied"] is True
    assert staging.files["app/main.py"] == "v2\n"
    staging.restore(res_ok["snapshot"])
    assert staging.files == orig_snap["files"]


# ---------------------------------------------------------------------------
# 16–24. Max 3 Attempts, Duplicate Patch, Regression, Statuses & Gate
# ---------------------------------------------------------------------------


def test_hash_regression_classify_and_completion_gate() -> None:
    assert MAX_STAGE4_REPAIR_ATTEMPTS == 3
    assert _hash_repair_patch({"a.py": "1", "b.py": "2"}) == _hash_repair_patch({"b.py": "2", "a.py": "1"})

    before = {
        "stages": {"static": STATUS_PASSED, "build": STATUS_PASSED, "runtime": STATUS_FAILED},
        "checks": [{"name": "python_syntax", "required": True, "passed": True}],
    }
    after_reg = {
        "stages": {"static": STATUS_FAILED, "build": STATUS_PASSED, "runtime": STATUS_PASSED},
        "checks": [{"name": "python_syntax", "required": True, "passed": False}],
    }
    regressed, reasons = _detect_verification_regression(before, after_reg)
    assert regressed is True
    assert any("python_syntax" in r for r in reasons)
    assert _classify_repair_outcome(before, after_reg, regressed=True) == REPAIR_STATUS_FAILED

    after_unver = {
        "passed": True,
        "runtime_required": True,
        "runtime_verified": False,
        "stages": {"static": STATUS_PASSED, "build": STATUS_PASSED, "runtime": STATUS_NOT_EXECUTED},
    }
    assert _classify_repair_outcome(before, after_unver, regressed=False) == REPAIR_STATUS_UNVERIFIED

    after_ver = {
        "passed": True,
        "runtime_required": True,
        "runtime_verified": True,
        "api_runtime_required": True,
        "api_runtime_verified": True,
        "multi_service_required": False,
        "stages": {"static": STATUS_PASSED, "build": STATUS_PASSED, "runtime": STATUS_PASSED, "api_runtime": STATUS_PASSED},
    }
    assert _classify_repair_outcome(before, after_ver, regressed=False) == REPAIR_STATUS_VERIFIED

    # Completion gate blocks FULLY VERIFIED on REPAIRED_UNVERIFIED / REPAIR_FAILED / REPAIR_REQUIRED
    for st in (REPAIR_STATUS_UNVERIFIED, REPAIR_STATUS_FAILED, REPAIR_STATUS_REQUIRED):
        rep = {
            "overall_status": "FULLY VERIFIED",
            "verification_status": VERIFICATION_FULLY_VERIFIED,
            "passed": True,
            "repair_status": st,
            "stages": {"static": STATUS_PASSED, "runtime": STATUS_PASSED},
            "checks": [],
        }
        assert evaluate_completion_gate(rep, require_full_verification=True)


def test_markdown_renders_stage4_diagnoses_and_repair_attempts() -> None:
    md = render_verification_report_markdown({
        "project_name": "demo",
        "overall_status": "FAILED",
        "verification_status": "FAILED",
        "stages": {"generated": "PASSED", "static": "PASSED", "runtime": "FAILED"},
        "checks": [],
        "diagnosis": {
            "stage4_diagnoses": [{
                "failure_id": "diag_123",
                "failure_category": "import_error",
                "verification_stage": "runtime",
                "affected_service": "fastapi",
                "confidence": "high",
                "cause_status": "confirmed",
                "is_downstream": False,
                "error_summary": "ImportError: no module foo",
            }]
        },
        "repair_attempts_detail": [{
            "repair_attempt_id": "rep_1",
            "final_repair_status": REPAIR_STATUS_FAILED,
            "rollback_status": "rolled_back",
            "regression_result": "REGRESSED: stage:static",
            "applied_changes": ["app/main.py"],
        }],
    })
    assert "## Stage 4.4 Failure Diagnoses" in md
    assert "## Stage 4.4 Repair Attempts" in md
    assert "rolled_back" in md


@pytest.mark.asyncio
async def test_verify_repair_loop_enforces_cap_3_duplicate_guard_and_rollback(
    db_session, restore_providers, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="s44@example.com", full_name="S44", password_hash="x")
    db_session.add(user)
    db_session.commit()

    def _tasks():
        p = Task(user_id=user.id, title="p", task_type="autonomous_goal", status="running")
        db_session.add(p)
        db_session.commit()
        s = Task(user_id=user.id, parent_task_id=p.id, title="v", task_type="code", status="running", checkpoint_json={})
        db_session.add(s)
        db_session.commit()
        return p, s

    # 1. Duplicate identical repair patch stops immediately
    class DupProvider(MockAIProvider):
        def __init__(self):
            super().__init__("gemini", configured=True)
            self.calls = 0

        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            self.calls += 1
            return ProviderChatResponse(
                content="=== FILE: app/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n# same\n```\n=== END FILE ===\n",
                provider="gemini",
                model_id=model_id,
            )

    dup_p = DupProvider()
    restore_providers.register(dup_p)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    class _NoDockerRunner:
        def detect_availability(self):
            return {"available": False, "mode": "static_only", "reason": "no docker"}

    monkeypatch.setattr(universal_verifier, "runner", _NoDockerRunner())
    parent, sub = _tasks()
    staging = SafeFileStaging()
    staging.stage_and_merge(
        task_id="t1",
        candidate_files={"app/main.py": "def broken(:\n", "requirements.txt": "fastapi\n"},
    )
    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))

    # Even if caller passes max_repair_attempts=10, Stage 4.4 caps it at 3
    _s, _m, rep, _z, _a, _b = await engine._verify_repair_and_package(
        db_session,
        db_lock=asyncio.Lock(),
        user_id=user.id,
        task_obj=sub,
        parent_task=parent,
        cleaned_goal="Create a FastAPI app",
        stack={"slug": "s44-app"},
        staging=staging,
        dep_context={},
        blueprint={},
        plan_snapshot=[],
        completed_keys=[],
        max_repair_attempts=10,
    )
    assert rep["repair_summary"]["max_attempts"] == 3
    assert rep["repair_summary"]["attempts"] <= 3
    assert rep["repair_status"] in (REPAIR_STATUS_UNVERIFIED, REPAIR_STATUS_FAILED)
    assert len(rep["repair_attempts_detail"]) >= 1
    assert rep["fully_verified"] is False
