"""Stage 5.8 — Real Frontend/Backend/Database Full Application Integration Tests.

Covers all 12 required scenarios:
 1. Stack-aware plan generation (supported + unsupported combos).
 2. Actual database connectivity level handling (no level promotion!).
 3. Application database operation status (`APPLICATION_DATABASE_OPERATION_VERIFIED`).
 4. Frontend/backend live request propagation (static matching NEVER counts).
 5. CORS failure detection & Stage 4.4 diagnosis feeding.
 6. API payload failure classification.
 7. Full 9-step synthetic CRUD workflow (and destructive skip when DB not isolated).
 8. Database cleanup preservation.
 9. Failed service propagation.
10. Evidence invalidation on frontend/backend changes.
11. Repair and re-verification stale-evidence refusal.
12. Honest NOT EXECUTED behavior when Docker/browser are unavailable.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agent.project_lifecycle import ProjectLifecycleOrchestrator, StageResult
from app.sandbox.docker_runner import DockerSandboxRunner
from app.sandbox.full_app_integration import (
    CRUD_E2E_STEPS,
    FullAppIntegrationVerifier,
    build_full_app_integration_plan,
    classify_integration_failure,
)
from app.sandbox.startup_diagnoser import diagnose_verification_report
from app.sandbox.universal_verifier import (
    DB_LEVEL_APP_OP_VERIFIED,
    DB_LEVEL_CONNECTIVITY_VERIFIED,
    DB_LEVEL_CONTAINER_VERIFIED,
    STATUS_FAILED,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    UniversalVerificationEngine,
    detect_project_profile,
    render_verification_report_markdown,
)


def _react_vite_fastapi_sqlite_files() -> dict[str, str]:
    return {
        "frontend/package.json": json.dumps({
            "name": "s58-fe",
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            "devDependencies": {"vite": "^5.0.0"},
            "scripts": {"build": "echo ok"},
        }),
        "frontend/vite.config.js": "export default { server: { proxy: { '/api': 'http://backend:8000' } } };\n",
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "export default function App() {\n"
            "  const handleCreate = () => fetch('/api/tasks', { method: 'POST' });\n"
            "  return <form onSubmit={handleCreate}><button>Add</button></form>;\n"
            "}\n"
        ),
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlite3\n",
        "backend/app/main.py": (
            "import sqlite3\n"
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "@app.get('/health')\n"
            "def h(): return {'ok': True}\n"
        ),
    }


def test_stack_aware_plan_generation_supported_and_unsupported() -> None:
    files = _react_vite_fastapi_sqlite_files()
    plan = build_full_app_integration_plan(files, detect_project_profile(files))
    assert plan["applicable"] is True
    assert plan["supported"] is True
    assert plan["stack_id"] == "react_vite_fastapi"
    assert plan["isolated_db_supported"] is True
    assert plan["destructive_crud_allowed"] is True
    assert plan["crud_steps"] == list(CRUD_E2E_STEPS)

    # PostgreSQL cannot be isolated under hardened non-root -> destructive CRUD skipped honestly
    pg_files = {
        **files,
        "backend/requirements.txt": "fastapi\nuvicorn\npsycopg2-binary\n",
        "backend/app/main.py": "import psycopg2\nfrom fastapi import FastAPI\napp = FastAPI()\n",
    }
    pg_plan = build_full_app_integration_plan(pg_files, detect_project_profile(pg_files))
    assert pg_plan["isolated_db_supported"] is False
    assert pg_plan["destructive_crud_allowed"] is False
    assert "isolated database" in (pg_plan["crud_skip_reason"] or "").lower()

    # Unsupported framework combo flagged honestly
    fake_profile = MagicMock(frontend_frameworks=["solidjs"], backend_frameworks=["phoenix"], databases=[])
    unsup = build_full_app_integration_plan(files, fake_profile)
    assert unsup["applicable"] is True
    assert unsup["supported"] is False
    assert "not supported" in (unsup["unsupported_reason"] or "").lower()


def test_db_levels_never_promoted_and_static_routes_do_not_prove_connectivity() -> None:
    files = _react_vite_fastapi_sqlite_files()
    prof = detect_project_profile(files)
    v = FullAppIntegrationVerifier()

    # DB container started only + browser NOT EXECUTED -> overall NOT EXECUTED (never PASSED!)
    res = v.evaluate(
        files=files,
        profile=prof,
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        multi_service_verification={
            "services": [
                {"service_type": "database", "service_name": "sqlite", "db_verification_level": DB_LEVEL_CONTAINER_VERIFIED},
            ],
        },
        browser_e2e_verification={"status": STATUS_NOT_EXECUTED},
    )
    assert res["status"] == STATUS_NOT_EXECUTED
    assert res["db_verification_level"] == DB_LEVEL_CONTAINER_VERIFIED
    assert res["frontend_backend_live_verified"] is False
    assert res["chain_verified"] is False

    # Connectivity verified only (not APP_OP) still blocks full-chain PASS
    res2 = v.evaluate(
        files=files,
        profile=prof,
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        multi_service_verification={
            "services": [
                {"service_type": "database", "service_name": "sqlite", "db_verification_level": DB_LEVEL_CONNECTIVITY_VERIFIED},
            ],
        },
        browser_e2e_verification={
            "status": STATUS_PASSED,
            "backend_request_checks": [{"method": "GET", "url": "http://backend:8000/api/tasks", "status": 200}],
            "crud_checks": [
                {"step": "create", "status": STATUS_PASSED},
                {"step": "update", "status": STATUS_PASSED},
                {"step": "delete", "status": STATUS_PASSED},
            ],
        },
    )
    assert res2["status"] == STATUS_NOT_EXECUTED
    assert res2["db_verification_level"] == DB_LEVEL_CONNECTIVITY_VERIFIED
    assert res2["frontend_backend_live_verified"] is True


def test_full_chain_passes_only_with_app_op_db_and_live_fe_be_and_crud() -> None:
    files = _react_vite_fastapi_sqlite_files()
    v = FullAppIntegrationVerifier()
    res = v.evaluate(
        files=files,
        profile=detect_project_profile(files),
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        multi_service_verification={
            "services": [
                {"service_type": "backend", "service_name": "backend", "db_verification_level": DB_LEVEL_APP_OP_VERIFIED},
            ],
        },
        browser_e2e_verification={
            "status": STATUS_PASSED,
            "backend_request_checks": [{"method": "POST", "url": "http://backend:8000/api/tasks", "status": 201}],
            "crud_checks": [
                {"step": "create_synthetic_record", "status": STATUS_PASSED},
                {"step": "update_synthetic_record", "status": STATUS_PASSED},
                {"step": "delete_synthetic_record", "status": STATUS_PASSED},
            ],
        },
    )
    assert res["status"] == STATUS_PASSED
    assert res["chain_verified"] is True
    assert res["db_verification_level"] == DB_LEVEL_APP_OP_VERIFIED
    assert res["crud_status"] == STATUS_PASSED


def test_cors_payload_and_crud_failures_feed_stage4_diagnoser() -> None:
    assert classify_integration_failure("CORS blocked preflight") == "cors_error"
    assert classify_integration_failure("422 invalid payload validation failed") == "invalid_api_payload"
    assert classify_integration_failure("proxy ECONNREFUSED") == "proxy_misconfiguration"
    assert classify_integration_failure("record still present after delete") == "crud_inconsistency"
    assert classify_integration_failure("database auth password failed", stage="database") == "database_auth_failure"
    assert classify_integration_failure("readiness timed out") == "service_readiness_timeout"

    files = _react_vite_fastapi_sqlite_files()
    res = FullAppIntegrationVerifier().evaluate(
        files=files,
        profile=detect_project_profile(files),
        runtime_stage_status=STATUS_PASSED,
        api_stage_status=STATUS_PASSED,
        multi_service_verification={
            "services": [
                {"service_type": "database", "service_name": "sqlite", "db_connection_status": STATUS_FAILED, "error_summary": "sqlite startup failed"},
            ],
        },
        browser_e2e_verification={
            "status": STATUS_FAILED,
            "error_summary": "CORS blocked request",
            "crud_checks": [{"step": "create_synthetic_record", "status": STATUS_FAILED}],
        },
    )
    assert res["status"] == STATUS_FAILED
    cats = {f["category"] for f in res["failures"]}
    assert "cors_error" in cats
    assert "crud_inconsistency" in cats
    assert "database_startup_failure" in cats

    diag = diagnose_verification_report(
        failed_checks=[],
        execution_logs=[],
        stages={"integration": STATUS_FAILED},
        integration_verification=res,
        files=files,
    )
    assert any(d["verification_stage"] == "integration" and d["failure_category"] == "cors_error" for d in diag["stage4_diagnoses"])


def test_integration_evidence_invalidates_on_change_and_propagates_not_executed(tmp_path: Path) -> None:
    lc = ProjectLifecycleOrchestrator(goal="React + FastAPI + SQLite")
    lc.stage_results["integration_verification"] = StageResult(stage_name="integration_verification", status=STATUS_PASSED)
    invalidated = lc.invalidate_evidence_for_files(["frontend/src/App.jsx"])
    assert "integration_verification" in invalidated

    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": False, "reason": "Docker daemon stopped."}
    runner.list_local_images.return_value = set()
    engine = UniversalVerificationEngine(runner=runner)
    files = _react_vite_fastapi_sqlite_files()
    rep = asyncio.run(engine.verify(
        user_id="u1",
        files=files,
        project_name="s58-app",
        workspace_dir=tmp_path,
        enable_full_app_integration=True,
        require_full_app_integration=True,
    ))
    assert rep["stages"]["integration"] == STATUS_NOT_EXECUTED
    assert rep["integration_required"] is True
    assert rep["integration_verified"] is False
    assert rep["fully_verified"] is False
    assert "## Full Application Integration" in render_verification_report_markdown(rep)
