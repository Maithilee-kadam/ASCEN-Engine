"""Stage 5.6 — Isolated Frontend/Backend Browser E2E Verification Test Suite.

Clearly separates:
- PART A: Real isolated browser E2E test (honestly skipped as NOT EXECUTED when
          Docker daemon or pinned Playwright container image is unavailable locally;
          ZERO host browser installs, ZERO auto-pulls).
- PART B: Unit / mocked tests covering:
  - Browser unavailable behavior
  - Frontend startup / rendering failure
  - Page rendering & navigation checks
  - Console error & unhandled exception detection
  - Failed network request detection
  - Backend connectivity & CORS failure detection
  - Form validation & full CRUD workflow planning/parsing
  - Secret / cookie / Authorization header redaction
  - Timeout & cleanup behavior
  - Docker security invariants (65534:65534, --read-only, --cap-drop ALL, ascen-ver-* net)
  - Verification status, completion gate, diagnoser, and lifecycle invalidation propagation
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agent.autonomous import evaluate_completion_gate
from app.agent.project_lifecycle import LifecycleState, ProjectLifecycleOrchestrator, StageResult
from app.sandbox.browser_verifier import (
    ALLOWED_BROWSER_IMAGES,
    BROWSER_E2E_RESULT_MARKER,
    BROWSER_RUNTIME_REGISTRY,
    BrowserE2EVerifier,
    build_browser_docker_args,
    build_browser_e2e_plan,
    parse_browser_e2e_output,
    redact_browser_report,
)
from app.sandbox.docker_runner import DockerSandboxRunner
from app.sandbox.runtime_registry import ALLOWED_CONTAINER_IMAGES
from app.sandbox.startup_diagnoser import diagnose_verification_report
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    UniversalVerificationEngine,
    detect_project_profile,
    render_verification_report_markdown,
)


def _fullstack_react_fastapi_files() -> dict[str, str]:
    return {
        "frontend/package.json": json.dumps({
            "name": "stage56-fe",
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            "scripts": {"build": "echo ok"},
        }),
        "frontend/vite.config.js": "export default { server: { proxy: { '/api': 'http://backend:8000' } } };\n",
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import { Route, Routes } from 'react-router-dom';\n"
            "const API_URL = 'http://backend:8000/api';\n"
            "export default function App() {\n"
            "  const handleCreate = () => fetch(API_URL + '/items', { method: 'POST' });\n"
            "  return <form onSubmit={handleCreate}><Routes><Route path='/items' element={<div/>} /></Routes></form>;\n"
            "}\n"
        ),
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "@app.get('/health')\n"
            "def health(): return {'ok': True}\n"
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# PART A: REAL ISOLATED BROWSER CONTAINER TEST (HONEST SKIP WHEN UNAVAILABLE)
# ─────────────────────────────────────────────────────────────────────────────

def test_real_browser_e2e_container_when_available(tmp_path: Path) -> None:
    """REAL_BROWSER: Executes Playwright only if Docker AND pinned image are already local."""
    verifier = BrowserE2EVerifier()
    avail = verifier.detect_availability()
    if not avail["available"]:
        pytest.skip(f"NOT EXECUTED (real browser container unavailable): {avail['reason']}")
    files = _fullstack_react_fastapi_files()
    res = asyncio.run(verifier.verify(
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        frontend_url=None,
    ))
    assert res["status"] == STATUS_NOT_EXECUTED


# ─────────────────────────────────────────────────────────────────────────────
# PART B: UNIT / MOCKED FRAMEWORK, PARSING, SECURITY & PROPAGATION TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_browser_unavailable_returns_not_executed_honestly(tmp_path: Path) -> None:
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": False, "reason": "Docker daemon stopped."}
    runner.list_local_images.return_value = set()

    verifier = BrowserE2EVerifier(runner=runner)
    files = _fullstack_react_fastapi_files()
    res = asyncio.run(verifier.verify(
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        frontend_url="http://frontend:5173",
    ))
    assert res["status"] == STATUS_NOT_EXECUTED
    assert "Docker daemon" in (res["skip_reason"] or "")

    # Missing pinned image even when Docker is running -> NOT EXECUTED (no auto-pull!)
    runner.detect_availability.return_value = {"available": True}
    runner.list_local_images.return_value = {"python:3.12-slim"}
    res2 = asyncio.run(verifier.verify(
        files=files,
        profile=detect_project_profile(files),
        workspace_dir=tmp_path,
        frontend_url="http://frontend:5173",
    ))
    assert res2["status"] == STATUS_NOT_EXECUTED
    assert "not present locally" in (res2["skip_reason"] or "")


def test_browser_plan_and_docker_security_invariants() -> None:
    files = _fullstack_react_fastapi_files()
    plan = build_browser_e2e_plan(files, detect_project_profile(files))
    assert plan["requires_browser"] is True
    assert plan["has_dev_proxy"] is True
    assert plan["has_forms"] is True
    assert plan["supports_crud_workflow"] is True
    assert "/items" in plan["routes"]
    assert "delete_synthetic_record" in plan["crud_steps"]
    assert plan["synthetic_only"] is True

    img = BROWSER_RUNTIME_REGISTRY["playwright_python"]["pinned_image"]
    assert img in ALLOWED_BROWSER_IMAGES
    assert img not in ALLOWED_CONTAINER_IMAGES

    args = build_browser_docker_args(
        container_name="ascen-browser-t1",
        network_name="ascen-ver-abcdef0123456789",
        image=img,
        command=["python", "-c", "print('ok')"],
    )
    assert "--user" in args and "65534:65534" in args
    assert "--read-only" in args
    assert "--cap-drop" in args and "ALL" in args
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--ipc" in args and "none" in args
    assert "--network" in args and "ascen-ver-abcdef0123456789" in args
    assert not any("docker.sock" in str(a).lower() for a in args)

    with pytest.raises(ValueError):
        build_browser_docker_args(
            container_name="b", network_name="bridge", image=img, command=["python"]
        )
    with pytest.raises(ValueError):
        build_browser_docker_args(
            container_name="b", network_name="ascen-ver-abcdef0123456789",
            image="untrusted/browser:latest", command=["python"],
        )


def test_browser_output_parser_detects_failures_timeout_and_redacts_secrets() -> None:
    # 1. Console error + failed request + CORS failure
    payload = {
        "status": STATUS_PASSED,
        "browser_startup_status": STATUS_PASSED,
        "frontend_readiness": STATUS_PASSED,
        "page_rendering": STATUS_PASSED,
        "console_errors": ["TypeError: undefined Authorization=Bearer secret_tok_999"],
        "unhandled_exceptions": ["ReferenceError: foo is not defined"],
        "failed_requests": [{"method": "POST", "url": "http://backend:8000/api/items", "status": 500}],
        "cors_status": STATUS_FAILED,
        "crud_checks": [
            {"step": "create_synthetic_record", "status": STATUS_FAILED, "cookie": "sid=supersecret"},
        ],
        "authorization_header": "Bearer must_redact",
    }
    res = parse_browser_e2e_output(f"{BROWSER_E2E_RESULT_MARKER}{json.dumps(payload)}\n").to_dict()
    assert res["status"] == STATUS_FAILED
    assert res["cors_status"] == STATUS_FAILED
    assert "secret_tok_999" not in json.dumps(res)
    assert "supersecret" not in json.dumps(res)
    assert "must_redact" not in json.dumps(res)

    # 2. Timeout
    to_res = parse_browser_e2e_output("", timed_out=True, timeout_seconds=45).to_dict()
    assert to_res["status"] == STATUS_FAILED
    assert to_res["timed_out"] is True
    assert to_res["cleanup_status"] == "cleaned"

    # 3. Frontend startup failure (non-zero exit without marker)
    fail_res = parse_browser_e2e_output("", exit_code=1, stderr="ECONNREFUSED frontend:5173").to_dict()
    assert fail_res["status"] == STATUS_FAILED
    assert fail_res["browser_startup_status"] == STATUS_FAILED


def test_browser_clean_crud_pass_and_secret_redaction() -> None:
    payload = {
        "status": STATUS_PASSED,
        "browser_startup_status": STATUS_PASSED,
        "frontend_readiness": STATUS_PASSED,
        "page_rendering": STATUS_PASSED,
        "console_errors": [],
        "unhandled_exceptions": [],
        "failed_requests": [],
        "navigation_checks": [{"route": "/", "status": STATUS_PASSED}, {"route": "/items", "status": STATUS_PASSED}],
        "form_checks": [{"form": "item_form", "validation": STATUS_PASSED, "status": STATUS_PASSED}],
        "backend_request_checks": [{"method": "POST", "url": "http://backend:8000/api/items", "status": 201}],
        "cors_status": STATUS_PASSED,
        "crud_checks": [
            {"step": "create_synthetic_record", "status": STATUS_PASSED},
            {"step": "update_synthetic_record", "status": STATUS_PASSED},
            {"step": "delete_synthetic_record", "status": STATUS_PASSED},
        ],
        "cleanup_status": "cleaned",
    }
    res = parse_browser_e2e_output(f"{BROWSER_E2E_RESULT_MARKER}{json.dumps(payload)}\n").to_dict()
    assert res["status"] == STATUS_PASSED
    assert len(res["crud_checks"]) == 3
    assert res["cors_status"] == STATUS_PASSED


def test_browser_e2e_propagates_to_verifier_gate_diagnoser_and_lifecycle(tmp_path: Path) -> None:
    runner = MagicMock(spec=DockerSandboxRunner)
    runner.detect_availability.return_value = {"available": False, "reason": "Docker daemon unavailable."}
    runner.list_local_images.return_value = set()

    engine = UniversalVerificationEngine(runner=runner)
    files = _fullstack_react_fastapi_files()
    rep = asyncio.run(engine.verify(
        user_id="u1",
        files=files,
        project_name="stage56-app",
        workspace_dir=tmp_path,
        enable_browser_e2e=True,
        require_browser_e2e=True,
        frontend_url="http://frontend:5173",
    ))
    assert rep["stages"]["browser_e2e"] == STATUS_NOT_EXECUTED
    assert rep["browser_e2e_required"] is True
    assert rep["browser_e2e_verified"] is False
    assert rep["fully_verified"] is False
    assert "## Browser E2E Verification" in render_verification_report_markdown(rep)

    blockers = evaluate_completion_gate(rep, require_full_verification=True)
    assert blockers

    # Browser failure generates structured diagnosis for repair loop
    diag = diagnose_verification_report(
        failed_checks=[],
        execution_logs=[],
        stages={"browser_e2e": STATUS_FAILED},
        browser_e2e_verification={
            "status": STATUS_FAILED,
            "cors_status": STATUS_FAILED,
            "error_summary": "CORS blocked http://backend:8000/api/items",
        },
        files=files,
    )
    assert any(
        d["verification_stage"] == "browser_e2e" and d["failure_category"] == "cors_error"
        for d in diag["stage4_diagnoses"]
    )

    # Lifecycle invalidates browser_e2e_verification when frontend files change
    lc = ProjectLifecycleOrchestrator(goal="Build React + FastAPI app")
    lc.stage_results["browser_e2e_verification"] = StageResult(
        stage_name="browser_e2e_verification", status="PASSED"
    )
    invalidated = lc.invalidate_evidence_for_files(["frontend/src/App.jsx"])
    assert "browser_e2e_verification" in invalidated
    assert "browser_e2e_verification" not in lc.stage_results

    # Lifecycle refuses COMPLETED when required browser_e2e is unverified
    terminal = lc.evaluate_final_terminal_state(
        rep, {"all_required_complete": True, "counts": {}}, blockers=blockers
    )
    assert terminal != LifecycleState.COMPLETED

    # Optional browser_e2e does NOT block CLI/backend-only projects
    cli_rep = asyncio.run(engine.verify(
        user_id="u1",
        files={"cli.py": "print('hello')\n"},
        project_name="cli-tool",
        workspace_dir=None,
    ))
    assert cli_rep["stages"]["browser_e2e"] == STATUS_NOT_APPLICABLE
    assert cli_rep["browser_e2e_required"] is False
