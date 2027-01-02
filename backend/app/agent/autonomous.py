import ast
import asyncio
import base64
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.agent.planner import PlannedStep, task_planner
from app.agent.project_builder import (
    ProjectRequirements,
    build_batch_prompt,
    build_blueprint_correction_prompt,
    build_continuation_prompt,
    build_requirements_extraction_prompt,
    check_frontend_backend_contract,
    compute_file_progress,
    detect_project_stack,
    enrich_blueprint_with_missing,
    extract_structured_requirements,
    format_budgeted_file_list,
    get_stack_rules,
    merge_requirements,
    parse_multi_file_output,
    parse_multi_file_output_detailed,
    parse_project_blueprint,
    parse_requirements_output,
    plan_generation_batches,
    render_folder_tree,
    resolve_honest_completion_status,
    resolve_relative_js_module,
    save_project_bundle,
    validate_blueprint_for_stack,
    validate_generated_modules,
    verify_project_files,
)
from app.agent.task_failover import (
    SafeFileStaging,
    TaskFailoverEngine,
    _normalize_provenance_value,
    compute_adaptive_batch_size,
    default_output_validator,
    is_lightweight_coding_model,
    merge_parse_diagnostics,
    model_degradation_tracker,
    sanitize_batch_provenance,
    sanitize_degradation_avoided,
    task_failover,
    validate_batch_output_quality,
)
from app.sandbox.project_verifier import project_verifier
from app.sandbox.universal_verifier import (
    render_verification_report_markdown,
    universal_verifier,
)
from app.agent.tools import (
    AgentToolRegistry,
    agent_tools,
    extract_code_blocks,
    is_website_goal,
)
from app.core.config import get_settings
from app.core.exceptions import (
    ApprovalRequiredError,
    AscenException,
    BudgetExceededError,
    NotFoundError,
    TaskCancelledError,
)
from app.database.models import FileRecord, Task
from app.integrations.base import ChatMessage
from app.router.omni_router import OmniRouter, RouteAttemptEvent, omni_router
from app.router.token_budget import BudgetLimits
from app.schemas.agent import (
    AgentGoalFileArtifact,
    AgentGoalResponse,
    AgentGoalStepSummary,
)
from app.security.file_validation import resolve_user_storage_path, save_user_file
from app.services.rendering_service import rendering_service
from app.tasks.events import task_event_bus
from app.tasks.executor import task_executor
from app.tasks.manager import task_manager

_MAX_BATCH_PROVENANCE = 60


_safe_prov_str = _normalize_provenance_value


def _make_batch_provenance_record(
    *,
    batch_key: str,
    provider: Any,
    model_id: Any,
    tokens_out: Any,
    output_chars: Any,
    finish_reason: Any,
    truncated: bool,
    files_received: int,
    files_expected: int,
) -> dict[str, Any]:
    """Builds a bounded, secret-free provenance record for one batch/continuation/repair call."""
    return {
        "batch_key": _safe_prov_str(batch_key),
        "provider": _safe_prov_str(provider),
        "model_id": _safe_prov_str(model_id),
        "tokens_out": int(tokens_out) if isinstance(tokens_out, int) and not isinstance(tokens_out, bool) else 0,
        "output_chars": max(int(output_chars or 0), 0),
        "finish_reason": _safe_prov_str(finish_reason, fallback="unknown") if finish_reason is not None else None,
        "truncated": bool(truncated),
        "files_received": max(int(files_received or 0), 0),
        "files_expected": max(int(files_expected or 0), 0),
    }


def _upsert_batch_provenance(
    records: list[dict[str, Any]],
    new_record: dict[str, Any],
    *,
    max_entries: int = _MAX_BATCH_PROVENANCE,
) -> list[dict[str, Any]]:
    """Updates an entry matching batch_key or appends, capped at max_entries."""
    key = new_record.get("batch_key")
    updated: list[dict[str, Any]] = []
    replaced = False
    for existing in records or []:
        if not isinstance(existing, dict):
            continue
        if existing.get("batch_key") == key:
            if not replaced:
                updated.append(new_record)
                replaced = True
            continue
        updated.append(existing)
    if not replaced:
        updated.append(new_record)
    if len(updated) > max_entries:
        updated = updated[-max_entries:]
    return updated


def _merge_batch_provenance_lists(
    *lists: Optional[list[Any]],
    max_entries: int = _MAX_BATCH_PROVENANCE,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for lst in lists:
        if not isinstance(lst, list):
            continue
        for item in lst:
            if isinstance(item, dict) and item.get("batch_key"):
                merged = _upsert_batch_provenance(merged, dict(item), max_entries=max_entries)
    return merged


def _compute_step_token_budget(step_key: str, capability: str) -> int:
    """Single source of truth for step output-token budgets across run_goal and resume_goal."""
    if step_key in ("build_backend", "build_frontend", "build_project"):
        return 8000
    if step_key == "plan_project":
        return 8192
    if step_key == "build_docs":
        return 3000
    return 5000 if capability == "code" else 1800


def _resolve_honest_task_status(
    verification_result: Optional[dict[str, Any]],
    *,
    has_bundle: bool,
) -> dict[str, Any]:
    """Single source of truth mapping verification outcomes to honest task statuses."""
    return resolve_honest_completion_status(verification_result, has_bundle=has_bundle)


def _merge_file_provenance_dicts(
    *mappings: Optional[dict[str, Any]],
    max_files: int = 200,
) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for m in mappings:
        if not isinstance(m, dict):
            continue
        for rel_path, entry in m.items():
            if not isinstance(rel_path, str) or not isinstance(entry, dict):
                continue
            merged[rel_path] = dict(entry)
    if len(merged) > max_files:
        keys = sorted(merged.keys())[:max_files]
        merged = {k: merged[k] for k in keys}
    return merged


def _build_parent_checkpoint(
    existing_cp: Optional[dict[str, Any]],
    *,
    file_ids: list[str],
    verification: Optional[dict[str, Any]] = None,
    blueprint: Optional[dict[str, Any]] = None,
    batch_provenance: Optional[list[dict[str, Any]]] = None,
    file_provenance: Optional[dict[str, Any]] = None,
    awaiting_approval: Optional[list[str]] = None,
    incomplete_reason: Optional[str] = None,
    completion_blockers: Optional[list[str]] = None,
    blueprint_validation: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Builds a merged, secret-free parent checkpoint preserving prior blueprint and provenance."""
    prev = existing_cp if isinstance(existing_cp, dict) else {}
    resolved_bp = (
        blueprint
        if (isinstance(blueprint, dict) and blueprint.get("required_files"))
        else (prev.get("blueprint") if isinstance(prev.get("blueprint"), dict) else None)
    )
    merged_batch_prov = _merge_batch_provenance_lists(
        prev.get("batch_provenance"),
        batch_provenance,
    )
    merged_file_prov = _merge_file_provenance_dicts(
        prev.get("file_provenance"),
        file_provenance,
    )
    cp: dict[str, Any] = {
        "file_ids": list(file_ids),
        "verification": verification if verification is not None else prev.get("verification"),
        "blueprint": resolved_bp,
        "batch_provenance": merged_batch_prov,
        "file_provenance": merged_file_prov,
    }
    if awaiting_approval is not None:
        cp["awaiting_approval"] = list(awaiting_approval)
    elif "awaiting_approval" in prev:
        cp["awaiting_approval"] = prev["awaiting_approval"]
    if incomplete_reason is not None:
        cp["incomplete_reason"] = incomplete_reason
    if completion_blockers is not None:
        cp["completion_blockers"] = list(completion_blockers)
    if blueprint_validation is not None:
        cp["blueprint_validation"] = blueprint_validation
    elif "blueprint_validation" in prev:
        cp["blueprint_validation"] = prev["blueprint_validation"]
    if "lifecycle" in prev:
        cp["lifecycle"] = prev["lifecycle"]
    for _m5_key in (
        "reverified",
        "reverified_at",
        "report_generated_at",
        "verification_status",
        "completion_status",
        "verification_summary",
        "original_verification",
        "latest_verification_report_file_id",
        "latest_verification_report_url",
    ):
        if _m5_key in prev:
            cp[_m5_key] = prev[_m5_key]
    return cp


AGENT_SYSTEM_PROMPT = (
    "You are ASCEN Engine's autonomous software and planning agent. "
    "Produce complete, accurate, self-contained deliverables without placeholders "
    "or TODO comments. When generating HTML websites, return the complete HTML5 document "
    "inside a single ```html fenced code block with embedded CSS and clean JavaScript."
)


def _to_file_artifact(record: FileRecord) -> AgentGoalFileArtifact:
    return AgentGoalFileArtifact(
        file_id=record.id,
        name=record.original_name,
        mime_type=record.mime_type,
        size_bytes=record.size_bytes,
        url=f"/api/v1/files/{record.id}/download",
    )


def compute_step_turn_limit(
    batch_count: int,
    *,
    base_limit: Optional[int] = None,
    max_cont_passes: int = 2,
) -> int:
    """Computes a bounded per-step turn limit scaled to planned batch count.

    Never lowers below base_limit and never weakens task-token or daily-user-token limits.
    """
    base = int(base_limit if base_limit is not None else get_settings().AGENT_MAX_TURNS_PER_TASK)
    count = max(int(batch_count or 1), 1)
    per_batch_budget = 1 + max(int(max_cont_passes), 0)
    scaled = count * per_batch_budget + 2
    ceiling = max(base * 5, 60)
    return min(max(base, scaled), ceiling)


def _step_budget_limits(max_turns_per_task: int) -> BudgetLimits:
    """Returns BudgetLimits preserving configured token caps while adjusting only turn limit."""
    base = BudgetLimits.from_settings()
    return BudgetLimits(
        max_task_tokens=base.max_task_tokens,
        max_turns_per_task=max(int(max_turns_per_task), 1),
        max_user_daily_tokens=base.max_user_daily_tokens,
    )


_MAX_BLUEPRINT_CORRECTION_ATTEMPTS = 2
MAX_STAGE4_REPAIR_ATTEMPTS = 3
REPAIR_STATUS_VERIFIED = "REPAIRED_VERIFIED"
REPAIR_STATUS_UNVERIFIED = "REPAIRED_UNVERIFIED"
REPAIR_STATUS_FAILED = "REPAIR_FAILED"
REPAIR_STATUS_REQUIRED = "REPAIR_REQUIRED"


def _hash_repair_patch(candidate_files: dict[str, str]) -> str:
    import hashlib

    h = hashlib.sha256()
    for p in sorted(candidate_files.keys()):
        h.update(p.encode("utf-8", errors="ignore"))
        h.update(b"\x00")
        h.update((candidate_files[p] or "").encode("utf-8", errors="ignore"))
        h.update(b"\x01")
    return h.hexdigest()[:20]


def _detect_verification_regression(
    before_report: Optional[dict[str, Any]],
    after_report: Optional[dict[str, Any]],
) -> tuple[bool, list[str]]:
    """Returns (regressed, reasons) if any previously passing required stage or check flipped to FAILED."""
    if not isinstance(before_report, dict) or not isinstance(after_report, dict):
        return False, []
    reasons: list[str] = []
    before_stages = before_report.get("stages") or {}
    after_stages = after_report.get("stages") or {}
    for st_name, b_val in before_stages.items():
        if b_val == "PASSED" and after_stages.get(st_name) == "FAILED":
            reasons.append(f"stage:{st_name} regressed PASSED -> FAILED")
    before_checks = {
        c.get("name"): c for c in (before_report.get("checks") or [])
        if isinstance(c, dict) and c.get("required", True)
    }
    after_checks = {
        c.get("name"): c for c in (after_report.get("checks") or [])
        if isinstance(c, dict) and c.get("required", True)
    }
    for cname, b_chk in before_checks.items():
        if b_chk.get("passed") and cname in after_checks and not after_checks[cname].get("passed"):
            reasons.append(f"check:{cname} regressed PASSED -> FAILED")
    return bool(reasons), reasons


def _evaluate_repair_eligibility(report: dict[str, Any]) -> tuple[bool, str]:
    """Authoritative Stage 5.1.3 repair eligibility check.

    Stage 4.4 `stage4_diagnoses` always takes precedence over legacy
    `diagnosis['can_auto_repair']` so a generic legacy True flag can never
    override unsafe, non-repairable, or downstream-only diagnoses.
    """
    diag = report.get("diagnosis") or {}
    s4_diags = list(diag.get("stage4_diagnoses") or [])
    if s4_diags:
        root_diags = [d for d in s4_diags if isinstance(d, dict) and not d.get("is_downstream")]
        if not root_diags:
            return False, "downstream_only_diagnoses"
        safe_roots = [d for d in root_diags if bool(d.get("can_auto_repair"))]
        if not safe_roots:
            return False, "no_safe_root_cause_auto_repair"
        return True, f"eligible_root_cause_diagnoses:{len(safe_roots)}"
    if bool(diag.get("can_auto_repair")):
        return True, "eligible_legacy_diagnosis"
    return False, "missing_or_non_repairable_diagnosis"


def _classify_repair_outcome(
    before_report: dict[str, Any],
    after_report: dict[str, Any],
    *,
    regressed: bool,
) -> str:
    """Strictly classifies a repair outcome using verification evidence only."""
    if regressed:
        return REPAIR_STATUS_FAILED
    after_stages = after_report.get("stages") or {}
    if after_stages.get("static") == "FAILED" or any(v == "FAILED" for v in after_stages.values()):
        return REPAIR_STATUS_FAILED
    if not after_report.get("passed", False):
        return REPAIR_STATUS_FAILED
    # Check whether any required execution verification could not execute
    needs_exec = bool(
        after_report.get("runtime_required")
        or after_report.get("api_runtime_required")
        or after_report.get("multi_service_required")
    )
    if needs_exec and (
        (after_report.get("runtime_required") and not after_report.get("runtime_verified"))
        or (after_report.get("api_runtime_required") and not after_report.get("api_runtime_verified"))
        or (after_report.get("multi_service_required") and not after_report.get("multi_service_verified"))
    ):
        return REPAIR_STATUS_UNVERIFIED
    # If before had any NOT EXECUTED stage that still did not run, stay honest
    if any(after_stages.get(k) == "NOT EXECUTED" for k in ("runtime", "api_runtime", "multi_service")):
        return REPAIR_STATUS_UNVERIFIED
    return REPAIR_STATUS_VERIFIED


def _truncate_blocker_text(text: str, limit: int = 320) -> str:
    """Truncates blocker detail on a whitespace boundary so filenames are not cut mid-extension."""
    s = str(text or "")
    if len(s) <= limit:
        return s
    cut = s.rfind(" ", 0, limit)
    if cut >= limit // 2:
        return s[:cut].rstrip(" ,;.") + "..."
    return s[:limit].rstrip() + "..."


def evaluate_completion_gate(
    report: Optional[dict[str, Any]],
    *,
    truncated_files: Optional[list[str]] = None,
    require_full_verification: bool = False,
    blueprint_validation: Optional[dict[str, Any]] = None,
    goal: Optional[str] = None,
    generated_files: Optional[dict[str, str]] = None,
    stack: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Returns blocking reasons preventing a generated project from being marked completed.

    Never treats PARTIALLY VERIFIED as FULLY VERIFIED.
    Never treats 'all planned files present' as equivalent to 'all requested requirements implemented'.
    Advisory integration warnings are kept separate from blocking failures.
    """
    blockers: list[str] = []
    if truncated_files:
        blockers.append(f"Truncated or incomplete file(s): {', '.join(list(truncated_files)[:6])}")
    if not report or not isinstance(report, dict):
        blockers.append("Verification report is missing.")
        return blockers

    comp = report.get("completeness_summary") or {}
    if comp.get("missing_required_files"):
        blockers.append(
            f"Missing required file(s): {', '.join(comp['missing_required_files'][:6])}"
        )
    if comp.get("empty_essential_files"):
        blockers.append(
            f"Empty essential file(s): {', '.join(comp['empty_essential_files'][:6])}"
        )
    if comp.get("missing_entrypoints"):
        blockers.append(
            f"Missing entry point(s): {', '.join(comp['missing_entrypoints'][:4])}"
        )
    if comp.get("missing_dependencies"):
        blockers.append(
            f"Missing declared dependencies: {', '.join(comp['missing_dependencies'][:4])}"
        )
    if comp.get("unresolved_local_imports"):
        blockers.append(
            f"Unresolved local imports: {'; '.join(str(x)[:160] for x in comp['unresolved_local_imports'][:4])}"
        )
    if comp.get("unmatched_api_calls"):
        blockers.append(
            f"Unmatched frontend/backend API call(s): {', '.join(str(x)[:100] for x in comp['unmatched_api_calls'][:6])}"
        )

    # Blueprint validation enforcement
    if isinstance(blueprint_validation, dict) and not blueprint_validation.get("valid", True):
        if blueprint_validation.get("missing_modules"):
            blockers.append(
                f"Incomplete blueprint — missing requested module(s): {', '.join(blueprint_validation['missing_modules'][:8])}"
            )
        if blueprint_validation.get("incomplete_slices"):
            blockers.append(
                f"Incomplete blueprint — incomplete vertical slice(s): {'; '.join(blueprint_validation['incomplete_slices'][:6])}"
            )
        if blueprint_validation.get("orphan_models"):
            blockers.append(
                f"Incomplete blueprint — orphan model(s): {', '.join(blueprint_validation['orphan_models'][:6])}"
            )
        bp_issues = list(blueprint_validation.get("issues") or [])
        if bp_issues and not (
            blueprint_validation.get("missing_modules")
            or blueprint_validation.get("incomplete_slices")
            or blueprint_validation.get("orphan_models")
        ):
            blockers.append("Blueprint validation failed: " + "; ".join(str(i)[:160] for i in bp_issues[:4]))

    # Requirement coverage enforcement against actual generated files
    req_val = report.get("requirement_validation")
    if goal and generated_files is not None:
        eff_stack = stack or detect_project_stack(goal)
        req_val = validate_generated_modules(generated_files, goal, eff_stack)
    if isinstance(req_val, dict) and not req_val.get("valid", True):
        if req_val.get("missing_modules"):
            blockers.append(
                f"Missing requested module(s): {', '.join(req_val['missing_modules'][:8])}"
            )
        if req_val.get("incomplete_slices"):
            blockers.append(
                f"Incomplete vertical slice(s): {'; '.join(req_val['incomplete_slices'][:6])}"
            )
        if req_val.get("orphan_models"):
            blockers.append(
                f"Orphan model(s) without repository/controller: {', '.join(req_val['orphan_models'][:6])}"
            )
        func_val = req_val.get("functional_validation") or {}
        if isinstance(func_val, dict) and not func_val.get("valid", True):
            f_bad = list(func_val.get("failed_results") or []) + list(func_val.get("not_verifiable_results") or [])
            if f_bad:
                summary_bits = [
                    f"{r['module']}:{r['capability']} ({r['status']})"
                    for r in f_bad[:6]
                ]
                blockers.append("Functional requirement check failed: " + ", ".join(summary_bits))
        req_issues = list(req_val.get("issues") or [])
        if req_issues and not (
            req_val.get("missing_modules")
            or req_val.get("incomplete_slices")
            or req_val.get("orphan_models")
            or (isinstance(func_val, dict) and not func_val.get("valid", True))
        ):
            blockers.append("Missing requirements: " + "; ".join(_truncate_blocker_text(i, 320) for i in req_issues[:4]))

    stages = report.get("stages") or {}
    failed_stages = [k for k, v in stages.items() if v == "FAILED"]
    if not report.get("passed", False) or failed_stages:
        issues = list(report.get("issues") or [])
        if issues:
            blockers.append("Verification failed: " + "; ".join(_truncate_blocker_text(i, 320) for i in issues[:4]))
        elif failed_stages:
            blockers.append(f"Verification stage(s) failed: {', '.join(failed_stages)}")
        else:
            blockers.append("Mandatory verification did not pass.")

    # P0-5: Any required check returning NOT_VERIFIABLE / NOT_EXECUTED blocks completion & full verification
    req_unverified = [
        c["name"] for c in (report.get("checks") or [])
        if c.get("required", True) and c.get("status") in ("NOT_EXECUTED", "NOT_VERIFIABLE")
    ]
    if req_unverified:
        blockers.append(
            f"Required check(s) not verifiable: {', '.join(req_unverified[:6])}"
        )

    v_status = report.get("verification_status")
    if v_status == "NEEDS_REVIEW":
        blockers.append("Verification status is NEEDS_REVIEW — required checks could not be verified.")

    evidence_list = list(report.get("verification_evidence") or [])
    stale_required = [
        str(e.get("stage_name") or "stage")
        for e in evidence_list
        if isinstance(e, dict) and e.get("required") and e.get("stale")
    ]
    if stale_required:
        blockers.append(
            f"Stale verification evidence detected for required stage(s): {', '.join(stale_required[:6])}"
        )

    if report.get("packaging_failed"):
        blockers.append(
            f"Packaging failed: {report.get('packaging_error') or 'artifact creation blocked'}"
        )

    if require_full_verification and (
        report.get("overall_status") != "FULLY VERIFIED"
        or (v_status and v_status != "FULLY_VERIFIED")
        or (report.get("runtime_required") and not report.get("runtime_verified"))
        or (report.get("api_runtime_required") and not report.get("api_runtime_verified"))
        or (report.get("multi_service_required") and not report.get("multi_service_verified"))
        or (report.get("browser_e2e_required") and not report.get("browser_e2e_verified"))
        or (report.get("integration_required") and not report.get("integration_verified"))
    ):
        blockers.append(
            f"Verification level is {v_status or report.get('overall_status', 'UNVERIFIED')} (FULLY_VERIFIED required)."
        )
    elif report.get("runtime_required") and stages.get("runtime") == "FAILED":
        blockers.append("Required runtime verification failed.")
    elif report.get("api_runtime_required") and stages.get("api_runtime") == "FAILED":
        blockers.append("Required API runtime verification failed.")
    elif report.get("multi_service_required") and stages.get("multi_service") == "FAILED":
        blockers.append("Required multi-service verification failed.")
    elif report.get("browser_e2e_required") and stages.get("browser_e2e") == "FAILED":
        blockers.append("Required browser E2E verification failed.")
    elif report.get("integration_required") and stages.get("integration") == "FAILED":
        blockers.append("Required full-application integration verification failed.")

    rep_status = report.get("repair_status")
    if rep_status == REPAIR_STATUS_FAILED:
        blockers.append("Automatic repair failed verification (REPAIR_FAILED).")
    elif require_full_verification and rep_status in (REPAIR_STATUS_UNVERIFIED, REPAIR_STATUS_REQUIRED):
        blockers.append(f"Repair status is {rep_status} (verified repair evidence required for FULLY_VERIFIED).")
    return list(dict.fromkeys(blockers))


_REPAIR_PATH_RE = re.compile(
    r"""([A-Za-z0-9_./-]+\.(?:jsx|tsx|js|ts|mjs|cjs|java|py|go|rs|php|cs|vue|svelte|json|xml|properties|yml|yaml|toml|css|html))\b"""
)
_REPAIR_REL_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|export\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*)["'](\.[^"']+)["']"""
)
_REPAIR_TARGET_CHECK_NAMES = (
    "js_named_exports_match",
    "js_default_export_present",
    "js_service_contracts",
    "react_component_props",
    "js_imports_resolve",
    "js_react_namespace_import",
    "js_declared_dependencies",
    "js_mongoose_query_fields",
    "java_cross_file_references",
    "java_signature_arity",
    "java_jpa_repository_fields",
    "java_jpa_entity_keys",
    "java_local_imports_resolve",
    "java_optional_usage",
    "spring_boot_cors",
    "python_local_imports_resolve",
    "python_undefined_names",
    "python_cross_file_references",
    "python_sqlalchemy_model_fields",
    "frontend_backend_api_contract",
)


def _resolve_repair_rel_import(source_path: str, spec: str, all_files: set[str]) -> Optional[str]:
    return resolve_relative_js_module(
        source_path,
        spec,
        all_files,
        extensions=(".js", ".jsx", ".ts", ".tsx", ".mjs", ".css", ".json"),
        index_extensions=(".js", ".jsx", ".ts", ".tsx"),
    )


def _resolve_repair_java_import(java_import: str, all_files: set[str]) -> Optional[str]:
    suffix = java_import.replace(".", "/") + ".java"
    for p in all_files:
        if p.endswith(suffix):
            return p
    return None


def _resolve_repair_python_imports(source_path: str, content: str, all_files: set[str]) -> list[str]:
    """Resolve local Python imports (including relative imports) to workspace file paths."""
    try:
        tree = ast.parse(content or "", filename=source_path)
    except SyntaxError:
        return []

    norm_files = {p.replace("\\", "/").lstrip("./"): p for p in all_files}
    norm_source = source_path.replace("\\", "/").lstrip("./")
    src_dir = norm_source.rsplit("/", 1)[0] if "/" in norm_source else ""

    def _match_module_path(mod_parts: list[str], base_dirs: list[str]) -> Optional[str]:
        if not mod_parts:
            return None
        rel = "/".join(mod_parts)
        candidates: list[str] = []
        for base in base_dirs:
            prefix = f"{base}/" if base else ""
            candidates.append(f"{prefix}{rel}.py")
            candidates.append(f"{prefix}{rel}/__init__.py")
        for cand in candidates:
            if cand in norm_files:
                return norm_files[cand]
        for suffix in (f"/{rel}.py", f"/{rel}/__init__.py"):
            for norm_p, orig_p in norm_files.items():
                if norm_p.endswith(suffix) or norm_p == suffix.lstrip("/"):
                    return orig_p
        return None

    # Candidate root directories for absolute imports (e.g. backend/ when source is backend/app/routers/course.py)
    root_dirs: list[str] = [""]
    if "/" in norm_source:
        top = norm_source.split("/", 1)[0]
        if top not in root_dirs:
            root_dirs.insert(0, top)

    resolved: list[str] = []
    seen: set[str] = set()

    def _add(path: Optional[str]) -> None:
        if path and path != source_path and path not in seen:
            seen.add(path)
            resolved.append(path)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = [seg for seg in alias.name.split(".") if seg]
                _add(_match_module_path(parts, root_dirs))
        elif isinstance(node, ast.ImportFrom):
            level = int(node.level or 0)
            mod_parts = [seg for seg in (node.module or "").split(".") if seg]
            if level > 0:
                base_parts = src_dir.split("/") if src_dir else []
                up = level - 1
                if up > 0:
                    base_parts = base_parts[:-up] if up <= len(base_parts) else []
                rel_base = "/".join(base_parts)
                if mod_parts:
                    _add(_match_module_path(mod_parts, [rel_base]))
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    _add(_match_module_path(mod_parts + [alias.name], [rel_base]))
            else:
                if mod_parts:
                    _add(_match_module_path(mod_parts, root_dirs))
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    _add(_match_module_path(mod_parts + [alias.name], root_dirs))
    return resolved


def _collect_repair_context_files(
    report: dict[str, Any],
    merged_files: dict[str, str],
    truncated_files: Optional[list[str]] = None,
    *,
    max_total_chars: int = 14000,
    max_file_chars: int = 3500,
) -> list[tuple[str, str]]:
    """Collects broken files and their imported local dependency files within a strict budget."""
    if not merged_files:
        return []
    file_set = set(merged_files.keys())
    primary: list[str] = []
    deps: list[str] = []
    seen_primary: set[str] = set()
    seen_deps: set[str] = set()

    def _add_primary(path: str) -> None:
        norm = str(path or "").replace("\\", "/").lstrip("./")
        if norm in merged_files and norm not in seen_primary:
            seen_primary.add(norm)
            primary.append(norm)

    def _add_dep(path: str) -> None:
        norm = str(path or "").replace("\\", "/").lstrip("./")
        if norm in merged_files and norm not in seen_primary and norm not in seen_deps:
            seen_deps.add(norm)
            deps.append(norm)

    # 1. Explicitly truncated & empty essential files
    for p in truncated_files or []:
        _add_primary(p)
    comp = report.get("completeness_summary") or {}
    for p in comp.get("empty_essential_files") or []:
        _add_primary(p)

    # 2. Diagnosis targeted files
    diag = report.get("diagnosis") or {}
    for p in diag.get("targeted_files") or []:
        _add_primary(p)
    req_val_ctx = report.get("requirement_validation") or {}
    for p in req_val_ctx.get("affected_files") or []:
        _add_primary(p)

    # 3. Paths extracted from failed checks (especially JS & Java verification errors)
    for chk in report.get("failed_checks") or []:
        if not chk.get("required", True) and chk.get("name") not in _REPAIR_TARGET_CHECK_NAMES:
            continue
        detail = str(chk.get("detail") or "")
        for m in _REPAIR_PATH_RE.findall(detail):
            _add_primary(m)
    for fd in diag.get("findings") or []:
        for af in fd.get("affected_files") or []:
            if isinstance(af, dict) and af.get("file"):
                _add_primary(af["file"])
        for m in _REPAIR_PATH_RE.findall(str(fd.get("message") or "")):
            _add_primary(m)

    # 3b. Paths extracted from compiler/build/test execution_logs (stderr + stdout)
    for log_entry in report.get("execution_logs") or []:
        if log_entry.get("status") not in ("failed", "timeout", "error"):
            continue
        blob = "\n".join(
            str(log_entry.get(k) or "")
            for k in ("stderr", "stdout", "error_message")
        )
        for m in _REPAIR_PATH_RE.findall(blob):
            _add_primary(m)

    # 4. API contract affected files (double-prefix, field mismatch, response handling)
    api_contract = report.get("api_contract") or {}
    for p in api_contract.get("affected_files") or []:
        _add_primary(p)
    for key in ("double_prefix_calls", "method_mismatches", "field_mismatches", "response_handling_issues"):
        for item in api_contract.get(key) or []:
            if isinstance(item, dict) and item.get("file"):
                _add_primary(item["file"])
            if isinstance(item, dict) and item.get("backend_file"):
                _add_dep(item["backend_file"])

    # 5. Direct imported local dependency files of each broken file (e.g., api.js, Service.java)
    for p in list(primary):
        content = merged_files.get(p) or ""
        if p.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")):
            for spec in _REPAIR_REL_IMPORT_RE.findall(content):
                target = _resolve_repair_rel_import(p, spec, file_set)
                if target:
                    _add_dep(target)
        elif p.endswith(".java"):
            for imp in re.findall(r"^\s*import\s+([A-Za-z_][\w.]*)\s*;", content, re.MULTILINE):
                target = _resolve_repair_java_import(imp, file_set)
                if target:
                    _add_dep(target)
        elif p.endswith(".py"):
            for target in _resolve_repair_python_imports(p, content, file_set):
                _add_dep(target)

    # 6. Build bounded output preserving broken files first, then imported dependencies
    selected: list[tuple[str, str]] = []
    used = 0
    for p in primary + deps:
        raw = merged_files.get(p) or ""
        if not raw.strip():
            continue
        snippet = raw
        if len(snippet) > max_file_chars:
            snippet = snippet[:max_file_chars].rstrip() + "\n// ... [truncated for repair context budget]"
        remaining = max_total_chars - used
        if remaining < 120:
            break
        if len(snippet) > remaining:
            snippet = snippet[: max(remaining - 48, 80)].rstrip() + "\n// ... [truncated]"
        selected.append((p, snippet))
        used += len(snippet) + len(p) + 24
    return selected


def _build_targeted_repair_prompt(
    cleaned_goal: str,
    report: dict[str, Any],
    merged_files: dict[str, str],
    *,
    attempt: int,
    max_attempts: int,
    truncated_files: Optional[list[str]] = None,
    blueprint: Optional[dict[str, Any]] = None,
    regression_feedback: Optional[str] = None,
    max_context_chars: int = 14000,
) -> str:
    comp = report.get("completeness_summary") or {}
    diag = report.get("diagnosis") or {}
    findings = diag.get("findings") or []
    parts: list[str] = [
        f"Fix the following verification/completeness issues for '{cleaned_goal}' "
        f"(repair attempt {attempt}/{max_attempts})."
    ]
    if regression_feedback:
        parts.append(
            "\nPREVIOUS REPAIR ATTEMPT WAS ROLLED BACK DUE TO REGRESSION:\n"
            f"- {regression_feedback}\n"
            "Fix ONLY the exact failing files with minimal, surgical edits. "
            "Preserve all existing imports, exports, symbols, and passing checks."
        )
    if truncated_files:
        parts.append("\nTruncated/incomplete files (regenerate IN FULL):\n" + "\n".join(f"- {p}" for p in truncated_files[:10]))
    if comp.get("missing_required_files"):
        parts.append("\nMissing required files:\n" + "\n".join(f"- {p}" for p in comp["missing_required_files"][:12]))
    if comp.get("empty_essential_files"):
        parts.append("\nEmpty essential files:\n" + "\n".join(f"- {p}" for p in comp["empty_essential_files"][:10]))
    if comp.get("unresolved_local_imports"):
        parts.append(
            "\nUnresolved local imports (create or fix these exact paths):\n"
            + "\n".join(f"- {item}" for item in comp["unresolved_local_imports"][:10])
        )
    if comp.get("unmatched_api_calls"):
        be_routes = ((report.get("api_contract") or {}).get("backend_routes") or [])[:20]
        parts.append(
            "\nUnmatched frontend API calls (align frontend API paths/methods or add matching backend routes):\n"
            + "\n".join(f"- {u}" for u in comp["unmatched_api_calls"][:10])
            + (f"\nAvailable backend routes: {', '.join(be_routes)}" if be_routes else "")
        )

    req_val = report.get("requirement_validation") or {}
    if isinstance(req_val, dict) and not req_val.get("valid", True):
        if req_val.get("missing_modules"):
            parts.append(
                "\nMissing requested modules (implement complete backend layers AND frontend page/component for EACH):\n"
                + "\n".join(f"- {m}" for m in req_val["missing_modules"][:10])
            )
        if req_val.get("incomplete_slices"):
            parts.append(
                "\nIncomplete vertical slices (add all missing layers):\n"
                + "\n".join(f"- {s}" for s in req_val["incomplete_slices"][:10])
            )
        if req_val.get("orphan_models"):
            parts.append(
                "\nOrphan models without matching repository/controller:\n"
                + "\n".join(f"- {p}" for p in req_val["orphan_models"][:8])
            )
        func_val = req_val.get("functional_validation") or {}
        func_bad = list(func_val.get("failed_results") or []) + list(func_val.get("not_verifiable_results") or [])
        if func_bad:
            f_lines = [
                f"- [{r['module']}:{r['capability']}] ({r['status']}) "
                f"[{', '.join(r.get('source_files') or []) or 'missing'}]: {r['reason']}"
                for r in func_bad[:14]
            ]
            parts.append(
                "\nFailed functional requirement checks (repair ONLY the affected modules/files below):\n"
                + "\n".join(f_lines)
            )

    # Surface relevant JS & Java static verification errors explicitly
    js_java_errors = [
        f"- [{c.get('name')}] {c.get('detail', '')}"
        for c in (report.get("failed_checks") or [])
        if c.get("name") in _REPAIR_TARGET_CHECK_NAMES
    ]
    if js_java_errors:
        parts.append("\nJavaScript / Java / Contract verification errors:\n" + "\n".join(js_java_errors[:12]))

    if findings:
        f_lines = []
        for fd in findings[:10]:
            locs = ", ".join(
                f"{a['file']}:{a['line']}" if a.get("line") else a["file"]
                for a in (fd.get("affected_files") or [])
            )
            loc_txt = f" ({locs})" if locs else ""
            f_lines.append(
                f"- [{fd.get('category', 'error')}] {fd.get('name', 'check')}{loc_txt}: "
                f"{str(fd.get('message', ''))[:260]}"
                + (f" | Fix: {fd['suggested_fix']}" if fd.get("suggested_fix") else "")
            )
        parts.append("\nDiagnosed root-cause findings:\n" + "\n".join(f_lines))
    elif report.get("issues"):
        parts.append("\nFailed checks:\n" + "\n".join(f"- {i}" for i in report["issues"][:12]))

    int_warnings = report.get("integration_warnings") or []
    if int_warnings:
        w_lines = []
        for w in int_warnings[:8]:
            if isinstance(w, dict):
                w_lines.append(
                    f"- [{w.get('category', 'warning')}] {w.get('file_path', '')}: {w.get('message', '')}"
                    + (f" | Action: {w['suggested_action']}" if w.get("suggested_action") else "")
                )
            else:
                w_lines.append(f"- [warning] {w}")
        parts.append("\nIntegration warnings (wire affected files cleanly):\n" + "\n".join(w_lines))

    s4_diags = list((report.get("diagnosis") or {}).get("stage4_diagnoses") or [])
    if s4_diags:
        s4_lines = []
        for d in s4_diags[:10]:
            tag = " [DOWNSTREAM — do not edit directly]" if d.get("is_downstream") else ""
            s4_lines.append(
                f"- [{d.get('verification_stage')}/{d.get('failure_category')}] service={d.get('affected_service')} "
                f"cause={d.get('cause_status')} ({d.get('confidence')}){tag}: {d.get('error_summary', '')[:200]}"
                + (f" | Strategy: {d['suggested_repair_strategy']}" if d.get("suggested_repair_strategy") else "")
            )
        parts.append("\nStructured Stage 4.4 Root-Cause Diagnoses (fix root causes first):\n" + "\n".join(s4_lines))

    exec_errs: list[str] = []
    for l in (report.get("execution_logs") or []):
        if l.get("status") not in ("failed", "timeout", "error"):
            continue
        stage_lbl = l.get("stage") or "exec"
        label = f" ({l.get('label')})" if l.get("label") else ""
        chunks = []
        stderr_txt = str(l.get("stderr") or "").strip()
        stdout_txt = str(l.get("stdout") or "").strip()
        err_msg_txt = str(l.get("error_message") or "").strip()
        if stderr_txt:
            chunks.append(f"stderr:\n{stderr_txt[-1200:]}")
        if stdout_txt and stdout_txt != stderr_txt:
            chunks.append(f"stdout:\n{stdout_txt[-1200:]}")
        if not chunks and err_msg_txt:
            chunks.append(err_msg_txt[-800:])
        if chunks:
            exec_errs.append(f"- [{stage_lbl}{label}] " + "\n  ".join(chunks))
    if exec_errs:
        parts.append("\nExecution errors (fix exact compiler/test/runtime errors below):\n" + "\n".join(exec_errs[:6]))

    # Include actual source code of broken files and their imported local dependencies
    ctx_files = _collect_repair_context_files(
        report,
        merged_files,
        truncated_files=truncated_files,
        max_total_chars=max_context_chars,
    )
    if ctx_files:
        # Inject exact exported symbol contracts for JS/JSX/TS/TSX dependency files so repairs
        # never invent missing imports (e.g. <Badge> missing from gluestack.jsx import) or prop mismatches.
        export_contract_lines: list[str] = []
        for path, code in ctx_files:
            if not path.lower().endswith((".js", ".jsx", ".ts", ".tsx", ".mjs")):
                continue
            named_ex = re.findall(
                r"^\s*export\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_][A-Za-z0-9_]*)",
                code,
                re.MULTILINE,
            )
            for blk in re.findall(r"^\s*export\s*\{([^}]+)\}", code, re.MULTILINE):
                for item in blk.split(","):
                    tok = item.strip().split(" as ")[-1].strip()
                    if tok:
                        named_ex.append(tok)
            named_uniq = list(dict.fromkeys(named_ex))[:20]
            def_m = re.search(r"^\s*export\s+default\s+(?:function|class)?\s*([A-Za-z_][A-Za-z0-9_]*)?", code, re.MULTILINE)
            prop_sigs: list[str] = []
            for pm in re.finditer(r"(?:export\s+)?interface\s+([A-Z]\w*Props)\s*\{([^}]{0,300})\}", code):
                flat_fields = re.sub(r"\s+", " ", pm.group(2)).strip()
                prop_sigs.append(f"{pm.group(1)}{{{flat_fields[:180]}}}")
            if named_uniq or def_m or prop_sigs:
                segs = []
                if def_m:
                    segs.append(f"default={def_m.group(1) or 'default'}")
                if named_uniq:
                    segs.append(f"named=[{', '.join(named_uniq)}]")
                if prop_sigs:
                    segs.append(f"props=[{'; '.join(prop_sigs[:3])}]")
                export_contract_lines.append(f"- `{path}`: {'; '.join(segs)}")
        if export_contract_lines:
            parts.append(
                "\nEXPORTED SYMBOL CONTRACT FOR SIBLING FILES (import ONLY names listed here):\n"
                + "\n".join(export_contract_lines[:14])
            )
        parts.append("\nCURRENT SOURCE CODE OF AFFECTED & IMPORTED FILES (align imports/exports/types/URLs to this exact code):")
        for path, code in ctx_files:
            ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
            parts.append(f"\n--- {path} ---\n```{ext}\n{code}\n```")

    if merged_files:
        parts.append(
            "\nAlready generated valid files (DO NOT unnecessarily overwrite unaffected files):\n"
            + format_budgeted_file_list(
                list(merged_files.keys()),
                priority_paths=[p for p, _ in ctx_files],
                max_chars=3000,
            )
        )
    if blueprint and blueprint.get("entry_points"):
        parts.append(f"\nBlueprint entry points: {blueprint['entry_points']}")

    parts.append(
        "\nOutput ONLY the missing, truncated, or corrected complete files using:\n"
        "=== FILE: relative/path.ext ===\n"
        "```lang\n<complete code>\n```\n"
        "=== END FILE ===\n"
        "Keep previously working files untouched. Match exact named exports, object methods, "
        "Axios baseURL paths (never /api/api/...), Java types/Optional returns, and field names. "
        "NEVER remove failing tests or weaken checks. Do NOT use CDN React/Babel imports. "
        "Ensure imports and declared dependencies match. Close every code fence. No TODOs."
    )
    return "\n".join(parts)


def _apply_api_contract_check(
    report: dict[str, Any],
    merged_files: dict[str, str],
    stack: dict[str, Any],
) -> dict[str, Any]:
    """Runs frontend/backend API contract verification and records mismatches as blocking failures."""
    api_contract = check_frontend_backend_contract(merged_files, stack)
    if not api_contract.get("applicable"):
        return report
    report["api_contract"] = api_contract
    skipped = bool(api_contract.get("skipped"))
    passed = bool(api_contract.get("passed"))
    unmatched = list(api_contract.get("unmatched_frontend_calls") or [])
    warning_text = str(api_contract.get("warning") or "").strip()
    detail_msg = (
        "No API routes detected to compare"
        if skipped
        else f"Matched {len(api_contract.get('matched') or [])} API route(s)"
        if passed
        else (
            warning_text
            or (
                "Unmatched frontend route(s): " + ", ".join(unmatched[:6])
                if unmatched
                else (
                    "HTTP method mismatch(es): "
                    + "; ".join(f"{m.get('file')}: {m.get('detail')}" for m in (api_contract.get("method_mismatches") or [])[:4])
                    if api_contract.get("method_mismatches")
                    else "Frontend/backend API contract mismatch"
                )
            )
        )
    )
    report.setdefault("checks", []).append({
        "name": "frontend_backend_api_contract",
        "passed": passed,
        "status": "NOT EXECUTED" if skipped else ("PASSED" if passed else "FAILED"),
        "required": (not passed) and (not skipped),
        "detail": detail_msg,
    })
    if not passed:
        import hashlib

        detail_parts: list[str] = []
        if warning_text:
            detail_parts.append(warning_text)
        if api_contract.get("double_prefix_calls"):
            dp_strs = [
                f"{d.get('file')}: {d.get('call')} -> {d.get('resolved_path')} (baseURL={d.get('base_url')})"
                for d in api_contract["double_prefix_calls"][:6]
            ]
            detail_parts.append("Axios double-prefix URL(s): " + "; ".join(dp_strs))
        if api_contract.get("method_mismatches"):
            mm_strs = [
                f"{m.get('file')}: {m.get('detail')}"
                for m in api_contract["method_mismatches"][:6]
            ]
            detail_parts.append("HTTP method mismatch(es): " + "; ".join(mm_strs))
        if api_contract.get("field_mismatches"):
            fm_strs = [
                f"{f.get('file')}: {f.get('detail')}"
                for f in api_contract["field_mismatches"][:6]
            ]
            detail_parts.append("Field mismatch(es): " + "; ".join(fm_strs))
        if api_contract.get("response_handling_issues"):
            rh_strs = [
                f"{r.get('file')}: {r.get('detail')}"
                for r in api_contract["response_handling_issues"][:6]
            ]
            detail_parts.append("Axios response handling error(s): " + "; ".join(rh_strs))
        if unmatched and not api_contract.get("double_prefix_calls"):
            detail_parts.append("Unmatched frontend route(s): " + ", ".join(unmatched[:6]))
        msg = " | ".join(detail_parts) or ("Unmatched frontend route(s): " + ", ".join(unmatched[:6]))
        if unmatched:
            report.setdefault("completeness_summary", {})["unmatched_api_calls"] = unmatched
        report.setdefault("issues", []).append(f"frontend_backend_api_contract: {msg}")
        report.setdefault("integration_warnings", []).append({
            "category": "api_contract_mismatch",
            "file_path": "frontend",
            "message": msg,
            "suggested_action": "Align frontend API paths (avoid /api/api/...), request/response fields, and Axios .data unwrapping with backend contracts.",
        })
        affected_locs = [
            {"file": fp, "line": None}
            for fp in (api_contract.get("affected_files") or [])[:8]
        ]
        diag = report.setdefault("diagnosis", {})
        diag.setdefault("findings", []).append({
            "source": "static",
            "name": "frontend_backend_api_contract",
            "category": "configuration_error",
            "message": msg,
            "affected_files": affected_locs,
            "suggested_fix": "Align frontend API paths, field names, and Axios .data handling with backend controllers and models.",
            "can_auto_repair": True,
        })
        diag["can_auto_repair"] = True
        # Recompute fingerprint including API contract finding so stagnation detection sees it
        fp_seed = "|".join(
            sorted(
                f"{f.get('category', '')}:{f.get('name', '')}:{str(f.get('message', ''))[:120]}"
                for f in (diag.get("findings") or [])
            )
        )
        diag["fingerprint"] = hashlib.sha256(fp_seed.encode("utf-8", errors="ignore")).hexdigest()[:20]
        if not diag.get("primary_category") or diag.get("primary_category") == "none":
            diag["primary_category"] = "configuration_error"
        targeted = list(diag.get("targeted_files") or [])
        for loc in affected_locs:
            if loc["file"] not in targeted:
                targeted.append(loc["file"])
        diag["targeted_files"] = targeted[:15]
        report.setdefault("stages", {})["static"] = "FAILED"
        report["passed"] = False
        report["overall_status"] = "FAILED"
    return report


def _apply_requirement_coverage_check(
    report: dict[str, Any],
    merged_files: dict[str, str],
    cleaned_goal: str,
    stack: dict[str, Any],
) -> dict[str, Any]:
    """Validates actual generated files against extracted user requirements.

    Records missing modules, incomplete vertical slices, and orphan models as
    blocking verification failures so targeted repair and completion gating
    never treat 'all planned files present' as complete implementation.
    """
    req_val = validate_generated_modules(merged_files, cleaned_goal, stack)
    report["requirement_validation"] = req_val
    req_modules = req_val.get("requested_modules") or []
    if len(req_modules) < 2 and req_val.get("valid", True):
        return report

    passed = bool(req_val.get("valid", True))
    issues = list(req_val.get("issues") or [])
    # Layer 1: When a real build (tsc/next build/vite build/maven/etc.) PASSED,
    # treat heuristic frontend.crud.* regex mismatches as advisory warnings rather
    # than blocking failures so compiler/test reality wins over regex heuristics.
    build_passed = (report.get("stages") or {}).get("build") == "PASSED"
    func_results = list((req_val.get("functional_validation") or {}).get("results") or [])
    failed_func = [r for r in func_results if r.get("status") == "FAIL"]
    only_heuristic_fe_crud = (
        not passed
        and build_passed
        and not (req_val.get("missing_modules") or [])
        and not (req_val.get("incomplete_slices") or [])
        and not (req_val.get("orphan_models") or [])
        and bool(failed_func)
        and all(str(r.get("capability") or "").startswith("frontend.crud.") for r in failed_func)
    )
    if only_heuristic_fe_crud:
        warnings = report.setdefault("integration_warnings", [])
        for r in failed_func[:8]:
            src_list = list(r.get("source_files") or [])
            warnings.append({
                "category": "advisory_crud_heuristic",
                "file_path": src_list[0] if src_list else "",
                "message": f"[advisory after build PASSED] {r.get('module')}:{r.get('capability')} — {r.get('reason')}",
                "suggested_action": "Review manually if this module requires full frontend CRUD UI.",
            })
        report.setdefault("checks", []).append({
            "adapter": "universal",
            "name": "requested_modules_implemented",
            "passed": True,
            "status": "PASSED",
            "required": False,
            "detail": (
                f"Real build PASSED; downgraded {len(failed_func)} heuristic frontend.crud.* "
                f"finding(s) to advisory warnings."
            ),
        })
        return report

    detail_msg = (
        f"All {len(req_modules)} requested module(s) verified across required layers"
        if passed
        else "; ".join(issues[:6])
    )
    check_entry = {
        "adapter": "universal",
        "name": "requested_modules_implemented",
        "passed": passed,
        "status": "PASSED" if passed else "FAILED",
        "required": not passed,
        "detail": detail_msg,
    }
    report.setdefault("checks", []).append(check_entry)
    if not passed:
        import hashlib

        report.setdefault("failed_checks", []).append(check_entry)
        for iss in issues[:8]:
            report.setdefault("issues", []).append(f"requested_modules_implemented: {iss}")
        comp = report.setdefault("completeness_summary", {})
        if req_val.get("missing_modules"):
            comp["missing_modules"] = list(req_val["missing_modules"])
        if req_val.get("incomplete_slices"):
            comp["incomplete_slices"] = list(req_val["incomplete_slices"])
        if req_val.get("orphan_models"):
            comp["orphan_models"] = list(req_val["orphan_models"])
        if req_val.get("functional_validation"):
            comp["functional_summary"] = dict(req_val["functional_validation"].get("summary") or {})
        affected_locs = [
            {"file": fp, "line": None}
            for fp in list(dict.fromkeys(list(req_val.get("orphan_models") or []) + list(req_val.get("affected_files") or [])))[:15]
        ]
        diag = report.setdefault("diagnosis", {})
        diag.setdefault("findings", []).append({
            "source": "static",
            "name": "requested_modules_implemented",
            "category": "missing_module",
            "message": detail_msg[:400],
            "affected_files": affected_locs,
            "suggested_fix": (
                "Implement every requested module with complete backend layers "
                "(model, repository, service, controller) and frontend page/component."
            ),
            "can_auto_repair": True,
        })
        diag["can_auto_repair"] = True
        fp_seed = "|".join(
            sorted(
                f"{f.get('category', '')}:{f.get('name', '')}:{str(f.get('message', ''))[:120]}"
                for f in (diag.get("findings") or [])
            )
        )
        diag["fingerprint"] = hashlib.sha256(fp_seed.encode("utf-8", errors="ignore")).hexdigest()[:20]
        if not diag.get("primary_category") or diag.get("primary_category") == "none":
            diag["primary_category"] = "missing_module"
        targeted = list(diag.get("targeted_files") or [])
        for loc in affected_locs:
            if loc["file"] not in targeted:
                targeted.append(loc["file"])
        diag["targeted_files"] = targeted[:15]
        report.setdefault("stages", {})["static"] = "FAILED"
        report["passed"] = False
        report["overall_status"] = "FAILED"
    return report


def _effective_blueprint_validation(
    bp_validation: Optional[dict[str, Any]],
    req_validation: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Returns active blueprint_validation unless generated files genuinely repaired all requirements."""
    if not bp_validation:
        return None
    if bp_validation.get("valid", True):
        return bp_validation
    if req_validation and req_validation.get("valid", True) and not (
        set(bp_validation.get("missing_categories") or [])
        - {"missing_modules", "incomplete_slices", "orphan_models", "missing_dependencies"}
    ):
        return None
    return bp_validation


class AutonomousAgentEngine:
    """End-to-end autonomous goal runner:
    understand -> decompose DAG -> execute parallel/sequential steps with real tools ->
    checkpoint progress -> verify real saved outputs -> gate sensitive actions -> aggregate report.
    """

    def __init__(
        self,
        router: Optional[OmniRouter] = None,
        tools: Optional[AgentToolRegistry] = None,
        failover: Optional[TaskFailoverEngine] = None,
    ) -> None:
        self.router = router or omni_router
        self.tools = tools or agent_tools
        self.failover = failover or TaskFailoverEngine(router=self.router)

    async def _run_full_verification_checks(
        self,
        *,
        user_id: str,
        files: dict[str, str],
        cleaned_goal: str,
        stack: dict[str, Any],
        allow_network: bool = False,
        required_files: Optional[list[str]] = None,
        truncated_files: Optional[list[str]] = None,
        blueprint_validation: Optional[dict[str, Any]] = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """H2: Shared complete verification pipeline used by both _verify_repair_and_package and verify_goal_bundle."""
        report = await self._verify_with_temp_workspace(
            user_id=user_id,
            files=files,
            project_name=stack["slug"],
            allow_network=allow_network,
            required_files=required_files,
        )
        report = _apply_api_contract_check(report, files, stack)
        report = _apply_requirement_coverage_check(report, files, cleaned_goal, stack)
        eff_bp_val = _effective_blueprint_validation(
            blueprint_validation, report.get("requirement_validation")
        )
        blockers = evaluate_completion_gate(
            report,
            truncated_files=truncated_files,
            blueprint_validation=eff_bp_val,
            goal=cleaned_goal,
            generated_files=files,
            stack=stack,
        )
        report["completion_blockers"] = list(blockers)
        report["verification_level"] = report.get("overall_status", "UNVERIFIED")
        v_status = report.get("verification_status")
        if blockers and v_status not in ("FAILED", "NEEDS_REVIEW"):
            v_status = "NEEDS_REVIEW"
            report["verification_status"] = v_status
        report["fully_verified"] = bool(
            report.get("overall_status") == "FULLY VERIFIED"
            and (v_status in (None, "FULLY_VERIFIED"))
            and not blockers
        )
        return report, blockers

    async def _run_plan_project_step(
        self,
        db: Session,
        *,
        db_lock: asyncio.Lock,
        user_id: str,
        task_obj: Task,
        parent_task: Task,
        cleaned_goal: str,
        prompt_text: str,
        cap: str,
        token_budget: int,
        staging: SafeFileStaging,
        plan_snapshot: list[dict[str, Any]],
        completed_keys: list[str],
        remaining_keys: list[str],
    ) -> tuple[Any, dict[str, Any], Optional[dict[str, Any]], Optional[ProjectRequirements]]:
        """H1: Shared structured requirement extraction, blueprint planning, validation & bounded correction."""
        stack_hint = detect_project_stack(cleaned_goal)
        structured_reqs = extract_structured_requirements(cleaned_goal, stack_hint)
        if not structured_reqs.valid:
            req_prompt = build_requirements_extraction_prompt(cleaned_goal, stack_hint)
            try:
                req_resp = await self.failover.execute_step_with_failover(
                    db=db,
                    task_obj=task_obj,
                    parent_task=parent_task,
                    user_id=user_id,
                    capability=cap,
                    system_prompt=AGENT_SYSTEM_PROMPT,
                    user_prompt=req_prompt,
                    original_request=cleaned_goal,
                    plan_steps=plan_snapshot,
                    completed_subtasks=list(completed_keys),
                    remaining_work=remaining_keys,
                    staging=staging,
                    max_tokens=4096,
                    output_validator=(lambda txt: default_output_validator(txt, expect_files=False)),
                )
                llm_reqs = parse_requirements_output(req_resp.content)
                if llm_reqs.valid:
                    structured_reqs = merge_requirements(structured_reqs, llm_reqs)
                else:
                    combined_issues = list(
                        dict.fromkeys(
                            list(structured_reqs.validation_issues) + list(llm_reqs.validation_issues)
                        )
                    )
                    structured_reqs = structured_reqs.model_copy(
                        update={"validation_issues": combined_issues}
                    )
            except (TaskCancelledError, BudgetExceededError):
                raise
            except AscenException as exc:
                structured_reqs = structured_reqs.model_copy(
                    update={
                        "validation_issues": list(structured_reqs.validation_issues)
                        + [f"Requirement extraction retry failed: {exc.message}"]
                    }
                )
        async with db_lock:
            project_requirements: Optional[ProjectRequirements] = structured_reqs
            if not structured_reqs.valid:
                reason = (
                    "Structured requirement extraction failed or prompt is ambiguous: "
                    + "; ".join(structured_reqs.validation_issues[:4])
                )
                cp = dict(task_obj.checkpoint_json or {})
                cp["requirements"] = structured_reqs.to_dict()
                cp["requirements_blocked"] = True
                cp["incomplete_reason"] = reason
                task_obj.checkpoint_json = cp
                db.commit()
                raise AscenException(
                    reason,
                    status_code=422,
                    error_code="invalid_requirements",
                )
        if project_requirements is not None and "STRUCTURED REQUIREMENTS" not in prompt_text:
            prompt_text = f"{prompt_text}\n\n{project_requirements.format_for_prompt()}"

        response = await self.failover.execute_step_with_failover(
            db=db,
            task_obj=task_obj,
            parent_task=parent_task,
            user_id=user_id,
            capability=cap,
            system_prompt=AGENT_SYSTEM_PROMPT,
            user_prompt=prompt_text,
            original_request=cleaned_goal,
            plan_steps=plan_snapshot,
            completed_subtasks=list(completed_keys),
            remaining_work=remaining_keys,
            staging=staging,
            max_tokens=token_budget,
            output_validator=(lambda txt: default_output_validator(txt, expect_files=False)),
        )
        async with db_lock:
            bp_parsed = parse_project_blueprint(response.content)
            bp_validation: Optional[dict[str, Any]] = validate_blueprint_for_stack(
                bp_parsed, stack_hint, goal=cleaned_goal, requirements=project_requirements
            )
            project_blueprint = bp_parsed

        if bp_validation and not bp_validation["valid"]:
            had_structured_bp = bool(project_blueprint.get("required_files"))
            seen_bp_sigs: set[tuple[str, ...]] = {
                tuple(sorted(str(i) for i in (bp_validation.get("issues") or [])))
            }
            for _corr_attempt in range(_MAX_BLUEPRINT_CORRECTION_ATTEMPTS):
                correction_prompt = build_blueprint_correction_prompt(
                    cleaned_goal,
                    stack_hint,
                    project_blueprint,
                    bp_validation,
                    requirements=project_requirements,
                )
                try:
                    corr_resp = await self.failover.execute_step_with_failover(
                        db=db,
                        task_obj=task_obj,
                        parent_task=parent_task,
                        user_id=user_id,
                        capability=cap,
                        system_prompt=AGENT_SYSTEM_PROMPT,
                        user_prompt=correction_prompt,
                        original_request=cleaned_goal,
                        plan_steps=plan_snapshot,
                        completed_subtasks=list(completed_keys),
                        remaining_work=remaining_keys,
                        staging=staging,
                        max_tokens=token_budget,
                        output_validator=(lambda txt: default_output_validator(txt, expect_files=False)),
                    )
                    corr_parsed = parse_project_blueprint(corr_resp.content)
                    if not corr_parsed.get("required_files"):
                        break
                    from app.agent.project_builder import _merge_blueprints
                    project_blueprint = _merge_blueprints(project_blueprint, corr_parsed)
                    bp_validation = validate_blueprint_for_stack(
                        project_blueprint, stack_hint, goal=cleaned_goal, requirements=project_requirements
                    )
                    had_structured_bp = True
                    if bp_validation["valid"]:
                        break
                    new_sig = tuple(sorted(str(i) for i in (bp_validation.get("issues") or [])))
                    if new_sig in seen_bp_sigs:
                        break
                    seen_bp_sigs.add(new_sig)
                except (TaskCancelledError, BudgetExceededError):
                    raise
                except AscenException:
                    break
            if had_structured_bp and not bp_validation["valid"]:
                project_blueprint = enrich_blueprint_with_missing(project_blueprint, bp_validation)
                bp_validation = validate_blueprint_for_stack(
                    project_blueprint, stack_hint, goal=cleaned_goal, requirements=project_requirements
                )
            elif not had_structured_bp:
                from app.core.logging import logger
                logger.warning(
                    f"plan_project returned no BLUEPRINT_JSON even after correction retry for stack={stack_hint.get('slug')}; "
                    "falling back to verifier-driven structural checks."
                )

        if project_blueprint.get("required_files"):
            if bp_validation is not None and not bp_validation["valid"]:
                bp_issues = list(bp_validation.get("issues") or [])
                reason = (
                    "Blueprint validation failed and could not be corrected: "
                    + "; ".join(str(i)[:160] for i in bp_issues[:6])
                )
                async with db_lock:
                    cp = dict(task_obj.checkpoint_json or {})
                    cp["blueprint"] = project_blueprint
                    cp["blueprint_validation"] = bp_validation
                    cp["blueprint_blocked"] = True
                    cp["incomplete_reason"] = reason
                    task_obj.checkpoint_json = cp
                    parent_cp = dict(parent_task.checkpoint_json or {})
                    parent_cp["blueprint"] = project_blueprint
                    parent_cp["blueprint_validation"] = bp_validation
                    parent_cp["blueprint_blocked"] = True
                    parent_task.checkpoint_json = parent_cp
                    db.commit()
                raise AscenException(
                    reason,
                    status_code=422,
                    error_code="invalid_blueprint",
                )
        else:
            bp_validation = None

        return response, project_blueprint, bp_validation, project_requirements

    def _stage_non_batched_file_output(
        self,
        *,
        task_obj: Task,
        staging: SafeFileStaging,
        response: Any,
        step_key: str,
        strip_root_prefix: Optional[str],
    ) -> None:
        """Shared non-batched file-step validation, staging, provenance, and diagnostics helper.

        Used identically by both run_goal() and resume_goal() (e.g., build_docs).
        """
        parsed_nb = parse_multi_file_output_detailed(
            response.content, strip_root_prefix=strip_root_prefix
        )
        cp_nb = dict(task_obj.checkpoint_json or {})
        merged_diag = merge_parse_diagnostics(
            cp_nb.get("parse_diagnostics"),
            batch_key=step_key or "non_batched_step",
            rejected_files=parsed_nb.rejected_files,
            duplicate_files=parsed_nb.duplicate_files,
        )
        if merged_diag:
            cp_nb["parse_diagnostics"] = merged_diag
        if parsed_nb.complete_files:
            resp_prov = _safe_prov_str(getattr(response, "provider", None))
            resp_mdl = _safe_prov_str(getattr(response, "model_id", None))
            nb_quality = validate_batch_output_quality(
                parsed_nb.complete_files,
                expected_targets=None,
                truncated_files=parsed_nb.truncated_files,
            )
            if nb_quality["invalid_files"]:
                model_degradation_tracker.record_failure(
                    resp_prov,
                    resp_mdl,
                    nb_quality["error_code"] or "low_quality_output",
                )
                prev_q = list(cp_nb.get("batch_quality_issues") or [])
                cp_nb["batch_quality_issues"] = (
                    prev_q
                    + [
                        {
                            "batch_key": step_key or "non_batched_step",
                            "error_code": nb_quality["error_code"],
                            "reason": nb_quality["reason"],
                            "invalid_files": list(nb_quality["invalid_files"]),
                        }
                    ]
                )[-20:]
            if nb_quality["valid_files"]:
                staging.stage_and_merge(
                    task_id=task_obj.id,
                    candidate_files=nb_quality["valid_files"],
                    allow_overwrite_other_task=False,
                    source_batch=step_key or "non_batched_step",
                    source_provider=resp_prov,
                    source_model_id=resp_mdl,
                )
                cp_nb["file_provenance"] = staging.export_provenance()
        task_obj.checkpoint_json = cp_nb

    async def _verify_with_temp_workspace(
        self,
        *,
        user_id: str,
        files: dict[str, str],
        project_name: str,
        allow_network: bool = False,
        required_files: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Runs universal_verifier.verify() with a user-scoped temporary workspace when Docker is available.

        Guarantees per-run isolation, strict path-traversal containment, and cleanup on
        success, exceptions, and cancellation (allow_network stays False by default).
        """
        import tempfile
        from pathlib import Path

        workspace_dir: Optional[Path] = None
        tmp_cleanup = None
        try:
            avail = universal_verifier.runner.detect_availability()
            if avail.get("available"):
                from app.core.config import get_settings

                user_root = (get_settings().storage_path / user_id).resolve()
                tmp_base = user_root / "sandbox_tmp"
                tmp_base.mkdir(parents=True, exist_ok=True)
                tmp_cleanup = tempfile.TemporaryDirectory(dir=str(tmp_base))
                workspace_dir = Path(tmp_cleanup.name)
                resolved_root = workspace_dir.resolve()
                for rel, content in files.items():
                    rel_clean = (rel or "").replace("\\", "/").lstrip("/")
                    if not rel_clean:
                        continue
                    dest = (workspace_dir / rel_clean).resolve()
                    dest.relative_to(resolved_root)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content, encoding="utf-8")

            return await universal_verifier.verify(
                user_id=user_id,
                files=files,
                project_name=project_name,
                workspace_dir=workspace_dir,
                allow_network=allow_network,
                required_files=required_files,
            )
        finally:
            if tmp_cleanup is not None:
                tmp_cleanup.cleanup()

    async def _run_batched_file_step(
        self,
        db: Session,
        *,
        db_lock: asyncio.Lock,
        user_id: str,
        task_obj: Task,
        parent_task: Task,
        cleaned_goal: str,
        step_key: str,
        dep_context: dict[str, str],
        cap: str,
        token_budget: int,
        staging: SafeFileStaging,
        blueprint: dict[str, Any],
        plan_snapshot: list[dict[str, Any]],
        completed_keys: list[str],
        remaining_keys: list[str],
        initial_truncated: Optional[list[str]] = None,
        max_cont_passes: int = 2,
        initial_batch_provenance: Optional[list[dict[str, Any]]] = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Shared batched file generation, interface propagation, and targeted continuation workflow
        used identically by both run_goal() and resume_goal().

        Returns ``(combined_output, step_meta, resolved_blueprint)``.
        """
        stack_hint = detect_project_stack(cleaned_goal)
        plan_text = "\n\n".join(v for v in dep_context.values() if v)
        bp = blueprint if blueprint.get("required_files") else parse_project_blueprint(plan_text)

        side = (
            "backend"
            if step_key == "build_backend"
            else ("frontend" if step_key == "build_frontend" else "project")
        )
        stack_rules = get_stack_rules(stack_hint, side, goal=cleaned_goal)
        existing_cp = task_obj.checkpoint_json if isinstance(task_obj.checkpoint_json, dict) else {}
        completed_batches: list[str] = list(
            dict.fromkeys(str(k) for k in (existing_cp.get("completed_batches") or []) if k)
        )
        step_quality_issues: list[dict[str, Any]] = list(existing_cp.get("batch_quality_issues") or [])[-20:]
        step_parse_diagnostics: list[dict[str, Any]] = list(existing_cp.get("parse_diagnostics") or [])[-20:]
        batch_provenance: list[dict[str, Any]] = _merge_batch_provenance_lists(
            initial_batch_provenance,
            existing_cp.get("batch_provenance"),
        )
        if isinstance(existing_cp.get("file_provenance"), dict):
            staging.restore_provenance(existing_cp["file_provenance"])

        def _active_batch_limit() -> int:
            last_rec = batch_provenance[-1] if batch_provenance else {}
            prov = last_rec.get("provider") or existing_cp.get("provider")
            mdl = last_rec.get("model_id") or existing_cp.get("model_id")
            if prov == "unknown" or mdl == "unknown":
                prov, mdl = None, None
            configured_coding = (get_settings().GEMINI_CODING_MODEL or "").strip()
            # Lightweight coding models under-generate on 6-file batches; cap to 3 files.
            # When the configured primary coding model is full-capacity (e.g. gemini-2.5-flash),
            # start at up to 6 files/batch to cut round trips roughly in half.
            cap: Optional[int] = None
            if mdl:
                if is_lightweight_coding_model(mdl):
                    cap = 3
            elif not configured_coding or is_lightweight_coding_model(configured_coding):
                cap = 3
            return compute_adaptive_batch_size(
                provider=prov,
                model_id=mdl,
                max_files_cap=cap,
                batch_provenance=batch_provenance,
                batch_quality_issues=step_quality_issues,
            )

        active_max_files = _active_batch_limit()
        # Pre-seed zero-dep React Bits & gluestack web starter components BEFORE frontend batches run
        # so the LLM sees their exact paths and exported props while writing pages.
        fe_kind_hint = str(stack_hint.get("frontend") or "").lower()
        if side == "frontend" or (
            side == "project" and fe_kind_hint in ("react", "react-vite", "nextjs", "vite")
        ):
            from app.agent.ui_design_system import (
                GLUESTACK_COMPONENTS_JSX,
                detect_ui_library_preference,
                get_curated_ui_components,
            )

            if detect_ui_library_preference(cleaned_goal, stack_hint)["use_reactbits_patterns"]:
                fe_root = "frontend" if (stack_hint.get("has_backend") or side == "frontend") else ""
                starter_prefix = f"{fe_root}/" if fe_root else ""
                preseeded: dict[str, str] = {}
                for rel_p, body in get_curated_ui_components(fe_root).items():
                    if rel_p not in staging.files:
                        preseeded[rel_p] = body
                gs_path = f"{starter_prefix}src/components/gluestack/index.jsx"
                if gs_path not in staging.files:
                    preseeded[gs_path] = GLUESTACK_COMPONENTS_JSX
                if preseeded:
                    staging.stage_and_merge(
                        task_id=f"{task_obj.id}:ui_starters",
                        candidate_files=preseeded,
                        allow_overwrite_other_task=False,
                        source_batch="ui_starters",
                    )
        batches = plan_generation_batches(bp, side, max_files=active_max_files)
        all_target_paths = [p for b in batches for p in (b.get("target_files") or [])]
        step_outputs: list[str] = []
        max_dynamic_batches = max(len(batches), (len(all_target_paths) + 1) // 2 + len(batches))
        step_turn_limit = compute_step_turn_limit(
            max_dynamic_batches, max_cont_passes=max_cont_passes
        )
        step_limits = _step_budget_limits(step_turn_limit)
        per_batch_max_turns = 1 + max(int(max_cont_passes), 0)
        pending_resume_trunc = set(initial_truncated or [])

        batch_queue: list[dict[str, Any]] = list(batches)
        used_split_keys: set[str] = set(completed_batches) | {str(b.get("key") or "") for b in batch_queue}
        batch_idx = 0

        def _next_part_key(raw_key: str) -> str:
            # F10: Normalize to non-nested deterministic <root>_part<n> keys
            root = re.sub(r"(?:_part\d+|_[ab])+$", "", str(raw_key or "batch")) or "batch"
            n = 1
            while f"{root}_part{n}" in used_split_keys:
                n += 1
            candidate = f"{root}_part{n}"
            used_split_keys.add(candidate)
            return candidate

        while batch_idx < len(batch_queue):
            batch = batch_queue[batch_idx]
            batch_idx += 1
            b_targets = list(batch.get("target_files") or [])
            # Skip files already generated completely in staging (no duplicate generation or overwrite!)
            pending_targets = [
                p for p in b_targets if p not in staging.files or p in pending_resume_trunc
            ]
            if b_targets and not pending_targets:
                if batch["key"] not in completed_batches:
                    completed_batches.append(batch["key"])
                continue

            # Recalculate adaptive batch size before each batch; if reduced, split ONLY remaining pending targets.
            # If capacity increased on a full-strength model, coalesce consecutive same-layer pending batches
            # to eliminate unnecessary round trips.
            active_max_files = _active_batch_limit()
            if len(pending_targets) > active_max_files:
                head_targets = pending_targets[:active_max_files]
                tail_targets = pending_targets[active_max_files:]
                head_key = _next_part_key(str(batch["key"]))
                tail_key = _next_part_key(str(batch["key"]))
                batch = {
                    **batch,
                    "key": head_key,
                    "target_files": head_targets,
                }
                b_targets = list(head_targets)
                pending_targets = list(head_targets)
                batch_queue.insert(
                    batch_idx,
                    {
                        **batch,
                        "key": tail_key,
                        "target_files": tail_targets,
                    },
                )
            elif len(pending_targets) < active_max_files and batch.get("layers"):
                cur_layers = list(batch.get("layers") or [])
                while batch_idx < len(batch_queue) and len(pending_targets) < active_max_files:
                    nxt = batch_queue[batch_idx]
                    if list(nxt.get("layers") or []) != cur_layers:
                        break
                    nxt_pending = [
                        p for p in (nxt.get("target_files") or [])
                        if p not in staging.files or p in pending_resume_trunc
                    ]
                    if not nxt_pending:
                        batch_queue.pop(batch_idx)
                        if nxt.get("key") and nxt["key"] not in completed_batches:
                            completed_batches.append(nxt["key"])
                        continue
                    room = active_max_files - len(pending_targets)
                    if len(nxt_pending) <= room:
                        pending_targets.extend(nxt_pending)
                        b_targets = list(pending_targets)
                        batch_queue.pop(batch_idx)
                    else:
                        pending_targets.extend(nxt_pending[:room])
                        b_targets = list(pending_targets)
                        batch_queue[batch_idx] = {
                            **nxt,
                            "target_files": nxt_pending[room:],
                        }
                        break

            if len(batches) > 1 or b_targets:
                prompt_for_batch = build_batch_prompt(
                    cleaned_goal,
                    stack_hint,
                    bp,
                    {**batch, "target_files": pending_targets},
                    existing_files=list(staging.files.keys()),
                    existing_file_contents=dict(staging.files),
                    base_rules=stack_rules,
                )
            else:
                prompt_for_batch = task_obj.description
                if plan_text:
                    prompt_for_batch = (
                        "[Context from previous verified steps]\n"
                        + plan_text
                        + f"\n\n[Current step]\n{task_obj.description}"
                    )

            batch_scope = f"batch:{batch['key']}"
            batch_turns_used = 0
            batch_truncated: list[str] = [p for p in b_targets if p in pending_resume_trunc]
            batch_invalid: list[str] = []
            batch_quality_issues: list[dict[str, Any]] = []
            before_keys = set(staging.files.keys())
            effective_batch_tokens = (
                max(token_budget, 12000)
                if cap == "code" and len(pending_targets) >= 4 and active_max_files >= 4
                else token_budget
            )
            try:
                resp = await self.failover.execute_step_with_failover(
                    db=db,
                    task_obj=task_obj,
                    parent_task=parent_task,
                    user_id=user_id,
                    capability=cap,
                    system_prompt=AGENT_SYSTEM_PROMPT,
                    user_prompt=prompt_for_batch,
                    original_request=cleaned_goal,
                    plan_steps=plan_snapshot,
                    completed_subtasks=list(completed_keys),
                    remaining_work=remaining_keys,
                    staging=staging,
                    max_tokens=effective_batch_tokens,
                    output_validator=(lambda txt: default_output_validator(txt, expect_files=True)),
                    failover_on_truncation=False,
                    budget_limits=step_limits,
                    turn_scope=batch_scope,
                    turn_scope_used=batch_turns_used,
                    max_turns_per_scope=per_batch_max_turns,
                    expected_files=len(pending_targets),
                    strip_root_prefix=stack_hint["slug"],
                )
                batch_turns_used += 1
                step_outputs.append(resp.content)
                resp_provider = _safe_prov_str(getattr(resp, "provider", None))
                resp_model = _safe_prov_str(getattr(resp, "model_id", None))
                resp_meta = getattr(resp, "raw_metadata", None) or {}
                parsed = parse_multi_file_output_detailed(
                    resp.content, strip_root_prefix=stack_hint["slug"]
                )
                step_parse_diagnostics = merge_parse_diagnostics(
                    step_parse_diagnostics,
                    batch_key=batch["key"],
                    rejected_files=parsed.rejected_files,
                    duplicate_files=parsed.duplicate_files,
                )
                quality = validate_batch_output_quality(
                    parsed.complete_files,
                    expected_targets=pending_targets or None,
                    truncated_files=parsed.truncated_files,
                )
                if quality["valid_files"]:
                    async with db_lock:
                        staging.stage_and_merge(
                            task_id=task_obj.id,
                            candidate_files=quality["valid_files"],
                            allow_overwrite_other_task=False,
                            source_batch=batch["key"],
                            source_provider=resp_provider,
                            source_model_id=resp_model,
                        )
                    pending_resume_trunc.difference_update(quality["valid_files"].keys())
                batch_truncated = list(quality["truncated_files"])
                batch_invalid = [inv["path"] for inv in quality["invalid_files"]]
                if not quality["valid"]:
                    batch_quality_issues.append(
                        {
                            "batch_key": batch["key"],
                            "error_code": quality["error_code"],
                            "reason": quality["reason"],
                            "invalid_files": list(quality["invalid_files"]),
                            "missing_files": list(quality["missing_files"]),
                            "severe_under_delivery": bool(quality["severe_under_delivery"]),
                        }
                    )
                    if quality["invalid_files"] or quality["severe_under_delivery"]:
                        model_degradation_tracker.record_failure(
                            resp_provider,
                            resp_model,
                            quality["error_code"] or "low_quality_output",
                        )
                batch_provenance = _upsert_batch_provenance(
                    batch_provenance,
                    _make_batch_provenance_record(
                        batch_key=batch["key"],
                        provider=resp_provider,
                        model_id=resp_model,
                        tokens_out=getattr(resp, "tokens_out", None),
                        output_chars=len(resp.content or ""),
                        finish_reason=resp_meta.get("finish_reason"),
                        truncated=bool(batch_truncated),
                        files_received=len(quality["valid_files"]),
                        files_expected=len(pending_targets),
                    ),
                )
            except (TaskCancelledError, BudgetExceededError):
                raise
            except AscenException as exc:
                # On truncation, preserve partial valid files and go straight to targeted continuation
                # instead of wasting retries across backup models.
                cp_now = dict(task_obj.checkpoint_json or {})
                gained = set(staging.files.keys()) - before_keys
                is_trunc = getattr(exc, "error_code", None) == "truncated_output" or bool(
                    cp_now.get("truncated")
                )
                if is_trunc and (gained or cp_now.get("truncated_files") or cp_now.get("batch_quality_issues") or pending_targets):
                    batch_turns_used += 1
                    cp_trunc = list(cp_now.get("truncated_files") or [])
                    batch_truncated = list(dict.fromkeys(batch_truncated + cp_trunc))
                    cp_qi = list(cp_now.get("batch_quality_issues") or [])
                    if cp_qi:
                        latest_qi = cp_qi[-1]
                        if isinstance(latest_qi, dict) and latest_qi.get("batch_key") in (batch_scope, step_key):
                            for inv in latest_qi.get("invalid_files") or []:
                                if isinstance(inv, dict) and inv.get("path") and inv["path"] not in staging.files:
                                    if inv["path"] not in batch_invalid:
                                        batch_invalid.append(inv["path"])
                            batch_quality_issues.append(latest_qi)
                    if isinstance(cp_now.get("parse_diagnostics"), list):
                        step_parse_diagnostics = list(cp_now["parse_diagnostics"])[-20:]
                    pending_resume_trunc.difference_update(gained)
                    trunc_prov = _safe_prov_str(cp_now.get("provider"))
                    trunc_model = _safe_prov_str(cp_now.get("model_id"))
                    for gp in gained:
                        if gp not in staging.provenance:
                            staging.restore_provenance(
                                {gp: {"batch_key": batch["key"], "provider": trunc_prov, "model_id": trunc_model, "task_id": task_obj.id, "version": 1}}
                            )
                    batch_provenance = _upsert_batch_provenance(
                        batch_provenance,
                        _make_batch_provenance_record(
                            batch_key=batch["key"],
                            provider=trunc_prov,
                            model_id=trunc_model,
                            tokens_out=cp_now.get("tokens_out"),
                            output_chars=cp_now.get("output_chars"),
                            finish_reason=cp_now.get("finish_reason"),
                            truncated=True,
                            files_received=len(gained),
                            files_expected=len(pending_targets),
                        ),
                    )
                else:
                    raise

            # Bounded targeted continuation for missing, invalid/stub, or truncated files in this batch
            cont_pass = 0
            while cont_pass < max_cont_passes:
                missing_in_batch = [p for p in b_targets if p not in staging.files]
                batch_truncated = [tf for tf in batch_truncated if tf not in staging.files]
                batch_invalid = [iv for iv in batch_invalid if iv not in staging.files]
                if not missing_in_batch and not batch_truncated and not batch_invalid:
                    break
                cont_pass += 1
                cont_key = f"{batch['key']}:cont{cont_pass}"
                active_max_files = _active_batch_limit()
                cont_trunc_slice = batch_truncated[:active_max_files]
                cont_remaining_budget = max(active_max_files - len(cont_trunc_slice), 0)
                cont_inv_slice = batch_invalid[:cont_remaining_budget] if cont_remaining_budget else []
                cont_remaining_budget = max(cont_remaining_budget - len(cont_inv_slice), 0)
                cont_miss_pool = [p for p in missing_in_batch if p not in cont_inv_slice and p not in cont_trunc_slice]
                cont_miss_slice = cont_miss_pool[:cont_remaining_budget] if cont_remaining_budget else []
                cont_expected = list(dict.fromkeys(cont_trunc_slice + cont_inv_slice + cont_miss_slice))
                if not cont_expected:
                    cont_expected = list(dict.fromkeys(batch_truncated + batch_invalid + missing_in_batch))[:active_max_files]
                cont_prompt = build_continuation_prompt(
                    cleaned_goal,
                    missing_files=list(dict.fromkeys(cont_inv_slice + cont_miss_slice)),
                    existing_files=list(staging.files.keys()),
                    truncated_files=cont_trunc_slice,
                    blueprint=bp,
                )
                cont_before = set(staging.files.keys())
                try:
                    cont_resp = await self.failover.execute_step_with_failover(
                        db=db,
                        task_obj=task_obj,
                        parent_task=parent_task,
                        user_id=user_id,
                        capability=cap,
                        system_prompt=AGENT_SYSTEM_PROMPT,
                        user_prompt=cont_prompt,
                        original_request=cleaned_goal,
                        plan_steps=plan_snapshot,
                        completed_subtasks=list(completed_keys),
                        remaining_work=remaining_keys,
                        staging=staging,
                        max_tokens=token_budget,
                        output_validator=(lambda txt: default_output_validator(txt, expect_files=True)),
                        failover_on_truncation=False,
                        budget_limits=step_limits,
                        turn_scope=batch_scope,
                        turn_scope_used=batch_turns_used,
                        max_turns_per_scope=per_batch_max_turns,
                        expected_files=len(cont_expected),
                        strip_root_prefix=stack_hint["slug"],
                    )
                    batch_turns_used += 1
                    step_outputs.append(cont_resp.content)
                    cont_provider = _safe_prov_str(getattr(cont_resp, "provider", None))
                    cont_model = _safe_prov_str(getattr(cont_resp, "model_id", None))
                    cont_meta = getattr(cont_resp, "raw_metadata", None) or {}
                    cont_parsed = parse_multi_file_output_detailed(
                        cont_resp.content, strip_root_prefix=stack_hint["slug"]
                    )
                    step_parse_diagnostics = merge_parse_diagnostics(
                        step_parse_diagnostics,
                        batch_key=cont_key,
                        rejected_files=cont_parsed.rejected_files,
                        duplicate_files=cont_parsed.duplicate_files,
                    )
                    cont_quality = validate_batch_output_quality(
                        cont_parsed.complete_files,
                        expected_targets=cont_expected or None,
                        truncated_files=cont_parsed.truncated_files,
                    )
                    if cont_quality["valid_files"]:
                        async with db_lock:
                            staging.stage_and_merge(
                                task_id=task_obj.id,
                                candidate_files=cont_quality["valid_files"],
                                allow_overwrite_other_task=False,
                                source_batch=cont_key,
                                source_provider=cont_provider,
                                source_model_id=cont_model,
                            )
                        pending_resume_trunc.difference_update(cont_quality["valid_files"].keys())
                    batch_truncated = list(cont_quality["truncated_files"])
                    batch_invalid = [inv["path"] for inv in cont_quality["invalid_files"]]
                    if not cont_quality["valid"]:
                        batch_quality_issues.append(
                            {
                                "batch_key": cont_key,
                                "error_code": cont_quality["error_code"],
                                "reason": cont_quality["reason"],
                                "invalid_files": list(cont_quality["invalid_files"]),
                                "missing_files": list(cont_quality["missing_files"]),
                                "severe_under_delivery": bool(cont_quality["severe_under_delivery"]),
                            }
                        )
                        if cont_quality["invalid_files"] or cont_quality["severe_under_delivery"]:
                            model_degradation_tracker.record_failure(
                                cont_provider,
                                cont_model,
                                cont_quality["error_code"] or "low_quality_output",
                            )
                    batch_provenance = _upsert_batch_provenance(
                        batch_provenance,
                        _make_batch_provenance_record(
                            batch_key=cont_key,
                            provider=cont_provider,
                            model_id=cont_model,
                            tokens_out=getattr(cont_resp, "tokens_out", None),
                            output_chars=len(cont_resp.content or ""),
                            finish_reason=cont_meta.get("finish_reason"),
                            truncated=bool(batch_truncated),
                            files_received=len(cont_quality["valid_files"]),
                            files_expected=len(cont_expected),
                        ),
                    )
                except (TaskCancelledError, BudgetExceededError):
                    raise
                except AscenException as exc:
                    cp_now = dict(task_obj.checkpoint_json or {})
                    gained = set(staging.files.keys()) - cont_before
                    is_trunc = getattr(exc, "error_code", None) == "truncated_output" or bool(
                        cp_now.get("truncated")
                    )
                    if is_trunc and (gained or cp_now.get("truncated_files") or cp_now.get("batch_quality_issues")):
                        batch_turns_used += 1
                        batch_truncated = list(
                            dict.fromkeys(batch_truncated + list(cp_now.get("truncated_files") or []))
                        )
                        cp_qi = list(cp_now.get("batch_quality_issues") or [])
                        if cp_qi:
                            latest_qi = cp_qi[-1]
                            if isinstance(latest_qi, dict) and latest_qi.get("batch_key") in (batch_scope, task_obj.id[:8]):
                                for inv in latest_qi.get("invalid_files") or []:
                                    if isinstance(inv, dict) and inv.get("path") and inv["path"] not in staging.files:
                                        if inv["path"] not in batch_invalid:
                                            batch_invalid.append(inv["path"])
                                batch_quality_issues.append(latest_qi)
                        if isinstance(cp_now.get("parse_diagnostics"), list):
                            step_parse_diagnostics = list(cp_now["parse_diagnostics"])[-20:]
                        pending_resume_trunc.difference_update(gained)
                        trunc_prov = _safe_prov_str(cp_now.get("provider"))
                        trunc_model = _safe_prov_str(cp_now.get("model_id"))
                        for gp in gained:
                            if gp not in staging.provenance:
                                staging.restore_provenance(
                                    {gp: {"batch_key": cont_key, "provider": trunc_prov, "model_id": trunc_model, "task_id": task_obj.id, "version": 1}}
                                )
                        batch_provenance = _upsert_batch_provenance(
                            batch_provenance,
                            _make_batch_provenance_record(
                                batch_key=cont_key,
                                provider=trunc_prov,
                                model_id=trunc_model,
                                tokens_out=cp_now.get("tokens_out"),
                                output_chars=cp_now.get("output_chars"),
                                finish_reason=cp_now.get("finish_reason"),
                                truncated=True,
                                files_received=len(gained),
                                files_expected=len(cont_expected),
                            ),
                        )
                        continue
                    raise

            batch_still_incomplete = bool(
                [p for p in b_targets if p not in staging.files] or batch_truncated or batch_invalid
            )
            if not batch_still_incomplete and batch["key"] not in completed_batches:
                completed_batches.append(batch["key"])
            async with db_lock:
                cp = dict(task_obj.checkpoint_json or {})
                cp["completed_batches"] = list(completed_batches)
                cp["generated_files"] = staging.manifest()
                cp["truncated_files"] = list(batch_truncated)
                cp["batch_provenance"] = list(batch_provenance)
                cp["file_provenance"] = staging.export_provenance()
                cp["adaptive_batch_size"] = active_max_files
                if batch_quality_issues:
                    step_quality_issues = (step_quality_issues + batch_quality_issues)[-20:]
                if step_quality_issues:
                    cp["batch_quality_issues"] = list(step_quality_issues)
                if step_parse_diagnostics:
                    cp["parse_diagnostics"] = list(step_parse_diagnostics)
                cp["file_progress"] = compute_file_progress(
                    all_target_paths, staging.files, batch_truncated
                )
                if bp.get("required_files"):
                    cp["blueprint"] = bp
                task_obj.checkpoint_json = cp
                db.commit()

        async with db_lock:
            if step_key and step_key not in completed_keys:
                completed_keys.append(step_key)
            db.commit()
        combined_out = "\n\n".join(step_outputs)
        meta = {
            "output_chars": len(combined_out),
            "batches_completed": len(completed_batches),
            "staged_count": len(staging.files),
            "adaptive_batch_size": active_max_files,
            "batch_provenance": list(batch_provenance),
            "file_provenance": staging.export_provenance(),
        }
        return combined_out, meta, bp

    async def _verify_repair_and_package(
        self,
        db: Session,
        *,
        db_lock: asyncio.Lock,
        user_id: str,
        task_obj: Task,
        parent_task: Task,
        cleaned_goal: str,
        stack: dict[str, Any],
        staging: SafeFileStaging,
        dep_context: dict[str, str],
        blueprint: dict[str, Any],
        plan_snapshot: list[dict[str, Any]],
        completed_keys: list[str],
        truncated_files: Optional[list[str]] = None,
        max_repair_attempts: Optional[int] = None,
        blueprint_validation: Optional[dict[str, Any]] = None,
        source_provenance: Optional[dict[str, Any]] = None,
        lifecycle: Optional[Any] = None,
        requirements: Optional[Any] = None,
        repair_workspace_root: Optional[Path] = None,
        allow_network: bool = False,
    ) -> tuple[str, dict[str, Any], dict[str, Any], Optional[FileRecord], dict[str, Any], list[str]]:
        """Shared verification, targeted repair, completion gate, and packaging workflow
        used identically by both run_goal() and resume_goal().
        """
        if max_repair_attempts is None:
            max_repair_attempts = int(get_settings().AGENT_MAX_REPAIR_ATTEMPTS)
        max_repair_attempts = min(max(int(max_repair_attempts), 0), MAX_STAGE4_REPAIR_ATTEMPTS)
        repair_limits = _step_budget_limits(
            max(int(get_settings().AGENT_MAX_TURNS_PER_TASK), max(int(max_repair_attempts), 1))
        )
        src_prov = source_provenance if isinstance(source_provenance, dict) else {}
        repair_batch_provenance: list[dict[str, Any]] = _merge_batch_provenance_lists(
            src_prov.get("batch_provenance"),
            (task_obj.checkpoint_json or {}).get("batch_provenance"),
        )
        if isinstance(src_prov.get("file_provenance"), dict):
            staging.restore_provenance(src_prov["file_provenance"])
        active_truncated: list[str] = list(dict.fromkeys(truncated_files or []))
        for dep_id, dep_text in dep_context.items():
            if not dep_text:
                continue
            parsed = parse_multi_file_output_detailed(dep_text, strip_root_prefix=stack["slug"])
            if parsed.complete_files:
                # F1: Validate quality before staging fallback dep_context outputs so rejected
                # stub/placeholder/empty files from raw step_outputs can never be resurrected.
                dep_quality = validate_batch_output_quality(
                    parsed.complete_files,
                    expected_targets=None,
                    truncated_files=parsed.truncated_files,
                )
                if dep_quality["valid_files"]:
                    staging.stage_and_merge(
                        task_id=dep_id,
                        candidate_files=dep_quality["valid_files"],
                        allow_overwrite_other_task=False,
                    )
            for tf in parsed.truncated_files:
                if tf not in staging.files and tf not in active_truncated:
                    active_truncated.append(tf)

        merged_files = dict(staging.files)
        if not merged_files:
            raise AscenException(
                "Project build steps did not produce structured files (=== FILE: path ===).",
                status_code=500,
                error_code="empty_project_output",
            )

        # Auto-inject official React Bits registry/components + gluestack-inspired CSS tokens
        from app.agent.ui_design_system import inject_ui_starter_files
        from app.sandbox.universal_verifier import (
            ensure_fastapi_single_prefix,
            ensure_js_service_export_aliases,
            ensure_nextjs_use_client,
            ensure_preview_router_basename,
            ensure_python_declared_extras,
            ensure_single_react_router,
            ensure_vite_proxy_env_target,
        )

        before_ui_snapshot = dict(merged_files)
        merged_files = inject_ui_starter_files(
            merged_files, cleaned_goal, stack, fetch_official=True
        )
        ui_changed_paths = [
            p
            for p, content in merged_files.items()
            if before_ui_snapshot.get(p) != content
        ]
        auto_fixed_paths: list[str] = list(ui_changed_paths)
        merged_files, added_py_extras = ensure_python_declared_extras(merged_files)
        auto_fixed_paths.extend(note.split(":", 1)[0] for note in added_py_extras)
        merged_files, fa_prefix_fixed = ensure_fastapi_single_prefix(merged_files)
        auto_fixed_paths.extend(fa_prefix_fixed)
        merged_files, js_alias_fixed = ensure_js_service_export_aliases(merged_files)
        auto_fixed_paths.extend(js_alias_fixed)
        merged_files, vite_fixed = ensure_vite_proxy_env_target(merged_files)
        auto_fixed_paths.extend(vite_fixed)
        merged_files, router_fixed = ensure_single_react_router(merged_files)
        auto_fixed_paths.extend(router_fixed)
        merged_files, basename_fixed = ensure_preview_router_basename(merged_files)
        auto_fixed_paths.extend(basename_fixed)
        merged_files, next_client_fixed = ensure_nextjs_use_client(merged_files)
        auto_fixed_paths.extend(next_client_fixed)
        if auto_fixed_paths:
            staged_auto_fixes = {
                p: merged_files[p]
                for p in dict.fromkeys(auto_fixed_paths)
                if p in merged_files
            }
            if staged_auto_fixes:
                staging.stage_and_merge(
                    task_id=f"{task_obj.id}:auto_fixes",
                    candidate_files=staged_auto_fixes,
                    allow_overwrite_other_task=True,
                    source_batch="auto_fixes",
                )

        bp_req_files = [f["path"] for f in (blueprint.get("required_files") or [])] or None
        report, blockers = await self._run_full_verification_checks(
            user_id=user_id,
            files=merged_files,
            cleaned_goal=cleaned_goal,
            stack=stack,
            allow_network=bool(allow_network),
            required_files=bp_req_files,
            truncated_files=active_truncated,
            blueprint_validation=blueprint_validation,
        )
        repaired = False
        repair_attempts = 0
        repair_stop_reason: Optional[str] = None
        repair_status: Optional[str] = None
        repair_attempts_detail: list[dict[str, Any]] = []
        seen_fingerprints: set[str] = set()
        seen_patch_hashes: set[str] = set()
        last_regression_feedback: Optional[str] = None
        init_fp = str((report.get("diagnosis") or {}).get("fingerprint") or "").strip()
        if init_fp:
            seen_fingerprints.add(init_fp)

        # Authoritative Stage 5.1.3 repair eligibility (Stage 4.4 diagnoses override legacy flag)
        repair_allowed, repair_eligibility_reason = _evaluate_repair_eligibility(report)
        report["repair_eligibility"] = {
            "allowed": repair_allowed,
            "reason": repair_eligibility_reason,
        }
        if blockers and not repair_allowed:
            repair_status = REPAIR_STATUS_REQUIRED
            repair_stop_reason = repair_eligibility_reason

        # Bounded targeted repair loop (hard cap <= MAX_STAGE4_REPAIR_ATTEMPTS, budgets & stall guards)
        while blockers and repair_attempts < max_repair_attempts and repair_stop_reason is None:
            import time as _time

            t_rep_start = _time.perf_counter()
            repair_attempts += 1
            cur_s4 = list((report.get("diagnosis") or {}).get("stage4_diagnoses") or [])
            primary_diag = next(
                (d for d in cur_s4 if d.get("can_auto_repair") and not d.get("is_downstream")),
                (cur_s4[0] if cur_s4 else {}),
            )
            repair_attempt_id = f"rep_{task_obj.id[:8]}_{repair_attempts}"
            repair_prompt = _build_targeted_repair_prompt(
                cleaned_goal,
                report,
                merged_files,
                attempt=repair_attempts,
                max_attempts=max_repair_attempts,
                truncated_files=active_truncated,
                blueprint=blueprint,
                regression_feedback=last_regression_feedback,
            )
            repair_expected_targets = list(
                dict.fromkeys(
                    active_truncated
                    + list((report.get("completeness_summary") or {}).get("missing_required_files") or [])
                )
            )
            before_report = report
            before_blockers = list(blockers)
            before_merged = dict(merged_files)
            before_truncated = list(active_truncated)
            try:
                fix_resp = await self.failover.execute_step_with_failover(
                    db=db,
                    task_obj=task_obj,
                    parent_task=parent_task,
                    user_id=user_id,
                    capability="code",
                    system_prompt=AGENT_SYSTEM_PROMPT,
                    user_prompt=repair_prompt,
                    original_request=cleaned_goal,
                    plan_steps=plan_snapshot,
                    completed_subtasks=list(completed_keys),
                    remaining_work=["save_verify_project"],
                    staging=staging,
                    max_tokens=12000,
                    output_validator=lambda txt: default_output_validator(txt, expect_files=True),
                    budget_limits=repair_limits,
                    expected_files=len(repair_expected_targets),
                    strip_root_prefix=stack["slug"],
                )
                parsed_fix = parse_multi_file_output_detailed(
                    fix_resp.content, strip_root_prefix=stack["slug"]
                )
                if parsed_fix.rejected_files or parsed_fix.duplicate_files:
                    async with db_lock:
                        cp_rep = dict(task_obj.checkpoint_json or {})
                        cp_rep["parse_diagnostics"] = merge_parse_diagnostics(
                            cp_rep.get("parse_diagnostics"),
                            batch_key=f"repair:{repair_attempts}",
                            rejected_files=parsed_fix.rejected_files,
                            duplicate_files=parsed_fix.duplicate_files,
                        )
                        task_obj.checkpoint_json = cp_rep
                        db.commit()
                fix_provider = _safe_prov_str(getattr(fix_resp, "provider", None))
                fix_model = _safe_prov_str(getattr(fix_resp, "model_id", None))
                fix_meta = getattr(fix_resp, "raw_metadata", None) or {}
                repair_key = f"repair:{repair_attempts}"
                fix_quality = validate_batch_output_quality(
                    parsed_fix.complete_files,
                    expected_targets=None,
                    truncated_files=parsed_fix.truncated_files,
                )
                if fix_quality["invalid_files"]:
                    model_degradation_tracker.record_failure(
                        fix_provider,
                        fix_model,
                        fix_quality["error_code"] or "low_quality_output",
                    )
                repair_batch_provenance = _upsert_batch_provenance(
                    repair_batch_provenance,
                    _make_batch_provenance_record(
                        batch_key=repair_key,
                        provider=fix_provider,
                        model_id=fix_model,
                        tokens_out=getattr(fix_resp, "tokens_out", None),
                        output_chars=len(fix_resp.content or ""),
                        finish_reason=fix_meta.get("finish_reason"),
                        truncated=bool(parsed_fix.truncated_files),
                        files_received=len(fix_quality["valid_files"]),
                        files_expected=max(
                            len(repair_expected_targets),
                            len(parsed_fix.complete_files),
                        ),
                    ),
                )
                if fix_quality["valid_files"]:
                    patch_hash = _hash_repair_patch(fix_quality["valid_files"])
                    if patch_hash in seen_patch_hashes:
                        repair_stop_reason = "duplicate_repair_patch"
                        repair_status = REPAIR_STATUS_FAILED
                        repair_attempts_detail.append({
                            "repair_attempt_id": repair_attempt_id,
                            "failure_id": primary_diag.get("failure_id"),
                            "root_cause_hypothesis": primary_diag.get("root_cause_hypothesis"),
                            "confidence": primary_diag.get("confidence", "low"),
                            "affected_files": list(primary_diag.get("affected_files") or []),
                            "proposed_changes": sorted(fix_quality["valid_files"].keys()),
                            "applied_changes": [],
                            "static_validation_result": "NOT EXECUTED",
                            "runtime_verification_result": "NOT EXECUTED",
                            "api_verification_result": "NOT EXECUTED",
                            "database_verification_result": "NOT EXECUTED",
                            "regression_result": "none",
                            "rollback_status": "not_needed",
                            "final_repair_status": REPAIR_STATUS_FAILED,
                            "sanitized_failure_reason": "Duplicate identical repair patch skipped.",
                            "duration_ms": int((_time.perf_counter() - t_rep_start) * 1000),
                        })
                        break
                    seen_patch_hashes.add(patch_hash)

                    atomic_res = staging.apply_atomic_repair_batch(
                        task_id=f"{task_obj.id}:repair:{repair_attempts}",
                        candidate_files=fix_quality["valid_files"],
                        workspace_root=repair_workspace_root,
                        source_batch=repair_key,
                        source_provider=fix_provider,
                        source_model_id=fix_model,
                    )
                    if not atomic_res["applied"]:
                        repair_stop_reason = "unsafe_repair_path"
                        repair_status = REPAIR_STATUS_REQUIRED
                        repair_attempts_detail.append({
                            "repair_attempt_id": repair_attempt_id,
                            "failure_id": primary_diag.get("failure_id"),
                            "root_cause_hypothesis": primary_diag.get("root_cause_hypothesis"),
                            "confidence": primary_diag.get("confidence", "low"),
                            "affected_files": list(primary_diag.get("affected_files") or []),
                            "proposed_changes": sorted(fix_quality["valid_files"].keys()),
                            "applied_changes": [],
                            "static_validation_result": "FAILED",
                            "runtime_verification_result": "NOT EXECUTED",
                            "api_verification_result": "NOT EXECUTED",
                            "database_verification_result": "NOT EXECUTED",
                            "regression_result": "none",
                            "rollback_status": "not_needed",
                            "final_repair_status": REPAIR_STATUS_REQUIRED,
                            "sanitized_failure_reason": f"Rejected unsafe repair path(s): {atomic_res['rejected']}",
                            "duration_ms": int((_time.perf_counter() - t_rep_start) * 1000),
                        })
                        break

                    repaired_set = set(atomic_res["accepted"])
                    if lifecycle is not None and repaired_set:
                        lifecycle.invalidate_evidence_for_files(sorted(repaired_set))
                    active_truncated = [
                        tf for tf in active_truncated if tf not in repaired_set
                    ]
                    for tf in parsed_fix.truncated_files:
                        if tf not in active_truncated:
                            active_truncated.append(tf)
                    merged_files = dict(staging.files)
                    # Re-apply deterministic auto-fixers and UI starter/Tailwind wiring after each repair patch so
                    # newly introduced EmailStr/BrowserRouter/Vite proxy/Tailwind utility issues don't cause regressions.
                    before_rep_ui = dict(merged_files)
                    merged_files = inject_ui_starter_files(
                        merged_files, cleaned_goal, stack, fetch_official=False
                    )
                    rep_ui_paths = [
                        p
                        for p, content in merged_files.items()
                        if before_rep_ui.get(p) != content
                    ]
                    merged_files, rep_py_extras = ensure_python_declared_extras(merged_files)
                    merged_files, rep_fa_prefix_fixed = ensure_fastapi_single_prefix(merged_files)
                    merged_files, rep_js_alias_fixed = ensure_js_service_export_aliases(merged_files)
                    merged_files, rep_vite_fixed = ensure_vite_proxy_env_target(merged_files)
                    merged_files, rep_router_fixed = ensure_single_react_router(merged_files)
                    merged_files, rep_basename_fixed = ensure_preview_router_basename(merged_files)
                    merged_files, rep_next_client_fixed = ensure_nextjs_use_client(merged_files)
                    rep_auto_paths = list(
                        dict.fromkeys(
                            rep_ui_paths
                            + [note.split(":", 1)[0] for note in rep_py_extras]
                            + rep_fa_prefix_fixed
                            + rep_js_alias_fixed
                            + rep_vite_fixed
                            + rep_router_fixed
                            + rep_basename_fixed
                            + rep_next_client_fixed
                        )
                    )
                    if rep_auto_paths:
                        staging.stage_and_merge(
                            task_id=f"{task_obj.id}:repair:{repair_attempts}:auto_fixes",
                            candidate_files={p: merged_files[p] for p in rep_auto_paths if p in merged_files},
                            allow_overwrite_other_task=True,
                            source_batch=f"repair:{repair_attempts}:auto_fixes",
                        )
                        merged_files = dict(staging.files)
                    after_report, after_blockers = await self._run_full_verification_checks(
                        user_id=user_id,
                        files=merged_files,
                        cleaned_goal=cleaned_goal,
                        stack=stack,
                        allow_network=bool(allow_network),
                        required_files=bp_req_files,
                        truncated_files=active_truncated,
                        blueprint_validation=blueprint_validation,
                    )
                    regressed, reg_reasons = _detect_verification_regression(before_report, after_report)
                    outcome = _classify_repair_outcome(before_report, after_report, regressed=regressed)
                    after_stages = after_report.get("stages") or {}
                    rollback_status = "not_needed"
                    if regressed and atomic_res["snapshot"] is not None:
                        staging.restore(atomic_res["snapshot"])
                        merged_files = before_merged
                        active_truncated = before_truncated
                        report = before_report
                        blockers = before_blockers
                        rollback_status = "rolled_back"
                        last_regression_feedback = "; ".join(reg_reasons)[:400]
                        if repair_attempts >= max_repair_attempts:
                            repair_stop_reason = "repair_caused_regression"
                        repair_status = REPAIR_STATUS_FAILED
                    else:
                        last_regression_feedback = None
                        report = after_report
                        blockers = after_blockers
                        repaired = True
                        repair_status = outcome
                    repair_attempts_detail.append({
                        "repair_attempt_id": repair_attempt_id,
                        "failure_id": primary_diag.get("failure_id"),
                        "root_cause_hypothesis": primary_diag.get("root_cause_hypothesis"),
                        "confidence": primary_diag.get("confidence", "low"),
                        "affected_files": list(primary_diag.get("affected_files") or []),
                        "proposed_changes": sorted(fix_quality["valid_files"].keys()),
                        "applied_changes": sorted(atomic_res["accepted"]),
                        "static_validation_result": after_stages.get("static", "NOT EXECUTED"),
                        "runtime_verification_result": after_stages.get("runtime", "NOT APPLICABLE"),
                        "api_verification_result": after_stages.get("api_runtime", "NOT APPLICABLE"),
                        "database_verification_result": after_stages.get("multi_service", "NOT APPLICABLE"),
                        "regression_result": f"REGRESSED: {'; '.join(reg_reasons)[:200]}" if regressed else "PASSED",
                        "rollback_status": rollback_status,
                        "final_repair_status": outcome,
                        "sanitized_failure_reason": ("; ".join(reg_reasons)[:240] if regressed else ("; ".join(after_blockers[:3])[:240] if after_blockers else None)),
                        "duration_ms": int((_time.perf_counter() - t_rep_start) * 1000),
                    })
                    if regressed:
                        if repair_attempts < max_repair_attempts:
                            continue
                        break
                    new_fp = str((report.get("diagnosis") or {}).get("fingerprint") or "").strip()
                    if blockers and new_fp and new_fp in seen_fingerprints:
                        repair_stop_reason = "repeated_failure_fingerprint"
                        break
                    if new_fp:
                        seen_fingerprints.add(new_fp)
                elif fix_quality["invalid_files"]:
                    repair_stop_reason = "invalid_repair_output"
                    repair_status = REPAIR_STATUS_FAILED
                    break
                else:
                    repair_stop_reason = "empty_repair_output"
                    repair_status = REPAIR_STATUS_FAILED
                    break
            except (TaskCancelledError, BudgetExceededError):
                raise
            except AscenException:
                repair_stop_reason = "repair_call_failed"
                repair_status = REPAIR_STATUS_FAILED
                break

        report["repair_status"] = repair_status
        report["repair_attempts_detail"] = repair_attempts_detail
        report["completion_blockers"] = list(blockers)
        report["verification_level"] = report.get("overall_status", "UNVERIFIED")
        v_status = report.get("verification_status")
        if blockers and v_status not in ("FAILED", "NEEDS_REVIEW"):
            v_status = "NEEDS_REVIEW"
            report["verification_status"] = v_status
        report["fully_verified"] = (
            report.get("overall_status") == "FULLY VERIFIED"
            and (v_status in (None, "FULLY_VERIFIED"))
            and repair_status not in (REPAIR_STATUS_UNVERIFIED, REPAIR_STATUS_FAILED, REPAIR_STATUS_REQUIRED)
        )

        # F11 + M4: Reuse shared secret-free provenance & degradation sanitizers
        sanitized_prov = sanitize_batch_provenance(repair_batch_provenance, max_entries=40)
        deg_avoided_raw = (
            list((task_obj.checkpoint_json or {}).get("degradation_avoided") or [])
            + list(src_prov.get("degradation_avoided") or [])
        )
        sanitized_deg = sanitize_degradation_avoided(deg_avoided_raw, max_entries=20)
        if sanitized_prov:
            report["batch_provenance"] = sanitized_prov
        if sanitized_deg:
            report["degradation_avoided"] = sanitized_deg

        # L1: Attach compact, secret-free repair summary to report, checkpoint, and parent result_data
        quality_issues_raw = (task_obj.checkpoint_json or {}).get("batch_quality_issues") or []
        repair_summary: dict[str, Any] = {
            "repaired": bool(repaired),
            "repair_status": repair_status,
            "attempts": int(repair_attempts),
            "max_attempts": int(max_repair_attempts),
            "eligibility_allowed": repair_allowed,
            "eligibility_reason": repair_eligibility_reason,
            "stop_reason": _normalize_provenance_value(repair_stop_reason, fallback="none")[:80] if repair_stop_reason else "none",
            "quality_issue_count": len(quality_issues_raw) if isinstance(quality_issues_raw, list) else 0,
        }
        report["repair_summary"] = repair_summary

        # M5: Record initial report generation timestamp for historical reference
        report.setdefault("report_generated_at", datetime.now(timezone.utc).isoformat())
        report.setdefault("reverified", False)

        # Stage 4.5 / 5.2 / 5.3: Unified lifecycle tracking, traceability & strict packaging validation
        from app.agent.project_lifecycle import (
            LifecycleState,
            ProjectLifecycleOrchestrator,
            StageResult,
            build_requirement_traceability,
            filter_and_validate_package_files,
            render_requirement_summary_markdown,
        )

        owns_guard = lifecycle is None
        eff_lifecycle = lifecycle if lifecycle is not None else ProjectLifecycleOrchestrator(
            lifecycle_id=f"lc_{parent_task.id}",
            goal=cleaned_goal,
        )
        if owns_guard:
            eff_lifecycle.acquire_execution_guard()
        zip_rec: Optional[FileRecord] = None
        bundle_art: dict[str, Any] = {}
        try:
            eff_lifecycle.repair_attempts = int(repair_attempts)
            stages_map = report.get("stages") or {}
            eff_lifecycle.transition_if_valid(
                LifecycleState.REQUIREMENTS_EXTRACTED,
                stage_result=StageResult(stage_name="requirements_extracted", status="PASSED", input_summary={"goal_len": len(cleaned_goal)}),
            )
            eff_lifecycle.transition_if_valid(
                LifecycleState.PLANNED,
                stage_result=StageResult(stage_name="planned", status="PASSED", output_summary={"plan_steps": len(plan_snapshot)}),
            )
            eff_lifecycle.transition_if_valid(LifecycleState.GENERATING)
            eff_lifecycle.transition_if_valid(
                LifecycleState.GENERATION_COMPLETED,
                stage_result=StageResult(stage_name="generating", status="PASSED", output_summary={"file_count": len(merged_files)}),
            )
            eff_lifecycle.transition_if_valid(
                LifecycleState.STATIC_VALIDATION,
                stage_result=StageResult(stage_name="static_validation", status=stages_map.get("static", "NOT EXECUTED")),
            )
            eff_lifecycle.transition_if_valid(
                LifecycleState.BUILD_VERIFICATION,
                stage_result=StageResult(stage_name="build_verification", status=stages_map.get("build", "NOT APPLICABLE")),
            )
            eff_lifecycle.transition_if_valid(
                LifecycleState.RUNTIME_VERIFICATION,
                stage_result=StageResult(stage_name="runtime_verification", status=stages_map.get("runtime", "NOT APPLICABLE")),
            )
            eff_lifecycle.transition_if_valid(
                LifecycleState.API_VERIFICATION,
                stage_result=StageResult(stage_name="api_verification", status=stages_map.get("api_runtime", "NOT APPLICABLE")),
            )
            eff_lifecycle.transition_if_valid(
                LifecycleState.MULTI_SERVICE_VERIFICATION,
                stage_result=StageResult(stage_name="multi_service_verification", status=stages_map.get("multi_service", "NOT APPLICABLE")),
            )
            eff_lifecycle.stage_results["browser_e2e_verification"] = StageResult(
                stage_name="browser_e2e_verification",
                status=stages_map.get("browser_e2e", "NOT APPLICABLE"),
            )
            eff_lifecycle.stage_results["integration_verification"] = StageResult(
                stage_name="integration_verification",
                status=stages_map.get("integration", "NOT APPLICABLE"),
            )
            if repair_attempts > 0:
                eff_lifecycle.transition_if_valid(LifecycleState.FAILURE_DIAGNOSIS)
                eff_lifecycle.transition_if_valid(LifecycleState.REPAIRING)
                eff_lifecycle.transition_if_valid(
                    LifecycleState.RE_VERIFICATION,
                    stage_result=StageResult(stage_name="re_verification", status=str(repair_status or "NOT EXECUTED")),
                )

            traceability = build_requirement_traceability(
                cleaned_goal,
                merged_files,
                report,
                stack=stack,
                requirements=requirements,
            )
            report["requirement_traceability"] = traceability
            eff_lifecycle.transition_if_valid(
                LifecycleState.COMPLETION_GATE,
                stage_result=StageResult(
                    stage_name="completion_gate",
                    status="PASSED" if not blockers else "FAILED",
                    output_summary={"blocker_count": len(blockers)},
                ),
            )
            eff_lifecycle.transition_if_valid(LifecycleState.PACKAGING)

            pkg_check = filter_and_validate_package_files(
                merged_files,
                required_files=bp_req_files,
            )
            if pkg_check["excluded"]:
                report["packaging_excluded"] = pkg_check["excluded"][:30]

            # Stage 5.1.2: Block ZIP creation honestly when package validation fails
            if not pkg_check["ok"]:
                pkg_reasons: list[str] = []
                if pkg_check["missing_required"]:
                    pkg_reasons.append(f"Missing required package file(s): {', '.join(pkg_check['missing_required'][:10])}")
                if not pkg_check["clean_files"]:
                    pkg_reasons.append("No valid safe files remained after packaging validation.")
                pkg_err = "; ".join(pkg_reasons) or "Package validation failed."
                blockers = list(dict.fromkeys(list(blockers) + [pkg_err]))
                report["packaging_failed"] = True
                report["packaging_error"] = pkg_err
                report["completion_blockers"] = list(blockers)
                report["overall_status"] = "FAILED"
                report["verification_status"] = "FAILED"
                report["passed"] = False
                report["fully_verified"] = False
                eff_lifecycle.transition_if_valid(
                    LifecycleState.FAILED,
                    stage_result=StageResult(stage_name="packaging", status="FAILED", error_summary=pkg_err),
                    error=pkg_err,
                )
                report["lifecycle_summary"] = eff_lifecycle.observability_summary()
                lifecycle_cp = eff_lifecycle.to_checkpoint()
                bundle_files: dict[str, str] = {}
            else:
                bundle_files = dict(pkg_check["clean_files"])
                bundle_files["VERIFICATION_REPORT.md"] = render_verification_report_markdown(report)
                bundle_files["REQUIREMENT_SUMMARY.md"] = render_requirement_summary_markdown(traceability)
                terminal_state = eff_lifecycle.evaluate_final_terminal_state(
                    report, traceability, blockers=blockers
                )
                eff_lifecycle.transition_if_valid(terminal_state)
                report["lifecycle_summary"] = eff_lifecycle.observability_summary()
                lifecycle_cp = eff_lifecycle.to_checkpoint()
                zip_rec, bundle_art = save_project_bundle(
                    db,
                    user_id=user_id,
                    project_slug=stack["slug"],
                    files=bundle_files,
                    verification=report,
                )
        finally:
            if owns_guard:
                eff_lifecycle.release_execution_guard()

        final_file_provenance = staging.export_provenance()
        async with db_lock:
            task_obj.checkpoint_json = {
                "tool": "save_verify_project",
                "file_id": zip_rec.id if zip_rec is not None else None,
                "file_count": len(bundle_files),
                "packaging_failed": zip_rec is None,
                "repaired": repaired,
                "repair_attempts": repair_attempts,
                "repair_stop_reason": repair_stop_reason,
                "repair_summary": repair_summary,
                "overall_status": report["overall_status"],
                "verification_level": report["verification_level"],
                "fully_verified": report["fully_verified"],
                "verification_passed": bool(report["passed"] and not blockers and zip_rec is not None),
                "completion_blockers": list(blockers),
                "incomplete_reason": "; ".join(blockers[:5]) if blockers else None,
                "truncated_files": list(active_truncated),
                "blueprint": blueprint if blueprint.get("required_files") else None,
                "batch_provenance": list(repair_batch_provenance),
                "file_provenance": final_file_provenance,
                "lifecycle": lifecycle_cp,
            }
            if isinstance(parent_task.checkpoint_json, dict):
                p_cp = dict(parent_task.checkpoint_json)
                p_cp["lifecycle"] = lifecycle_cp
                parent_task.checkpoint_json = p_cp
            else:
                parent_task.checkpoint_json = {"lifecycle": lifecycle_cp}
            db.commit()

        passed_cnt = sum(1 for c in report["checks"] if c["passed"])
        total_cnt = len(report["checks"])
        if zip_rec is not None:
            summary_line = (
                f"Packaged {len(bundle_files)} files (including VERIFICATION_REPORT.md) into {zip_rec.original_name} "
                f"({zip_rec.size_bytes} bytes). Status: {report['overall_status']} ({passed_cnt}/{total_cnt} checks passed)."
            )
        else:
            summary_line = (
                f"Packaging blocked due to validation failure: {report.get('packaging_error', 'unknown error')}. "
                f"Status: {report['overall_status']} ({passed_cnt}/{total_cnt} checks passed)."
            )
        if blockers:
            summary_line += "\nIncomplete reasons: " + "; ".join(blockers[:4])
        if report.get("not_executed_reasons"):
            summary_line += "\nNotes: " + " ".join(report["not_executed_reasons"])
        meta = {
            "file_id": zip_rec.id if zip_rec is not None else None,
            "file_count": len(bundle_files),
            "packaging_failed": zip_rec is None,
            "verification": report,
            "repair_summary": repair_summary,
            "completion_blockers": list(blockers),
            "batch_provenance": list(repair_batch_provenance),
            "file_provenance": final_file_provenance,
        }
        return summary_line, meta, report, zip_rec, bundle_art, blockers

    async def run_goal(
        self,
        db: Session,
        *,
        user_id: str,
        goal: str,
        conversation_id: Optional[str] = None,
        generate_assets: bool = True,
        dry_run: bool = False,
        allow_network: bool = False,
    ) -> AgentGoalResponse:
        cleaned_goal = (goal or "").strip()
        steps: list[PlannedStep] = task_planner.build_goal_plan(
            cleaned_goal,
            generate_assets=generate_assets,
        )

        # Persist parent goal task & subtask DAG in SQLite
        parent_task = task_manager.create_task(
            db,
            user_id=user_id,
            title=f"Goal: {cleaned_goal[:120]}",
            description=cleaned_goal,
            task_type="autonomous_goal",
            priority=1,
            conversation_id=conversation_id,
            context_json={"dry_run": dry_run, "generate_assets": generate_assets},
        )

        key_to_task: dict[str, Task] = {}
        task_to_key: dict[str, str] = {}
        subtasks: list[Task] = []

        for step in steps:
            dep_ids = [key_to_task[d].id for d in step.depends_on if d in key_to_task]
            sub = task_manager.create_task(
                db,
                user_id=user_id,
                title=step.title,
                description=step.description,
                task_type=step.capability,
                priority=step.priority,
                conversation_id=conversation_id,
                parent_task_id=parent_task.id,
                dependencies=dep_ids,
                context_json={"key": step.key, "tool": step.tool},
                requires_approval=step.requires_approval,
            )
            key_to_task[step.key] = sub
            task_to_key[sub.id] = step.key
            subtasks.append(sub)

        await task_event_bus.broadcast(
            user_id,
            "plan_created",
            {
                "parent_task_id": parent_task.id,
                "steps": [
                    {
                        "task_id": s.id,
                        "key": task_to_key[s.id],
                        "title": s.title,
                        "type": s.task_type,
                        "tool": (s.context_json or {}).get("tool"),
                        "requires_approval": s.requires_approval,
                        "depends_on": s.dependencies,
                    }
                    for s in subtasks
                ],
            },
        )

        if dry_run:
            return self._build_response(parent_task, subtasks, [], None, None, "Plan created (dry run; no tasks executed).")

        # Stage 5.2 / 5.3: Initialize live lifecycle orchestrator & acquire full-lifecycle guard
        from app.agent.project_lifecycle import (
            LifecycleState as _LCState,
            ProjectLifecycleOrchestrator as _PCO,
            StageResult as _StageRes,
        )

        run_lifecycle = _PCO(lifecycle_id=f"lc_{parent_task.id}", goal=cleaned_goal)
        run_lifecycle.acquire_execution_guard()
        try:
            await task_manager.update_status(
                db,
                parent_task,
                "running",
                progress=5,
                checkpoint_json=_build_parent_checkpoint(
                    parent_task.checkpoint_json,
                    file_ids=[],
                ) | {"lifecycle": run_lifecycle.to_checkpoint()},
                event_message=f"Starting autonomous execution ({len(subtasks)} steps).",
            )
        except Exception:
            run_lifecycle.release_execution_guard()
            raise

        db_lock = asyncio.Lock()
        saved_files: list[FileRecord] = []
        verification_result: Optional[dict[str, Any]] = None
        html_preview: Optional[str] = None
        bundle_artifacts: list[dict[str, Any]] = []
        hero_image_record: Optional[FileRecord] = None
        primary_deliverable_file: Optional[FileRecord] = None
        awaiting_approval_ids: list[str] = []
        staging = SafeFileStaging()
        project_blueprint: dict[str, Any] = {}
        project_requirements: Optional[ProjectRequirements] = None
        blueprint_validation: Optional[dict[str, Any]] = None
        run_batch_provenance: list[dict[str, Any]] = []
        plan_snapshot = [
            {"task_id": s.id, "key": task_to_key[s.id], "title": s.title, "depends_on": s.dependencies or []}
            for s in subtasks
        ]
        completed_keys: list[str] = []

        # Separate non-approval runnable subtasks from approval-gated external actions
        runnable_subtasks = [s for s in subtasks if not (s.requires_approval and not s.approved)]
        gated_subtasks = [s for s in subtasks if s.requires_approval and not s.approved]
        for gs in gated_subtasks:
            awaiting_approval_ids.append(gs.id)
            task_manager.add_history(
                db,
                task_id=gs.id,
                event_type="awaiting_approval",
                status="pending",
                message="Paused: explicit user approval required before external action.",
            )

        async def _execute_step(
            task_obj: Task, dep_context: dict[str, str]
        ) -> tuple[str, dict[str, Any]]:
            nonlocal hero_image_record, primary_deliverable_file, verification_result, html_preview, bundle_artifacts, project_blueprint, project_requirements, blueprint_validation, run_batch_provenance
            step_key = task_to_key.get(task_obj.id, "")
            tool_name = (task_obj.context_json or {}).get("tool")

            async def _on_attempt(event: RouteAttemptEvent) -> None:
                async with db_lock:
                    task_manager.add_history(
                        db,
                        task_id=task_obj.id,
                        event_type=f"route_{event.status}",
                        status=task_obj.status,
                        message=event.detail,
                        provider_internal=event.provider,
                        model_internal=event.model_id,
                        attempt=event.attempt,
                        latency_ms=event.latency_ms,
                    )

            # 1. Image asset generation tool (non-fatal optional asset; never fake!)
            if tool_name == "generate_image":
                try:
                    img_rec = await self.tools.generate_image(
                        db=db,
                        user_id=user_id,
                        prompt=task_obj.description,
                        width=768,
                        height=512,
                    )
                    async with db_lock:
                        hero_image_record = img_rec
                        saved_files.append(img_rec)
                        task_obj.checkpoint_json = {
                            "tool": "generate_image",
                            "file_id": img_rec.id,
                            "bytes": img_rec.size_bytes,
                            "verified": True,
                        }
                        db.commit()
                    return (
                        f"Generated hero image asset: {img_rec.original_name} ({img_rec.size_bytes} bytes).",
                        {"file_id": img_rec.id, "url": f"/api/v1/files/{img_rec.id}/download"},
                    )
                except AscenException as exc:
                    async with db_lock:
                        task_obj.checkpoint_json = {
                            "tool": "generate_image",
                            "skipped_asset": True,
                            "reason": exc.message,
                        }
                        db.commit()
                    return (
                        f"Image asset generation unavailable ({exc.message}); continuing without generated hero image.",
                        {"asset_available": False},
                    )

            # 2b. Parse, verify, optionally repair, and package a multi-file project bundle
            if tool_name == "save_verify_project":
                stack = detect_project_stack(cleaned_goal)
                summary_line, meta, report, zip_rec, bundle_art, blockers = (
                    await self._verify_repair_and_package(
                        db,
                        db_lock=db_lock,
                        user_id=user_id,
                        task_obj=task_obj,
                        parent_task=parent_task,
                        cleaned_goal=cleaned_goal,
                        stack=stack,
                        staging=staging,
                        dep_context=dep_context,
                        blueprint=project_blueprint,
                        plan_snapshot=plan_snapshot,
                        completed_keys=completed_keys,
                        blueprint_validation=blueprint_validation,
                        source_provenance={
                            "batch_provenance": list(run_batch_provenance),
                            "file_provenance": staging.export_provenance(),
                        },
                        lifecycle=run_lifecycle,
                        requirements=project_requirements,
                        allow_network=bool(allow_network),
                    )
                )
                async with db_lock:
                    if isinstance(meta.get("batch_provenance"), list):
                        run_batch_provenance = _merge_batch_provenance_lists(
                            run_batch_provenance, meta["batch_provenance"]
                        )
                    if zip_rec is not None:
                        saved_files.append(zip_rec)
                        primary_deliverable_file = zip_rec
                        bundle_artifacts.append(bundle_art)
                    verification_result = report
                return summary_line, meta

            # 2. Save real artifacts to user-scoped disk storage
            if tool_name == "write_file":
                source_text = "\n\n".join(dep_context.values()).strip()
                if not source_text:
                    raise AscenException(
                        "Previous build step produced no content to save.",
                        status_code=500,
                        error_code="empty_deliverable",
                    )
                blocks = extract_code_blocks(source_text)
                written: list[FileRecord] = []

                if is_website_goal(cleaned_goal):
                    html_blocks = blocks.get("html") or []
                    # Prefer the longest complete HTML block containing </html>
                    complete_blocks = [b for b in html_blocks if "</html>" in b.lower() and "<body" in b.lower()]
                    if complete_blocks:
                        html_body = max(complete_blocks, key=len)
                    elif html_blocks:
                        html_body = max(html_blocks, key=len)
                    elif "<html" in source_text.lower():
                        html_body = source_text
                    else:
                        html_body = ""
                    if not html_body:
                        raise AscenException(
                            "Website build step did not produce valid HTML content.",
                            status_code=500,
                            error_code="missing_html_output",
                        )
                    rec_html = self.tools.write_file(
                        db,
                        user_id=user_id,
                        filename="index.html",
                        content=html_body,
                    )
                    written.append(rec_html)
                    primary_deliverable_file = rec_html
                    html_preview = self._to_preview(
                        db, user_id=user_id, html_body=html_body, files=saved_files + written, title="Portfolio Preview"
                    )

                    # Save companion CSS/JS if emitted separately
                    if blocks.get("css"):
                        written.append(
                            self.tools.write_file(
                                db, user_id=user_id, filename="styles.css", content=blocks["css"][0]
                            )
                        )
                    if blocks.get("js") or blocks.get("javascript"):
                        js_src = (blocks.get("js") or blocks.get("javascript"))[0]
                        written.append(
                            self.tools.write_file(
                                db, user_id=user_id, filename="script.js", content=js_src
                            )
                        )

                    readme = (
                        f"# {cleaned_goal}\n\n"
                        "Generated autonomously by ASCEN Engine.\n\n"
                        "## Files\n" + "\n".join(f"- `{f.original_name}` ({f.size_bytes} bytes)" for f in written)
                    )
                    written.append(
                        self.tools.write_file(
                            db, user_id=user_id, filename="README.md", content=readme
                        )
                    )
                else:
                    filename = "deliverable.md"
                    content = source_text
                    if blocks.get("html"):
                        filename = "output.html"
                        content = blocks["html"][0]
                        html_preview = rendering_service.build_preview_document(content, title="Output Preview")
                    elif blocks.get("python"):
                        filename = "output.txt"
                        content = blocks["python"][0]
                    rec_out = self.tools.write_file(
                        db, user_id=user_id, filename=filename, content=content
                    )
                    written.append(rec_out)
                    primary_deliverable_file = rec_out

                saved_files.extend(written)
                checkpoint = {
                    "tool": "write_file",
                    "files": [{"file_id": f.id, "name": f.original_name, "bytes": f.size_bytes} for f in written],
                }
                task_obj.checkpoint_json = checkpoint
                db.commit()
                return (
                    "Saved files: " + ", ".join(f"{f.original_name} ({f.size_bytes} bytes)" for f in written),
                    checkpoint,
                )

            # 3. Verify actual saved file on disk (with 1 targeted autonomous repair attempt
            #    if HTML structure check fails; NEVER claim done without passing verification!)
            if tool_name == "verify_html":
                if not primary_deliverable_file:
                    raise AscenException(
                        "Verification failed: no saved deliverable file exists on disk.",
                        status_code=500,
                        error_code="verification_failed",
                    )
                report = self.tools.verify_saved_html(
                    db,
                    user_id=user_id,
                    file_id=primary_deliverable_file.id,
                )
                repaired = False
                if not report.passed and is_website_goal(cleaned_goal):
                    try:
                        _, broken_bytes = self.tools.read_file(
                            db, user_id=user_id, file_id=primary_deliverable_file.id
                        )
                        repair_prompt = (
                            "Fix this HTML5 file so it is a complete, valid, responsive document "
                            "with <!DOCTYPE html>, <html>, <head>, <title>, <meta name='viewport'>, "
                            "closed <style>, full <body> content, </body>, and </html>. "
                            f"Validator issues: {'; '.join(report.issues)}. "
                            "Return ONLY the fixed complete HTML inside a single ```html code block.\n\n"
                            + broken_bytes.decode("utf-8", errors="replace")[:4000]
                        )
                        fix_resp = await self.router.route_chat(
                            db=db,
                            messages=[
                                ChatMessage(role="system", content=AGENT_SYSTEM_PROMPT),
                                ChatMessage(role="user", content=repair_prompt),
                            ],
                            capability="code",
                            user_id=user_id,
                            max_tokens=5000,
                            on_attempt=_on_attempt,
                        )
                        fix_blocks = extract_code_blocks(fix_resp.content).get("html") or []
                        if fix_blocks:
                            fixed_html = max(fix_blocks, key=len)
                            fixed_rec = self.tools.write_file(
                                db,
                                user_id=user_id,
                                filename="index.html",
                                content=fixed_html,
                            )
                            primary_deliverable_file = fixed_rec
                            saved_files.append(fixed_rec)
                            html_preview = self._to_preview(
                                db, user_id=user_id, html_body=fixed_html, files=saved_files, title="Portfolio Preview"
                            )
                            report = self.tools.verify_saved_html(
                                db, user_id=user_id, file_id=fixed_rec.id
                            )
                            repaired = True
                    except AscenException:
                        pass

                verification_result = report.to_dict()
                task_obj.checkpoint_json = {
                    "tool": "verify_html",
                    "file_id": primary_deliverable_file.id,
                    "verification": verification_result,
                    "repaired": repaired,
                }
                db.commit()
                if not report.passed:
                    raise AscenException(
                        "Output verification failed: " + "; ".join(report.issues[:3]),
                        status_code=500,
                        error_code="verification_failed",
                    )
                summary_line = (
                    f"Verified {primary_deliverable_file.original_name}: "
                    f"{sum(1 for c in report.checks if c['passed'])}/{len(report.checks)} checks passed."
                )
                return summary_line, verification_result

            # 4. LLM-backed reasoning / code step routed through TaskFailoverEngine
            #    with pre-attempt persistent checkpoints, validation, and context forwarding
            ctx_parts = [v for v in dep_context.values() if v]
            prompt_text = task_obj.description
            if ctx_parts:
                ctx_joined = "\n\n".join(ctx_parts)
                if step_key == "build_docs" and len(ctx_joined) > 2500:
                    # Send compact file list / interface snippet instead of dumping full source files for README
                    file_headers = [
                        line.strip()
                        for line in ctx_joined.splitlines()
                        if line.strip().startswith("=== FILE:")
                    ]
                    if file_headers:
                        ctx_joined = "Generated files:\n" + "\n".join(file_headers[:60])
                    else:
                        ctx_joined = ctx_joined[:2500] + "\n... [truncated for README]"
                prompt_text = (
                    "[Context from previous verified steps]\n"
                    + ctx_joined
                    + f"\n\n[Current step]\n{task_obj.description}"
                )
            cap = task_obj.task_type if task_obj.task_type in ("chat", "reasoning", "code", "vision") else "chat"
            token_budget = _compute_step_token_budget(step_key, cap)
            expect_files = step_key in ("build_backend", "build_frontend", "build_project", "build_docs")
            remaining_keys = [
                k for k in task_to_key.values() if k not in completed_keys and k != step_key
            ]
            if step_key in ("build_backend", "build_frontend", "build_project"):
                combined_out, step_meta, resolved_bp = await self._run_batched_file_step(
                    db,
                    db_lock=db_lock,
                    user_id=user_id,
                    task_obj=task_obj,
                    parent_task=parent_task,
                    cleaned_goal=cleaned_goal,
                    step_key=step_key,
                    dep_context=dep_context,
                    cap=cap,
                    token_budget=token_budget,
                    staging=staging,
                    blueprint=project_blueprint,
                    plan_snapshot=plan_snapshot,
                    completed_keys=completed_keys,
                    remaining_keys=remaining_keys,
                )
                if step_meta.get("batch_provenance"):
                    async with db_lock:
                        run_batch_provenance = _merge_batch_provenance_lists(
                            run_batch_provenance, step_meta["batch_provenance"]
                        )
                if resolved_bp.get("required_files") and not project_blueprint.get("required_files"):
                    async with db_lock:
                        project_blueprint = resolved_bp
                return combined_out, step_meta
            if step_key == "plan_project":
                response, bp_out, bp_val_out, reqs_out = await self._run_plan_project_step(
                    db,
                    db_lock=db_lock,
                    user_id=user_id,
                    task_obj=task_obj,
                    parent_task=parent_task,
                    cleaned_goal=cleaned_goal,
                    prompt_text=prompt_text,
                    cap=cap,
                    token_budget=token_budget,
                    staging=staging,
                    plan_snapshot=plan_snapshot,
                    completed_keys=completed_keys,
                    remaining_keys=remaining_keys,
                )
                async with db_lock:
                    project_blueprint = bp_out
                    blueprint_validation = bp_val_out
                    project_requirements = reqs_out
            else:
                response = await self.failover.execute_step_with_failover(
                    db=db,
                    task_obj=task_obj,
                    parent_task=parent_task,
                    user_id=user_id,
                    capability=cap,
                    system_prompt=AGENT_SYSTEM_PROMPT,
                    user_prompt=prompt_text,
                    original_request=cleaned_goal,
                    plan_steps=plan_snapshot,
                    completed_subtasks=list(completed_keys),
                    remaining_work=remaining_keys,
                    staging=staging,
                    max_tokens=token_budget,
                    output_validator=(lambda txt: default_output_validator(txt, expect_files=expect_files)),
                )

            async with db_lock:
                if expect_files:
                    stack_hint = detect_project_stack(cleaned_goal)
                    self._stage_non_batched_file_output(
                        task_obj=task_obj,
                        staging=staging,
                        response=response,
                        step_key=step_key,
                        strip_root_prefix=stack_hint["slug"],
                    )
                if step_key and step_key not in completed_keys:
                    completed_keys.append(step_key)
                cp = dict(task_obj.checkpoint_json or {})
                cp["generated_files"] = staging.manifest()
                if step_key == "plan_project":
                    run_lifecycle.transition_if_valid(
                        _LCState.REQUIREMENTS_EXTRACTED,
                        stage_result=_StageRes(
                            stage_name="requirements_extracted",
                            status="PASSED" if (project_requirements is None or getattr(project_requirements, "valid", True)) else "FAILED",
                        ),
                    )
                    run_lifecycle.transition_if_valid(
                        _LCState.PLANNED,
                        stage_result=_StageRes(stage_name="planned", status="PASSED", output_summary={"plan_steps": len(plan_snapshot)}),
                    )
                    if project_requirements is not None:
                        cp["requirements"] = project_requirements.to_dict()
                    if project_blueprint.get("required_files"):
                        cp["blueprint"] = project_blueprint
                        if blueprint_validation is not None:
                            cp["blueprint_validation"] = blueprint_validation
                    else:
                        cp["blueprint_warning"] = (
                            "No structured BLUEPRINT_JSON returned after correction retry; "
                            "verifier-driven structural checks applied."
                        )
                elif step_key in ("build_backend", "build_frontend", "build_project"):
                    run_lifecycle.transition_if_valid(_LCState.GENERATING)
                    run_lifecycle.transition_if_valid(
                        _LCState.GENERATION_COMPLETED,
                        stage_result=_StageRes(stage_name="generating", status="PASSED", output_summary={"file_count": len(staging.files)}),
                    )
                task_obj.checkpoint_json = cp
                db.commit()
            return response.content, {"output_chars": len(response.content)}

        # Execute the DAG
        try:
            outputs = await task_executor.execute_dag(
                db=db,
                tasks=runnable_subtasks,
                runner=_execute_step,
                parent_task=parent_task,
            )
            err_texts = [v for k, v in outputs.items() if k.startswith("__err__:")]
            completion_blockers = list((verification_result or {}).get("completion_blockers") or [])
            if err_texts or (verification_result and (not verification_result.get("passed") or completion_blockers)):
                err_msg = (
                    err_texts[0]
                    if err_texts
                    else ("; ".join(completion_blockers[:5]) or "Output verification did not pass.")
                )
                fail_v_st = (verification_result or {}).get("verification_status") or (verification_result or {}).get("overall_status")
                fail_task_status = (
                    "needs_review"
                    if (not err_texts and fail_v_st == "NEEDS_REVIEW")
                    else "failed"
                )
                await task_manager.update_status(
                    db,
                    parent_task,
                    fail_task_status,
                    error_message=err_msg,
                    result_data={
                        "file_ids": [f.id for f in saved_files],
                        "verification": verification_result,
                        "verification_level": (verification_result or {}).get("overall_status"),
                        "verification_status": fail_v_st,
                        "completion_status": fail_task_status,
                        "fully_verified": False,
                        "incomplete_reason": err_msg,
                        "blueprint_validation": blueprint_validation,
                        "artifacts": bundle_artifacts,
                        "awaiting_approval_steps": awaiting_approval_ids,
                    },
                    checkpoint_json=_build_parent_checkpoint(
                        parent_task.checkpoint_json,
                        file_ids=[f.id for f in saved_files],
                        verification=verification_result,
                        blueprint=project_blueprint,
                        batch_provenance=run_batch_provenance,
                        file_provenance=staging.export_provenance(),
                        incomplete_reason=err_msg,
                        completion_blockers=completion_blockers,
                        blueprint_validation=blueprint_validation,
                        awaiting_approval=awaiting_approval_ids,
                    ),
                    event_message=err_msg,
                )
                return self._build_response(
                    parent_task, subtasks, saved_files, verification_result, html_preview, f"Goal could not be completed: {err_msg}", artifacts=bundle_artifacts
                )

            final_summary = (
                f"Completed and verified goal with {len(saved_files)} saved file(s)."
            )
            if bundle_artifacts:
                b = bundle_artifacts[0]
                ver = b.get("verification") or {}
                stack_info = detect_project_stack(cleaned_goal)
                passed_cnt = sum(1 for c in (ver.get("checks") or []) if c.get("passed"))
                total_cnt = len(ver.get("checks") or [])
                state_desc = ver.get("label") or ver.get("overall_status") or "Generated"
                proj_files = list(b.get("files") or [])
                folder_tree = render_folder_tree(proj_files, root_name=stack_info["slug"])
                stack_details = []
                if stack_info.get("frontend"):
                    stack_details.append(f"Frontend: `{stack_info['frontend']}`")
                if stack_info.get("backend"):
                    stack_details.append(f"Backend: `{stack_info['backend']}`")
                if stack_info.get("databases"):
                    stack_details.append(f"Database: `{', '.join(stack_info['databases'])}`")
                if stack_info.get("ai_ml"):
                    stack_details.append(f"AI/ML: `{', '.join(stack_info['ai_ml'])}`")
                if not stack_details and stack_info.get("languages"):
                    stack_details.append(f"Languages: `{', '.join(stack_info['languages'])}`")
                stack_line = " · ".join(stack_details) if stack_details else "Detected from prompt"

                summary_lines = [
                    f"### Project: `{stack_info['slug']}`",
                    f"- **Files Generated:** {b['file_count']} files",
                    f"- **Stack:** {stack_line}",
                    f"- **Verification Status:** {ver.get('overall_status', 'UNVERIFIED')} ({ver.get('verification_status', 'UNVERIFIED')}) — {state_desc} ({passed_cnt}/{total_cnt} checks passed)",
                    f"- **Download:** `{b['filename']}` (attached below)",
                    "",
                    "#### Folder Structure",
                    "```text",
                    folder_tree,
                    "```",
                ]
                api_contract = ver.get("api_contract") or {}
                if api_contract.get("applicable"):
                    matched_eps = api_contract.get("matched") or []
                    if api_contract.get("skipped") or (api_contract.get("passed") and not matched_eps):
                        summary_lines.append(
                            "\n- **API Contract Check:** Not executed (no matching backend/frontend API routes detected)"
                        )
                    elif api_contract.get("passed"):
                        summary_lines.append(
                            f"\n- **API Contract Check:** Passed ({len(matched_eps)} matched endpoint(s))"
                        )
                    elif api_contract.get("warning"):
                        summary_lines.append(
                            f"\n- **API Contract Warning:** {api_contract['warning']}"
                        )
                    else:
                        summary_lines.append(
                            "\n- **API Contract Warning:** Unmatched frontend route(s): "
                            + ", ".join(api_contract.get("unmatched_frontend_calls") or [])
                        )
                lims = ver.get("not_executed_reasons") or ver.get("limitations") or []
                if lims:
                    summary_lines.append("\n**Not executed / environment notes:**")
                    summary_lines.extend(f"- {l}" for l in lims)
                final_summary = "\n".join(summary_lines)
            if awaiting_approval_ids:
                final_summary += " Sensitive external action is paused awaiting your explicit approval."

            resolved_st = _resolve_honest_task_status(
                verification_result,
                has_bundle=bool(bundle_artifacts),
            )
            final_task_status = resolved_st["status"]
            await task_manager.update_status(
                db,
                parent_task,
                final_task_status,
                progress=100,
                result_text=final_summary,
                result_data={
                    "file_ids": [f.id for f in saved_files],
                    "verification": verification_result,
                    "verification_level": resolved_st["verification_level"],
                    "verification_status": resolved_st["verification_status"],
                    "completion_status": resolved_st["completion_status"],
                    "fully_verified": resolved_st["fully_verified"],
                    "incomplete_reason": resolved_st["incomplete_reason"],
                    "has_html_preview": bool(html_preview),
                    "artifacts": bundle_artifacts,
                    "awaiting_approval_steps": awaiting_approval_ids,
                },
                checkpoint_json=_build_parent_checkpoint(
                    parent_task.checkpoint_json,
                    file_ids=[f.id for f in saved_files],
                    verification=verification_result,
                    blueprint=project_blueprint,
                    batch_provenance=run_batch_provenance,
                    file_provenance=staging.export_provenance(),
                    incomplete_reason=resolved_st["incomplete_reason"],
                    blueprint_validation=blueprint_validation,
                    awaiting_approval=awaiting_approval_ids,
                ),
                event_message=final_summary,
            )
            return self._build_response(
                parent_task, subtasks, saved_files, verification_result, html_preview, final_summary, artifacts=bundle_artifacts
            )

        except (TaskCancelledError, ApprovalRequiredError) as exc:
            if isinstance(exc, TaskCancelledError):
                run_lifecycle.cancel(exc.message)
            cp_cancel = _build_parent_checkpoint(
                parent_task.checkpoint_json,
                file_ids=[f.id for f in saved_files],
                verification=verification_result,
                blueprint=project_blueprint,
                batch_provenance=run_batch_provenance,
                file_provenance=staging.export_provenance(),
                incomplete_reason=exc.message,
                blueprint_validation=blueprint_validation,
                awaiting_approval=awaiting_approval_ids,
            )
            cp_cancel["lifecycle"] = run_lifecycle.to_checkpoint()
            await task_manager.update_status(
                db,
                parent_task,
                "cancelled" if isinstance(exc, TaskCancelledError) else "pending",
                error_message=exc.message,
                checkpoint_json=cp_cancel,
                event_message=exc.message,
            )
            return self._build_response(
                parent_task, subtasks, saved_files, verification_result, html_preview, exc.message
            )

        except AscenException as exc:
            run_lifecycle.transition_if_valid(_LCState.FAILED, error=exc.message)
            cp_fail = _build_parent_checkpoint(
                parent_task.checkpoint_json,
                file_ids=[f.id for f in saved_files],
                verification=verification_result,
                blueprint=project_blueprint,
                batch_provenance=run_batch_provenance,
                file_provenance=staging.export_provenance(),
                incomplete_reason=exc.message,
                blueprint_validation=blueprint_validation,
                awaiting_approval=awaiting_approval_ids,
            )
            cp_fail["lifecycle"] = run_lifecycle.to_checkpoint()
            await task_manager.update_status(
                db,
                parent_task,
                "failed",
                error_message=exc.message,
                checkpoint_json=cp_fail,
                event_message=exc.message,
            )
            return self._build_response(
                parent_task, subtasks, saved_files, verification_result, html_preview, exc.message
            )
        finally:
            run_lifecycle.release_execution_guard()

    async def verify_goal_bundle(
        self,
        db: Session,
        *,
        user_id: str,
        goal_task_id: str,
        allow_network: bool = False,
    ) -> dict[str, Any]:
        """Runs stack-aware static + isolated Docker verification on a saved project ZIP."""
        import tempfile
        import zipfile
        import io
        from pathlib import Path

        parent = task_manager.get_task(db, user_id, goal_task_id)
        file_ids = (parent.result_data or {}).get("file_ids") or []
        zip_rec = None
        if file_ids:
            zip_rec = (
                db.query(FileRecord)
                .filter(
                    FileRecord.id.in_(file_ids),
                    FileRecord.user_id == user_id,
                    FileRecord.mime_type == "application/zip",
                )
                .first()
            )
        if not zip_rec:
            raise NotFoundError("No generated project ZIP archive found for this task.")

        _, zip_bytes = self.tools.read_file(db, user_id=user_id, file_id=zip_rec.id)
        files = project_verifier.load_files_from_zip(zip_bytes)
        cleaned_goal = (parent.description or parent.title or "").strip()
        stack = detect_project_stack(cleaned_goal)
        saved_bp = (parent.checkpoint_json or {}).get("blueprint") or {}
        bp_req_files = [f["path"] for f in (saved_bp.get("required_files") or [])] or None
        bp_val = (parent.checkpoint_json or {}).get("blueprint_validation")

        # H2: Run the exact same complete verification pipeline as _verify_repair_and_package
        report, _blockers = await self._run_full_verification_checks(
            user_id=user_id,
            files=files,
            cleaned_goal=cleaned_goal,
            stack=stack,
            allow_network=allow_network,
            required_files=bp_req_files,
            blueprint_validation=bp_val,
        )

        # Persist latest verification result AND recomputed honest task status onto parent task (F4+F9, M5)
        res_data = dict(parent.result_data or {})
        prev_cp = dict(parent.checkpoint_json or {})
        has_bundle = bool(zip_rec) or bool(res_data.get("artifacts"))
        resolved_st = _resolve_honest_task_status(report, has_bundle=has_bundle)
        reverified_at = datetime.now(timezone.utc).isoformat()

        # Preserve original generation verification snapshot once for historical reference (never overwrite)
        original_verification = res_data.get("original_verification") or prev_cp.get("original_verification")
        if original_verification is None:
            prev_ver = res_data.get("verification") or prev_cp.get("verification")
            if isinstance(prev_ver, dict) and not prev_ver.get("reverified"):
                original_verification = dict(prev_ver)

        checks_list = list(report.get("checks") or [])
        passed_cnt = sum(1 for c in checks_list if c.get("passed"))
        total_cnt = len(checks_list)
        v_status_label = resolved_st["verification_status"] or report.get("overall_status") or "UNVERIFIED"
        verification_summary = (
            f"Re-verified project bundle: {v_status_label} ({passed_cnt}/{total_cnt} checks passed)."
        )
        if resolved_st["incomplete_reason"]:
            verification_summary += f" {resolved_st['incomplete_reason']}"

        report["reverified"] = True
        report["reverified_at"] = reverified_at
        report["report_generated_at"] = reverified_at
        report["verification_status"] = resolved_st["verification_status"]
        report["completion_status"] = resolved_st["completion_status"]
        report["fully_verified"] = resolved_st["fully_verified"]
        report["verification_summary"] = verification_summary
        if isinstance(original_verification, dict) and original_verification.get("report_generated_at"):
            report["original_report_generated_at"] = original_verification.get("report_generated_at")

        # Save/update a distinct refreshed verification report artifact WITHOUT modifying the original ZIP
        report_md = render_verification_report_markdown(report)
        report_bytes = report_md.encode("utf-8")
        base_slug = re.sub(r"\.zip$", "", zip_rec.original_name or "project", flags=re.IGNORECASE).strip() or "project"
        report_filename = f"{base_slug}_REVERIFICATION_REPORT.md"

        existing_report_id = res_data.get("latest_verification_report_file_id")
        if not existing_report_id:
            for a in (res_data.get("artifacts") or []):
                if isinstance(a, dict) and a.get("type") == "verification_report" and a.get("file_id"):
                    existing_report_id = a["file_id"]
                    break

        report_rec = None
        if existing_report_id and existing_report_id != zip_rec.id:
            report_rec = (
                db.query(FileRecord)
                .filter(
                    FileRecord.id == existing_report_id,
                    FileRecord.user_id == user_id,
                    FileRecord.mime_type == "text/markdown",
                )
                .first()
            )
        if report_rec is not None:
            report_path = resolve_user_storage_path(user_id, report_rec.stored_name)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_bytes(report_bytes)
            report_rec.original_name = report_filename
            report_rec.size_bytes = len(report_bytes)
            report_rec.extracted_text = report_md[:4000]
            db.commit()
            db.refresh(report_rec)
        else:
            stored_md = save_user_file(user_id, ".md", report_bytes)
            report_rec = FileRecord(
                user_id=user_id,
                original_name=report_filename,
                stored_name=stored_md,
                mime_type="text/markdown",
                size_bytes=len(report_bytes),
                category="generated",
                extracted_text=report_md[:4000],
            )
            db.add(report_rec)
            db.commit()
            db.refresh(report_rec)

        report_download_url = f"/api/v1/files/{report_rec.id}/download"
        report_artifact: dict[str, Any] = {
            "type": "verification_report",
            "is_reverification_report": True,
            "reverified": True,
            "reverified_at": reverified_at,
            "report_generated_at": reverified_at,
            "status": resolved_st["status"],
            "verification_status": resolved_st["verification_status"] or "UNVERIFIED",
            "completion_status": resolved_st["completion_status"],
            "summary": verification_summary,
            "filename": report_rec.original_name,
            "name": report_rec.original_name,
            "file_id": report_rec.id,
            "source_zip_file_id": zip_rec.id,
            "url": report_download_url,
            "download_url": report_download_url,
            "mime_type": "text/markdown",
            "size_bytes": report_rec.size_bytes,
        }

        updated_file_ids = list(file_ids)
        if report_rec.id not in updated_file_ids:
            updated_file_ids.append(report_rec.id)

        res_data["file_ids"] = updated_file_ids
        res_data["verification"] = report
        res_data["verification_level"] = resolved_st["verification_level"]
        res_data["verification_status"] = resolved_st["verification_status"]
        res_data["completion_status"] = resolved_st["completion_status"]
        res_data["fully_verified"] = resolved_st["fully_verified"]
        res_data["incomplete_reason"] = resolved_st["incomplete_reason"]
        res_data["reverified"] = True
        res_data["reverified_at"] = reverified_at
        res_data["report_generated_at"] = reverified_at
        res_data["verification_summary"] = verification_summary
        res_data["latest_verification_report_file_id"] = report_rec.id
        res_data["latest_verification_report_url"] = report_download_url
        if original_verification is not None:
            res_data["original_verification"] = original_verification

        updated_arts: list[dict[str, Any]] = []
        replaced_report_art = False
        for a in (res_data.get("artifacts") or []):
            if a.get("type") == "project_bundle":
                a = {
                    **a,
                    "verification": report,
                    "status": resolved_st["status"],
                    "verification_status": resolved_st["verification_status"],
                    "completion_status": resolved_st["completion_status"],
                    "reverified": True,
                    "reverified_at": reverified_at,
                    "report_generated_at": reverified_at,
                    "verification_summary": verification_summary,
                    "latest_verification_report_file_id": report_rec.id,
                    "latest_verification_report_url": report_download_url,
                }
            elif a.get("type") == "verification_report":
                if replaced_report_art:
                    continue
                a = report_artifact
                replaced_report_art = True
            updated_arts.append(a)
        if not replaced_report_art:
            updated_arts.append(report_artifact)
        res_data["artifacts"] = updated_arts

        updated_cp = _build_parent_checkpoint(
            prev_cp,
            file_ids=updated_file_ids,
            verification=report,
            incomplete_reason=resolved_st["incomplete_reason"],
        )
        updated_cp["reverified"] = True
        updated_cp["reverified_at"] = reverified_at
        updated_cp["report_generated_at"] = reverified_at
        updated_cp["verification_status"] = resolved_st["verification_status"]
        updated_cp["completion_status"] = resolved_st["completion_status"]
        updated_cp["verification_summary"] = verification_summary
        updated_cp["latest_verification_report_file_id"] = report_rec.id
        updated_cp["latest_verification_report_url"] = report_download_url
        if original_verification is not None:
            updated_cp["original_verification"] = original_verification

        await task_manager.update_status(
            db,
            parent,
            resolved_st["status"],
            progress=100 if resolved_st["status"] in ("completed", "completed_unverified") else (parent.progress or 95),
            result_data=res_data,
            checkpoint_json=updated_cp,
            error_message=resolved_st["incomplete_reason"] if resolved_st["status"] in ("failed", "needs_review") else None,
            event_message=verification_summary,
        )
        return {
            "goal_task_id": parent.id,
            "file_id": zip_rec.id,
            "status": resolved_st["status"],
            "verification_status": resolved_st["verification_status"],
            "completion_status": resolved_st["completion_status"],
            "fully_verified": resolved_st["fully_verified"],
            "reverified": True,
            "reverified_at": reverified_at,
            "report_generated_at": reverified_at,
            "verification_summary": verification_summary,
            "latest_verification_report": report_artifact,
            "verification": report,
        }

    async def resume_goal(
        self,
        db: Session,
        *,
        user_id: str,
        goal_task_id: str,
    ) -> AgentGoalResponse:
        """Resumes a failed or cancelled goal from its last completed checkpoint.

        Completed subtasks and their saved outputs/files are preserved and NOT re-executed.
        """
        parent = task_manager.get_task(db, user_id, goal_task_id)
        subtasks = (
            db.query(Task)
            .filter(Task.parent_task_id == parent.id, Task.user_id == user_id)
            .order_by(Task.created_at.asc())
            .all()
        )
        if not subtasks:
            return await self.run_goal(
                db,
                user_id=user_id,
                goal=parent.description,
                conversation_id=parent.conversation_id,
            )

        completed_outputs: dict[str, str] = {}
        pending_subtasks: list[Task] = []
        for s in subtasks:
            if s.status == "completed" and s.result_text is not None:
                completed_outputs[s.id] = s.result_text
            elif not (s.requires_approval and not s.approved):
                s.status = "pending"
                s.error_message = None
                pending_subtasks.append(s)
        db.commit()

        if not pending_subtasks:
            return self.get_goal_status(db, user_id=user_id, goal_task_id=parent.id)

        # Stage 5.2 / 5.3: Restore lifecycle checkpoint honestly & acquire full-lifecycle guard
        from app.agent.project_lifecycle import (
            LifecycleCorruptionError as _LCCorrupt,
            LifecycleState as _LCState,
            ProjectLifecycleOrchestrator as _PCO,
        )

        checkpoint_corrupted = False
        raw_lc_cp = (parent.checkpoint_json or {}).get("lifecycle")
        if raw_lc_cp is not None:
            try:
                resume_lifecycle = _PCO.from_checkpoint(raw_lc_cp)
            except _LCCorrupt:
                checkpoint_corrupted = True
                resume_lifecycle = _PCO(lifecycle_id=f"lc_{parent.id}", goal=(parent.description or ""))
                resume_lifecycle.failure_summaries.append("Saved lifecycle checkpoint was corrupted; restarting lifecycle tracking honestly.")
        else:
            resume_lifecycle = _PCO(lifecycle_id=f"lc_{parent.id}", goal=(parent.description or ""))
        resume_lifecycle.acquire_execution_guard()
        try:
            return await self._resume_goal_body(
                db,
                user_id=user_id,
                parent=parent,
                subtasks=subtasks,
                completed_outputs=completed_outputs,
                pending_subtasks=pending_subtasks,
                resume_lifecycle=resume_lifecycle,
                checkpoint_corrupted=checkpoint_corrupted,
            )
        finally:
            resume_lifecycle.release_execution_guard()

    async def _resume_goal_body(
        self,
        db: Session,
        *,
        user_id: str,
        parent: Task,
        subtasks: list[Task],
        completed_outputs: dict[str, str],
        pending_subtasks: list[Task],
        resume_lifecycle: Any,
        checkpoint_corrupted: bool,
    ) -> AgentGoalResponse:
        await task_manager.update_status(
            db,
            parent,
            "running",
            progress=max(parent.progress or 10, 15),
            error_message=None,
            event_message=f"Resuming from checkpoint ({len(completed_outputs)} step(s) preserved, {len(pending_subtasks)} remaining).",
        )

        cleaned_goal = (parent.description or "").strip()
        task_to_key = {s.id: str((s.context_json or {}).get("key") or s.id[:8]) for s in subtasks}
        saved_files: list[FileRecord] = []
        existing_file_ids = (parent.result_data or {}).get("file_ids") or []
        if existing_file_ids:
            saved_files = (
                db.query(FileRecord)
                .filter(FileRecord.id.in_(existing_file_ids), FileRecord.user_id == user_id)
                .all()
            )
        bundle_artifacts: list[dict[str, Any]] = list((parent.result_data or {}).get("artifacts") or [])
        verification_result: Optional[dict[str, Any]] = (parent.result_data or {}).get("verification")
        db_lock = asyncio.Lock()

        orig_deps = {s.id: list(s.dependencies or []) for s in pending_subtasks}
        resume_staging = SafeFileStaging()
        resume_plan = [
            {"task_id": s.id, "key": task_to_key[s.id], "title": s.title, "depends_on": s.dependencies or []}
            for s in subtasks
        ]
        resume_completed_keys = [
            task_to_key[s.id] for s in subtasks if s.id in completed_outputs
        ]
        # Pre-populate staging with any completed file-producing outputs (preserving ownership,
        # excluding truncated sections) and restore saved blueprint from checkpoints.
        stack_resume = detect_project_stack(cleaned_goal)
        resume_blueprint: dict[str, Any] = dict((parent.checkpoint_json or {}).get("blueprint") or {})
        resume_batch_provenance: list[dict[str, Any]] = _merge_batch_provenance_lists(
            (parent.checkpoint_json or {}).get("batch_provenance")
        )
        resume_staging.restore_provenance((parent.checkpoint_json or {}).get("file_provenance"))
        resume_truncated: list[str] = []
        for s in subtasks:
            scp = s.checkpoint_json or {}
            if not resume_blueprint.get("required_files") and isinstance(scp.get("blueprint"), dict):
                resume_blueprint = dict(scp["blueprint"])
            if isinstance(scp.get("batch_provenance"), list):
                resume_batch_provenance = _merge_batch_provenance_lists(
                    resume_batch_provenance, scp["batch_provenance"]
                )
            if isinstance(scp.get("file_provenance"), dict):
                resume_staging.restore_provenance(scp["file_provenance"])
            for tf in scp.get("truncated_files") or []:
                if isinstance(tf, str) and tf not in resume_truncated:
                    resume_truncated.append(tf)
        for cid, ctext in completed_outputs.items():
            parsed_c = parse_multi_file_output_detailed(ctext, strip_root_prefix=stack_resume["slug"])
            if parsed_c.complete_files:
                # F1: Never re-stage rejected stub/placeholder/empty files from raw completed_outputs
                c_quality = validate_batch_output_quality(
                    parsed_c.complete_files,
                    expected_targets=None,
                    truncated_files=parsed_c.truncated_files,
                )
                if c_quality["valid_files"]:
                    resume_staging.stage_and_merge(
                        task_id=cid,
                        candidate_files=c_quality["valid_files"],
                        allow_overwrite_other_task=False,
                    )
            for tf in parsed_c.truncated_files:
                if tf not in resume_staging.files and tf not in resume_truncated:
                    resume_truncated.append(tf)
        # Clear truncated markers for files that already exist cleanly in staging
        resume_truncated = [tf for tf in resume_truncated if tf not in resume_staging.files]

        async def _resume_runner(task_obj: Task, dep_context: dict[str, str]) -> tuple[str, dict[str, Any]]:
            nonlocal verification_result, resume_blueprint, resume_batch_provenance
            merged_ctx = dict(dep_context)
            for dep_id in orig_deps.get(task_obj.id, []):
                if dep_id in completed_outputs and dep_id not in merged_ctx:
                    merged_ctx[dep_id] = completed_outputs[dep_id]

            tool_name = (task_obj.context_json or {}).get("tool")
            step_key = task_to_key.get(task_obj.id, "")

            if tool_name == "save_verify_project":
                summary_line, meta, report, zip_rec, bundle_art, _blockers = (
                    await self._verify_repair_and_package(
                        db,
                        db_lock=db_lock,
                        user_id=user_id,
                        task_obj=task_obj,
                        parent_task=parent,
                        cleaned_goal=cleaned_goal,
                        stack=stack_resume,
                        staging=resume_staging,
                        dep_context=merged_ctx,
                        blueprint=resume_blueprint,
                        plan_snapshot=resume_plan,
                        completed_keys=resume_completed_keys,
                        truncated_files=resume_truncated,
                        blueprint_validation=(parent.checkpoint_json or {}).get("blueprint_validation"),
                        source_provenance={
                            "batch_provenance": list(resume_batch_provenance),
                            "file_provenance": resume_staging.export_provenance(),
                        },
                        lifecycle=resume_lifecycle,
                    )
                )
                async with db_lock:
                    if isinstance(meta.get("batch_provenance"), list):
                        resume_batch_provenance = _merge_batch_provenance_lists(
                            resume_batch_provenance, meta["batch_provenance"]
                        )
                    if zip_rec is not None:
                        saved_files.append(zip_rec)
                        bundle_artifacts.append(bundle_art)
                    verification_result = report
                return summary_line, meta

            ctx_parts = [v for v in merged_ctx.values() if v]
            prompt_text = (
                ("[Context from completed checkpoint steps]\n" + "\n\n".join(ctx_parts) + f"\n\n[Current step]\n{task_obj.description}")
                if ctx_parts
                else task_obj.description
            )
            cap = task_obj.task_type if task_obj.task_type in ("chat", "reasoning", "code", "vision") else "chat"
            token_budget = _compute_step_token_budget(step_key, cap)
            expect_files = step_key in ("build_backend", "build_frontend", "build_project", "build_docs")
            remaining = [k for k in task_to_key.values() if k not in resume_completed_keys and k != step_key]
            if step_key in ("build_backend", "build_frontend", "build_project"):
                combined_out, step_meta, resolved_bp = await self._run_batched_file_step(
                    db,
                    db_lock=db_lock,
                    user_id=user_id,
                    task_obj=task_obj,
                    parent_task=parent,
                    cleaned_goal=cleaned_goal,
                    step_key=step_key,
                    dep_context=merged_ctx,
                    cap=cap,
                    token_budget=token_budget,
                    staging=resume_staging,
                    blueprint=resume_blueprint,
                    plan_snapshot=resume_plan,
                    completed_keys=resume_completed_keys,
                    remaining_keys=remaining,
                    initial_truncated=resume_truncated,
                    initial_batch_provenance=list(resume_batch_provenance),
                )
                async with db_lock:
                    if step_meta.get("batch_provenance"):
                        resume_batch_provenance = _merge_batch_provenance_lists(
                            resume_batch_provenance, step_meta["batch_provenance"]
                        )
                    if resolved_bp.get("required_files") and not resume_blueprint.get("required_files"):
                        resume_blueprint = resolved_bp
                    completed_outputs[task_obj.id] = combined_out
                    db.commit()
                return combined_out, {**step_meta, "resumed": True}
            if step_key == "plan_project":
                resp, bp_out, bp_val_out, _reqs_out = await self._run_plan_project_step(
                    db,
                    db_lock=db_lock,
                    user_id=user_id,
                    task_obj=task_obj,
                    parent_task=parent,
                    cleaned_goal=cleaned_goal,
                    prompt_text=prompt_text,
                    cap=cap,
                    token_budget=token_budget,
                    staging=resume_staging,
                    plan_snapshot=resume_plan,
                    completed_keys=resume_completed_keys,
                    remaining_keys=remaining,
                )
                async with db_lock:
                    resume_blueprint = bp_out
                    parent_cp = dict(parent.checkpoint_json or {})
                    if bp_out.get("required_files"):
                        parent_cp["blueprint"] = bp_out
                    if bp_val_out is not None:
                        parent_cp["blueprint_validation"] = bp_val_out
                    parent.checkpoint_json = parent_cp
                    completed_outputs[task_obj.id] = resp.content
                    if step_key not in resume_completed_keys:
                        resume_completed_keys.append(step_key)
                    db.commit()
                return resp.content, {"resumed": True}
            resp = await self.failover.execute_step_with_failover(
                db=db,
                task_obj=task_obj,
                parent_task=parent,
                user_id=user_id,
                capability=cap,
                system_prompt=AGENT_SYSTEM_PROMPT,
                user_prompt=prompt_text,
                original_request=cleaned_goal,
                plan_steps=resume_plan,
                completed_subtasks=list(resume_completed_keys),
                remaining_work=remaining,
                staging=resume_staging,
                max_tokens=token_budget,
                output_validator=(lambda txt: default_output_validator(txt, expect_files=expect_files)),
            )
            async with db_lock:
                completed_outputs[task_obj.id] = resp.content
                if step_key not in resume_completed_keys:
                    resume_completed_keys.append(step_key)
                if expect_files:
                    self._stage_non_batched_file_output(
                        task_obj=task_obj,
                        staging=resume_staging,
                        response=resp,
                        step_key=step_key,
                        strip_root_prefix=stack_resume["slug"],
                    )
                db.commit()
            return resp.content, {"resumed": True}

        # Execute remaining pending subtasks (already-completed dependencies are preserved in orig_deps)
        try:
            for s in pending_subtasks:
                s.dependencies = [d for d in orig_deps[s.id] if d not in completed_outputs]
            outputs = await task_executor.execute_dag(
                db=db,
                tasks=pending_subtasks,
                runner=_resume_runner,
                parent_task=parent,
            )
        except TaskCancelledError as exc:
            resume_lifecycle.cancel(exc.message)
            cp_c = _build_parent_checkpoint(
                parent.checkpoint_json,
                file_ids=[f.id for f in saved_files],
                verification=verification_result,
                blueprint=resume_blueprint,
                batch_provenance=resume_batch_provenance,
                file_provenance=resume_staging.export_provenance(),
                incomplete_reason=exc.message,
            )
            cp_c["lifecycle"] = resume_lifecycle.to_checkpoint()
            await task_manager.update_status(
                db,
                parent,
                "cancelled",
                error_message=exc.message,
                checkpoint_json=cp_c,
                event_message=exc.message,
            )
            return self._build_response(parent, subtasks, saved_files, verification_result, None, exc.message, artifacts=bundle_artifacts)
        finally:
            for s in pending_subtasks:
                s.dependencies = orig_deps[s.id]
            db.commit()

        err_texts = [v for k, v in outputs.items() if k.startswith("__err__:")]
        resume_blockers = list((verification_result or {}).get("completion_blockers") or [])
        if err_texts or (verification_result and (not verification_result.get("passed") or resume_blockers)):
            err_msg = (
                err_texts[0]
                if err_texts
                else ("; ".join(resume_blockers[:5]) or "Output verification did not pass.")
            )
            fail_v_st = (verification_result or {}).get("verification_status") or (verification_result or {}).get("overall_status")
            fail_task_status = (
                "needs_review"
                if (not err_texts and fail_v_st == "NEEDS_REVIEW")
                else "failed"
            )
            await task_manager.update_status(
                db,
                parent,
                fail_task_status,
                error_message=err_msg,
                result_data={
                    "file_ids": [f.id for f in saved_files],
                    "verification": verification_result,
                    "verification_level": (verification_result or {}).get("overall_status"),
                    "verification_status": fail_v_st,
                    "completion_status": fail_task_status,
                    "fully_verified": False,
                    "incomplete_reason": err_msg,
                    "artifacts": bundle_artifacts,
                },
                checkpoint_json=_build_parent_checkpoint(
                    parent.checkpoint_json,
                    file_ids=[f.id for f in saved_files],
                    verification=verification_result,
                    blueprint=resume_blueprint,
                    batch_provenance=resume_batch_provenance,
                    file_provenance=resume_staging.export_provenance(),
                    incomplete_reason=err_msg,
                    completion_blockers=resume_blockers,
                ),
                event_message=err_msg,
            )
            return self._build_response(parent, subtasks, saved_files, verification_result, None, f"Resume failed: {err_msg}", artifacts=bundle_artifacts)

        resolved_res = _resolve_honest_task_status(
            verification_result,
            has_bundle=bool(bundle_artifacts),
        )
        res_task_status = resolved_res["status"]
        if checkpoint_corrupted and res_task_status == "completed":
            res_task_status = "needs_review"
            resolved_res["fully_verified"] = False
            resolved_res["incomplete_reason"] = "Lifecycle checkpoint was corrupted prior to resume; review required."
        summary = (
            f"Resumed and completed goal ({len(completed_outputs)} step(s) preserved from checkpoint)."
            if res_task_status == "completed"
            else f"Resumed goal ({len(completed_outputs)} step(s) preserved from checkpoint); verification status is {resolved_res['verification_status']}."
        )
        await task_manager.update_status(
            db,
            parent,
            res_task_status,
            progress=100,
            result_text=summary,
            result_data={
                "file_ids": [f.id for f in saved_files],
                "verification": verification_result,
                "verification_level": resolved_res["verification_level"],
                "verification_status": resolved_res["verification_status"],
                "completion_status": res_task_status,
                "fully_verified": resolved_res["fully_verified"],
                "incomplete_reason": resolved_res["incomplete_reason"],
                "checkpoint_corrupted": checkpoint_corrupted,
                "artifacts": bundle_artifacts,
            },
            checkpoint_json=_build_parent_checkpoint(
                parent.checkpoint_json,
                file_ids=[f.id for f in saved_files],
                verification=verification_result,
                blueprint=resume_blueprint,
                batch_provenance=resume_batch_provenance,
                file_provenance=resume_staging.export_provenance(),
                incomplete_reason=resolved_res["incomplete_reason"],
            ) | {"lifecycle": resume_lifecycle.to_checkpoint()},
            event_message=summary,
        )
        return self._build_response(parent, subtasks, saved_files, verification_result, None, summary, artifacts=bundle_artifacts)

    def get_goal_status(self, db: Session, *, user_id: str, goal_task_id: str) -> AgentGoalResponse:
        parent = task_manager.get_task(db, user_id, goal_task_id)
        subtasks = (
            db.query(Task)
            .filter(Task.parent_task_id == parent.id, Task.user_id == user_id)
            .order_by(Task.created_at.asc())
            .all()
        )
        file_ids = (parent.result_data or {}).get("file_ids") or []
        files: list[FileRecord] = []
        if file_ids:
            files = (
                db.query(FileRecord)
                .filter(FileRecord.id.in_(file_ids), FileRecord.user_id == user_id)
                .all()
            )
        verification = (parent.result_data or {}).get("verification")
        html_preview = None
        for f in files:
            if f.original_name.endswith(".html"):
                try:
                    _, raw = self.tools.read_file(db, user_id=user_id, file_id=f.id)
                    html_preview = self._to_preview(
                        db, user_id=user_id, html_body=raw.decode("utf-8", errors="replace"), files=files, title=f.original_name
                    )
                    break
                except NotFoundError:
                    pass
        return self._build_response(
            parent, subtasks, files, verification, html_preview, parent.result_text or parent.error_message or ""
        )

    def _inline_preview_assets(
        self,
        db: Session,
        *,
        user_id: str,
        html_body: str,
        files: list[FileRecord],
    ) -> str:
        """Replaces relative generated image filenames with safe data URIs for srcDoc preview."""
        result = html_body
        for f in files:
            if not f.mime_type.startswith("image/"):
                continue
            if f.original_name not in result:
                continue
            try:
                _, img_bytes = self.tools.read_file(db, user_id=user_id, file_id=f.id)
                b64 = base64.b64encode(img_bytes).decode("ascii")
                result = result.replace(f.original_name, f"data:{f.mime_type};base64,{b64}")
            except Exception:
                continue
        return result

    def _to_preview(
        self,
        db: Session,
        *,
        user_id: str,
        html_body: str,
        files: list[FileRecord],
        title: str = "Portfolio Preview",
    ) -> str:
        inlined = self._inline_preview_assets(db, user_id=user_id, html_body=html_body, files=files)
        return rendering_service.build_preview_document(inlined, title=title)

    def _build_response(
        self,
        parent: Task,
        subtasks: list[Task],
        files: list[FileRecord],
        verification: Optional[dict[str, Any]],
        html_preview: Optional[str],
        summary: str,
        artifacts: Optional[list[dict[str, Any]]] = None,
    ) -> AgentGoalResponse:
        step_summaries = [
            AgentGoalStepSummary(
                task_id=s.id,
                key=str((s.context_json or {}).get("key") or s.id[:8]),
                title=s.title,
                task_type=s.task_type,
                tool=(s.context_json or {}).get("tool"),
                status=s.status,
                depends_on=s.dependencies or [],
                requires_approval=s.requires_approval,
                approved=s.approved,
                error_message=s.error_message,
                checkpoint=s.checkpoint_json or {},
            )
            for s in subtasks
        ]
        return AgentGoalResponse(
            goal_task_id=parent.id,
            goal=parent.description,
            status=parent.status,
            summary=summary,
            steps=step_summaries,
            files=[_to_file_artifact(f) for f in files],
            verification=verification,
            html_preview=html_preview,
            artifacts=artifacts if artifacts is not None else ((parent.result_data or {}).get("artifacts") or []),
            requires_approval_steps=[s.id for s in subtasks if s.requires_approval and not s.approved],
        )


autonomous_agent = AutonomousAgentEngine()
