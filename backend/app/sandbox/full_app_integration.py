"""Stage 5.8 — Real Frontend / Backend / Database Full Application Integration Verifier.

Establishes (and NEVER fakes!) the full application chain:
    Frontend -> Backend API -> Database -> Backend response -> Frontend update

Key guarantees:
- Stack-aware integration planning for recognized stacks (React/Vite + FastAPI/Flask/
  Express/Spring Boot, React + backend stacks, backend + isolated DB); honestly marks
  unsupported combinations.
- Strictly separates:
    1. DATABASE_CONTAINER_VERIFIED
    2. DATABASE_CONNECTIVITY_VERIFIED
    3. APPLICATION_DATABASE_OPERATION_VERIFIED
  Never promotes a higher level from lower-level evidence.
- Never counts static route matching as live frontend-to-backend connectivity.
- Executes 9-step synthetic CRUD workflow checks only when CRUD AND an isolated
  disposable database are verified; skips destructive tests with explicit reason
  otherwise.
- Produces structured, secret-redacted failure diagnoses aligned with Stage 4.4.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from app.sandbox.browser_verifier import build_browser_e2e_plan, redact_browser_text
from app.sandbox.runtime_registry import get_database_runtime_spec
from app.sandbox.universal_verifier import (
    DB_LEVEL_APP_OP_VERIFIED,
    DB_LEVEL_CONNECTIVITY_VERIFIED,
    DB_LEVEL_CONTAINER_VERIFIED,
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
)

SUPPORTED_FULLSTACK_COMBINATIONS: dict[tuple[str, str], str] = {
    ("react", "fastapi"): "react_fastapi",
    ("react", "flask"): "react_flask",
    ("react", "express"): "react_express",
    ("react", "spring_boot"): "react_spring_boot",
    ("react", "node"): "react_express",
    ("vue", "fastapi"): "vue_fastapi",
    ("vue", "express"): "vue_express",
    ("vite", "fastapi"): "react_vite_fastapi",
    ("vite", "flask"): "react_vite_flask",
    ("vite", "express"): "react_vite_express",
    ("vite", "spring_boot"): "react_vite_spring_boot",
}

CRUD_E2E_STEPS: tuple[str, ...] = (
    "open_application",
    "create_synthetic_record",
    "verify_record_in_ui",
    "read_record_through_ui",
    "update_synthetic_record",
    "verify_updated_value",
    "delete_synthetic_record",
    "verify_record_removed_from_ui",
    "verify_backend_and_db_state",
)

INTEGRATION_FAILURE_CATEGORIES: frozenset[str] = frozenset({
    "database_startup_failure",
    "database_auth_failure",
    "backend_db_connection_failure",
    "invalid_api_payload",
    "frontend_api_base_url_failure",
    "cors_error",
    "proxy_misconfiguration",
    "failed_browser_request",
    "backend_response_parsing_failure",
    "frontend_runtime_exception",
    "crud_inconsistency",
    "service_readiness_timeout",
})


def _detect_vite_present(files: dict[str, str]) -> bool:
    for p, c in files.items():
        low = p.lower()
        if low.endswith(("vite.config.js", "vite.config.ts")):
            return True
        if low.endswith("package.json") and '"vite"' in (c or ""):
            return True
    return False


def build_full_app_integration_plan(files: dict[str, str], profile: Any) -> dict[str, Any]:
    """Builds a stack-aware integration verification plan; unsupported combos stay explicit."""
    fe_list = [str(f).lower() for f in (getattr(profile, "frontend_frameworks", None) or [])]
    be_list = [str(b).lower() for b in (getattr(profile, "backend_frameworks", None) or [])]
    db_list = [str(d).lower() for d in (getattr(profile, "databases", None) or [])]
    has_vite = _detect_vite_present(files)

    fe_key = fe_list[0] if fe_list else None
    be_key = be_list[0] if be_list else None

    stack_id: Optional[str] = None
    supported = False
    unsupported_reason: Optional[str] = None

    if fe_key and be_key:
        if has_vite and ("vite", be_key) in SUPPORTED_FULLSTACK_COMBINATIONS:
            stack_id = SUPPORTED_FULLSTACK_COMBINATIONS[("vite", be_key)]
            supported = True
        elif (fe_key, be_key) in SUPPORTED_FULLSTACK_COMBINATIONS:
            stack_id = SUPPORTED_FULLSTACK_COMBINATIONS[(fe_key, be_key)]
            supported = True
        else:
            unsupported_reason = f"Full-stack integration combination '{fe_key} + {be_key}' is not supported by automated verification."
    elif be_key and db_list:
        stack_id = f"{be_key}_with_db"
        supported = True
    else:
        return {
            "applicable": False,
            "supported": False,
            "stack_id": None,
            "unsupported_reason": None,
            "frontend_framework": fe_key,
            "backend_framework": be_key,
            "databases": db_list,
            "isolated_db_supported": False,
            "destructive_crud_allowed": False,
            "crud_skip_reason": None,
            "crud_steps": [],
            "chain": [],
        }

    # Check whether ALL detected databases support safe hardened isolation
    isolated_db_ok = True
    db_blocker: Optional[str] = None
    for db_name in db_list:
        spec = get_database_runtime_spec(db_name)
        if not spec or not spec.supports_hardened_non_root:
            isolated_db_ok = False
            db_blocker = (
                spec.limitation_reason
                if spec and spec.limitation_reason
                else f"Database '{db_name}' cannot run under isolated hardened constraints."
            )
            break

    browser_plan = build_browser_e2e_plan(files, profile) if fe_key else {"supports_crud_workflow": False}
    supports_crud = bool(browser_plan.get("supports_crud_workflow")) and bool(be_key)
    destructive_allowed = supports_crud and (not db_list or isolated_db_ok)
    crud_skip_reason: Optional[str] = None
    if supports_crud and not destructive_allowed:
        crud_skip_reason = f"Destructive CRUD tests skipped because isolated database could not be established: {db_blocker}"

    chain = (
        ["frontend", "backend_api", "database", "backend_response", "frontend_update"]
        if fe_key and be_key and db_list
        else (["frontend", "backend_api", "backend_response", "frontend_update"] if fe_key and be_key else ["backend_api", "database", "backend_response"])
    )

    return {
        "applicable": True,
        "supported": supported,
        "stack_id": stack_id,
        "unsupported_reason": unsupported_reason,
        "frontend_framework": fe_key,
        "backend_framework": be_key,
        "databases": db_list,
        "has_vite": has_vite,
        "isolated_db_supported": isolated_db_ok if db_list else False,
        "db_isolation_blocker": db_blocker,
        "destructive_crud_allowed": destructive_allowed,
        "crud_skip_reason": crud_skip_reason,
        "crud_steps": list(CRUD_E2E_STEPS) if destructive_allowed else [],
        "api_base_url": browser_plan.get("api_base_url") if isinstance(browser_plan, dict) else None,
        "has_dev_proxy": browser_plan.get("has_dev_proxy") if isinstance(browser_plan, dict) else False,
        "chain": chain,
    }


def classify_integration_failure(detail: str, *, stage: str = "integration") -> str:
    """Maps a sanitized integration error message into canonical Stage 5.8 categories."""
    low = (detail or "").lower()
    if "cors" in low or "access-control-allow-origin" in low:
        return "cors_error"
    if "proxy" in low:
        return "proxy_misconfiguration"
    if "timed out" in low or "timeout" in low:
        return "service_readiness_timeout"
    if "auth" in low and ("db" in low or "database" in low or "password" in low or "role" in low):
        return "database_auth_failure"
    if "database" in low or "sqlite" in low or "redis" in low or "postgres" in low or "mysql" in low or "mongo" in low:
        if "start" in low or "init" in low:
            return "database_startup_failure"
        return "backend_db_connection_failure"
    if "payload" in low or "validation" in low or "422" in low or "400" in low:
        return "invalid_api_payload"
    if "base url" in low or "econnrefused" in low or "api_url" in low:
        return "frontend_api_base_url_failure"
    if "json" in low or "parse" in low:
        return "backend_response_parsing_failure"
    if "crud" in low or "not found after create" in low or "still present after delete" in low:
        return "crud_inconsistency"
    if "console" in low or "typeerror" in low or "referenceerror" in low or "exception" in low:
        return "frontend_runtime_exception"
    if "browser" in low or "failed request" in low:
        return "failed_browser_request"
    return "backend_db_connection_failure" if stage == "database" else "failed_browser_request"


class FullAppIntegrationVerifier:
    """Evaluates end-to-end Frontend -> Backend -> DB integration strictly from live evidence."""

    def evaluate(
        self,
        *,
        files: dict[str, str],
        profile: Any,
        environment_result: Optional[dict[str, Any]] = None,
        runtime_stage_status: str = STATUS_NOT_EXECUTED,
        api_stage_status: str = STATUS_NOT_EXECUTED,
        multi_service_verification: Optional[dict[str, Any]] = None,
        browser_e2e_verification: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        plan = build_full_app_integration_plan(files, profile)
        if not plan["applicable"]:
            return {
                "status": STATUS_NOT_APPLICABLE,
                "supported": False,
                "stack_id": None,
                "db_verification_level": None,
                "frontend_backend_live_verified": False,
                "crud_status": STATUS_NOT_APPLICABLE,
                "crud_checks": [],
                "crud_skip_reason": None,
                "chain_verified": False,
                "failures": [],
                "error_summary": None,
                "skip_reason": "Project stack does not require full-application integration verification.",
                "plan": plan,
            }

        if not plan["supported"]:
            return {
                "status": STATUS_NOT_EXECUTED,
                "supported": False,
                "stack_id": plan["stack_id"],
                "db_verification_level": None,
                "frontend_backend_live_verified": False,
                "crud_status": STATUS_NOT_EXECUTED,
                "crud_checks": [],
                "crud_skip_reason": plan["unsupported_reason"],
                "chain_verified": False,
                "failures": [],
                "error_summary": plan["unsupported_reason"],
                "skip_reason": plan["unsupported_reason"],
                "plan": plan,
            }

        failures: list[dict[str, Any]] = []
        ms = multi_service_verification if isinstance(multi_service_verification, dict) else {}
        be_ver = browser_e2e_verification if isinstance(browser_e2e_verification, dict) else {}
        env = environment_result if isinstance(environment_result, dict) else {}

        # 1. Derive honest DB verification level (never promote lower -> higher!)
        db_level: Optional[str] = None
        if plan["databases"]:
            svcs = [s for s in (ms.get("services") or []) if isinstance(s, dict)]
            be_svcs = [s for s in svcs if s.get("service_type") == "backend"]
            db_svcs = [s for s in svcs if s.get("service_type") in ("database", "cache")]
            levels = {s.get("db_verification_level") for s in be_svcs + db_svcs if s.get("db_verification_level")}
            if DB_LEVEL_APP_OP_VERIFIED in levels and runtime_stage_status == STATUS_PASSED and api_stage_status == STATUS_PASSED:
                db_level = DB_LEVEL_APP_OP_VERIFIED
            elif DB_LEVEL_CONNECTIVITY_VERIFIED in levels:
                db_level = DB_LEVEL_CONNECTIVITY_VERIFIED
            elif DB_LEVEL_CONTAINER_VERIFIED in levels:
                db_level = DB_LEVEL_CONTAINER_VERIFIED
            for dbs in db_svcs:
                if dbs.get("db_connection_status") == STATUS_FAILED:
                    err = redact_browser_text(dbs.get("error_summary") or "Database verification failed.") or ""
                    failures.append({
                        "category": classify_integration_failure(err, stage="database"),
                        "service": dbs.get("service_name"),
                        "summary": err,
                    })

        # 2. Live frontend-to-backend request check (static matching NEVER counts!)
        fe_be_live = False
        if plan["frontend_framework"] and plan["backend_framework"]:
            be_st = be_ver.get("status", STATUS_NOT_EXECUTED)
            be_reqs = list(be_ver.get("backend_request_checks") or [])
            if be_st == STATUS_PASSED and (be_reqs or env.get("frontend_backend_connectivity") == STATUS_PASSED):
                fe_be_live = True
            elif be_st == STATUS_FAILED or env.get("frontend_backend_connectivity") == STATUS_FAILED:
                err = redact_browser_text(be_ver.get("error_summary") or env.get("error_summary") or "Frontend/backend integration failed.") or ""
                failures.append({
                    "category": classify_integration_failure(err, stage="browser_e2e"),
                    "service": "frontend",
                    "summary": err,
                })
        elif plan["backend_framework"]:
            fe_be_live = runtime_stage_status == STATUS_PASSED and api_stage_status == STATUS_PASSED

        # 3. End-to-end CRUD workflow status
        crud_checks = [c for c in (be_ver.get("crud_checks") or []) if isinstance(c, dict)]
        if not plan["crud_steps"]:
            crud_status = STATUS_NOT_EXECUTED if plan["crud_skip_reason"] else STATUS_NOT_APPLICABLE
            crud_skip = plan["crud_skip_reason"]
        elif crud_checks:
            if any(c.get("status") == STATUS_FAILED for c in crud_checks):
                crud_status = STATUS_FAILED
                crud_skip = None
                failures.append({
                    "category": "crud_inconsistency",
                    "service": "fullstack",
                    "summary": "One or more end-to-end CRUD workflow steps failed.",
                })
            elif all(c.get("status") == STATUS_PASSED for c in crud_checks) and len(crud_checks) >= 3:
                crud_status = STATUS_PASSED
                crud_skip = None
            else:
                crud_status = STATUS_NOT_EXECUTED
                crud_skip = "Incomplete CRUD verification evidence."
        else:
            crud_status = STATUS_NOT_EXECUTED
            crud_skip = "Live browser CRUD workflow was NOT executed."

        # 4. Overall full-chain verdict
        db_ok = (not plan["databases"]) or (db_level == DB_LEVEL_APP_OP_VERIFIED)
        crud_ok = (crud_status in (STATUS_PASSED, STATUS_NOT_APPLICABLE))
        if failures or runtime_stage_status == STATUS_FAILED or api_stage_status == STATUS_FAILED or env.get("status") == STATUS_FAILED:
            overall = STATUS_FAILED
            chain_ok = False
            skip_r = None
            err_sum = "; ".join(f"{f['category']}: {f['summary']}" for f in failures[:3]) or "Integration verification failed."
        elif fe_be_live and db_ok and crud_ok:
            overall = STATUS_PASSED
            chain_ok = True
            skip_r = None
            err_sum = None
        else:
            overall = STATUS_NOT_EXECUTED
            chain_ok = False
            reasons: list[str] = []
            if plan["databases"] and db_level != DB_LEVEL_APP_OP_VERIFIED:
                reasons.append(f"DB verification level is {db_level or 'NONE'} ({DB_LEVEL_APP_OP_VERIFIED} required).")
            if plan["frontend_framework"] and not fe_be_live:
                reasons.append("Live browser-originated frontend-to-backend requests were NOT executed.")
            if crud_status == STATUS_NOT_EXECUTED and crud_skip:
                reasons.append(crud_skip)
            skip_r = " ".join(reasons)[:400] or "Full application integration was NOT executed."
            err_sum = skip_r

        return {
            "status": overall,
            "supported": True,
            "stack_id": plan["stack_id"],
            "db_verification_level": db_level,
            "frontend_backend_live_verified": fe_be_live,
            "crud_status": crud_status,
            "crud_checks": crud_checks,
            "crud_skip_reason": crud_skip,
            "chain_verified": chain_ok,
            "failures": failures,
            "error_summary": redact_browser_text(err_sum, limit=400) if err_sum else None,
            "skip_reason": redact_browser_text(skip_r, limit=400) if skip_r else None,
            "plan": plan,
        }
