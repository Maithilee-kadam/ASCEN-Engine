"""Stage 4.5: Unified End-to-End Project Lifecycle Orchestrator.

Coordinates existing ASCEN Engine project generation, output-integrity validation,
Stage 4.1 runtime verification, Stage 4.2 API runtime verification, Stage 4.3
multi-service & database verification, Stage 4.4 failure diagnosis & automatic repair,
requirement traceability, completion gate, and safe packaging through one explicit,
resumable, secret-free state machine.

Design invariants:
- Never duplicates generation, verification, or repair engines.
- Never modifies live database schema (persists inside existing Task.checkpoint_json).
- Never stores API keys, credentials, raw env vars, or secrets in lifecycle state.
- Never weakens Stage 4.1–4.4 completion-gate or Docker security requirements.
- Never marks a lifecycle COMPLETED merely because file generation or packaging succeeded.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional, Protocol

from app.sandbox.docker_runner import redact_secrets


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _redact(text: Optional[str], limit: int = 400) -> Optional[str]:
    if not text:
        return None
    return redact_secrets(str(text))[:limit]


class LifecycleState(str, enum.Enum):
    CREATED = "CREATED"
    REQUIREMENTS_EXTRACTED = "REQUIREMENTS_EXTRACTED"
    PLANNED = "PLANNED"
    GENERATING = "GENERATING"
    GENERATION_COMPLETED = "GENERATION_COMPLETED"
    STATIC_VALIDATION = "STATIC_VALIDATION"
    BUILD_VERIFICATION = "BUILD_VERIFICATION"
    RUNTIME_VERIFICATION = "RUNTIME_VERIFICATION"
    API_VERIFICATION = "API_VERIFICATION"
    MULTI_SERVICE_VERIFICATION = "MULTI_SERVICE_VERIFICATION"
    FAILURE_DIAGNOSIS = "FAILURE_DIAGNOSIS"
    REPAIRING = "REPAIRING"
    RE_VERIFICATION = "RE_VERIFICATION"
    COMPLETION_GATE = "COMPLETION_GATE"
    PACKAGING = "PACKAGING"
    COMPLETED = "COMPLETED"
    COMPLETED_UNVERIFIED = "COMPLETED_UNVERIFIED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_STATES: frozenset[LifecycleState] = frozenset({
    LifecycleState.COMPLETED,
    LifecycleState.COMPLETED_UNVERIFIED,
    LifecycleState.NEEDS_REVIEW,
    LifecycleState.FAILED,
    LifecycleState.CANCELLED,
})

VALID_TRANSITIONS: dict[LifecycleState, frozenset[LifecycleState]] = {
    LifecycleState.CREATED: frozenset({
        LifecycleState.REQUIREMENTS_EXTRACTED,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.REQUIREMENTS_EXTRACTED: frozenset({
        LifecycleState.PLANNED,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.PLANNED: frozenset({
        LifecycleState.GENERATING,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.GENERATING: frozenset({
        LifecycleState.GENERATION_COMPLETED,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.GENERATION_COMPLETED: frozenset({
        LifecycleState.STATIC_VALIDATION,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.STATIC_VALIDATION: frozenset({
        LifecycleState.BUILD_VERIFICATION,
        LifecycleState.RUNTIME_VERIFICATION,
        LifecycleState.API_VERIFICATION,
        LifecycleState.MULTI_SERVICE_VERIFICATION,
        LifecycleState.FAILURE_DIAGNOSIS,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.BUILD_VERIFICATION: frozenset({
        LifecycleState.RUNTIME_VERIFICATION,
        LifecycleState.API_VERIFICATION,
        LifecycleState.MULTI_SERVICE_VERIFICATION,
        LifecycleState.FAILURE_DIAGNOSIS,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.RUNTIME_VERIFICATION: frozenset({
        LifecycleState.API_VERIFICATION,
        LifecycleState.MULTI_SERVICE_VERIFICATION,
        LifecycleState.FAILURE_DIAGNOSIS,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.API_VERIFICATION: frozenset({
        LifecycleState.MULTI_SERVICE_VERIFICATION,
        LifecycleState.FAILURE_DIAGNOSIS,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.MULTI_SERVICE_VERIFICATION: frozenset({
        LifecycleState.FAILURE_DIAGNOSIS,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.FAILURE_DIAGNOSIS: frozenset({
        LifecycleState.REPAIRING,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.NEEDS_REVIEW,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.REPAIRING: frozenset({
        LifecycleState.RE_VERIFICATION,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.NEEDS_REVIEW,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.RE_VERIFICATION: frozenset({
        LifecycleState.FAILURE_DIAGNOSIS,
        LifecycleState.COMPLETION_GATE,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.COMPLETION_GATE: frozenset({
        LifecycleState.PACKAGING,
        LifecycleState.NEEDS_REVIEW,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.PACKAGING: frozenset({
        LifecycleState.COMPLETED,
        LifecycleState.COMPLETED_UNVERIFIED,
        LifecycleState.NEEDS_REVIEW,
        LifecycleState.FAILED,
        LifecycleState.CANCELLED,
    }),
    LifecycleState.COMPLETED: frozenset(),
    LifecycleState.COMPLETED_UNVERIFIED: frozenset(),
    LifecycleState.NEEDS_REVIEW: frozenset(),
    LifecycleState.FAILED: frozenset(),
    LifecycleState.CANCELLED: frozenset(),
}

_ACTIVE_LIFECYCLE_LOCKS: dict[str, asyncio.Lock] = {}
_ACTIVE_LIFECYCLE_IDS: set[str] = set()
_DEFAULT_LOCK_DIR: Optional[Path] = None
_DEFAULT_LOCK_TTL_SECONDS: float = 3600.0


class LifecycleLockBackend(Protocol):
    """Pluggable lock backend interface (file-based cross-process now; Redis/DB compatible later)."""

    def acquire(self, lifecycle_id: str) -> str: ...
    def release(self, lifecycle_id: str, owner_token: str) -> None: ...


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class FileLifecycleLock:
    """Atomic cross-process lifecycle lock using O_CREAT | O_EXCL lockfiles.

    Provides genuine mutual exclusion across multiple worker processes sharing
    a filesystem directory without requiring Redis or database schema changes.
    Includes PID-liveness and TTL stale-lock recovery plus owner-token release.
    Note: for multi-host distributed deployments, plug in a Redis/DB backend
    implementing ``LifecycleLockBackend``.
    """

    def __init__(self, lock_dir: Path, *, ttl_seconds: float = _DEFAULT_LOCK_TTL_SECONDS) -> None:
        self.lock_dir = Path(lock_dir)
        self.ttl_seconds = max(1.0, float(ttl_seconds))

    def _lock_path(self, lifecycle_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(lifecycle_id or "lc"))[:96]
        return self.lock_dir / f"{safe}.lifecycle.lock"

    def _try_reclaim_stale(self, path: Path) -> bool:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            pid = int(raw.get("pid") or 0)
            acquired_at = float(raw.get("acquired_at") or 0.0)
            age = time.time() - acquired_at
            stale_ttl = age > self.ttl_seconds
            dead_pid = (pid > 0) and (pid != os.getpid()) and (not _is_pid_alive(pid))
            if stale_ttl or dead_pid:
                path.unlink(missing_ok=True)
                return True
        except (OSError, ValueError, TypeError):
            try:
                if time.time() - path.stat().st_mtime > self.ttl_seconds:
                    path.unlink(missing_ok=True)
                    return True
            except OSError:
                return True
        return False

    def acquire(self, lifecycle_id: str) -> str:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        path = self._lock_path(lifecycle_id)
        token = uuid.uuid4().hex
        payload = json.dumps({
            "lifecycle_id": lifecycle_id,
            "owner_token": token,
            "pid": os.getpid(),
            "acquired_at": time.time(),
        }).encode("utf-8")
        for attempt in range(2):
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                return token
            except FileExistsError:
                if attempt == 0 and self._try_reclaim_stale(path):
                    continue
                raise LifecycleConcurrencyError(
                    f"Lifecycle '{lifecycle_id}' is already executing in another worker."
                )
        raise LifecycleConcurrencyError(f"Lifecycle '{lifecycle_id}' lock contention.")

    def release(self, lifecycle_id: str, owner_token: str) -> None:
        path = self._lock_path(lifecycle_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("owner_token") == owner_token:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            pass


def set_default_lock_dir(lock_dir: Optional[Path]) -> None:
    """Configures a default cross-process lock directory for all lifecycle orchestrators."""
    global _DEFAULT_LOCK_DIR
    _DEFAULT_LOCK_DIR = Path(lock_dir) if lock_dir is not None else None


def clear_default_lock_dir() -> None:
    """Resets default cross-process lock directory to process-local mode."""
    global _DEFAULT_LOCK_DIR
    _DEFAULT_LOCK_DIR = None


class LifecycleTransitionError(ValueError):
    """Raised on an invalid lifecycle state transition."""


class LifecycleCorruptionError(ValueError):
    """Raised when a persisted lifecycle checkpoint is incomplete or corrupted."""


class LifecycleConcurrencyError(RuntimeError):
    """Raised when attempting concurrent execution of the same lifecycle ID."""


@dataclass
class StageResult:
    """Consistent structured input/output contract for every lifecycle stage."""

    stage_name: str
    status: str  # PASSED | FAILED | NOT EXECUTED | NOT APPLICABLE | NOT VERIFIABLE | CANCELLED
    input_summary: dict[str, Any] = field(default_factory=dict)
    output_summary: dict[str, Any] = field(default_factory=dict)
    started_at: str = field(default_factory=_utc_iso)
    completed_at: str = field(default_factory=_utc_iso)
    duration_ms: int = 0
    retryable: bool = False
    error_summary: Optional[str] = None
    artifacts: list[str] = field(default_factory=list)
    verification_evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_name": self.stage_name,
            "status": self.status,
            "input_summary": dict(self.input_summary),
            "output_summary": dict(self.output_summary),
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_ms": int(self.duration_ms),
            "retryable": bool(self.retryable),
            "error_summary": _redact(self.error_summary),
            "artifacts": list(self.artifacts)[:50],
            "verification_evidence": dict(self.verification_evidence),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StageResult":
        if not isinstance(data, dict) or not data.get("stage_name") or not data.get("status"):
            raise LifecycleCorruptionError("Malformed stage result entry in lifecycle checkpoint.")
        return cls(
            stage_name=str(data["stage_name"]),
            status=str(data["status"]),
            input_summary=dict(data.get("input_summary") or {}),
            output_summary=dict(data.get("output_summary") or {}),
            started_at=str(data.get("started_at") or _utc_iso()),
            completed_at=str(data.get("completed_at") or _utc_iso()),
            duration_ms=int(data.get("duration_ms") or 0),
            retryable=bool(data.get("retryable", False)),
            error_summary=_redact(data.get("error_summary")),
            artifacts=list(data.get("artifacts") or []),
            verification_evidence=dict(data.get("verification_evidence") or {}),
        )


_TEMP_OR_SENSITIVE_PATTERNS = (
    re.compile(r"(?:^|/)\.env(?:\.|$)", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:__pycache__|\.pytest_cache|\.ascen_cache|\.git|node_modules)(?:/|$)", re.IGNORECASE),
    re.compile(r"(?:^|/)ascen-spring-(?:runtime|api)\.log$", re.IGNORECASE),
    re.compile(r"\.(?:tmp|pyc|pyo|swp|key|pem)$", re.IGNORECASE),
    re.compile(r"(?:^|/)ascen_engine\.db$", re.IGNORECASE),
)
_ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})


# ─────────────────────────────────────────────────────────────────────────────
# Stage 5.9 — Unified Verification Evidence Contract & Consistency Helpers
# ─────────────────────────────────────────────────────────────────────────────

def compute_files_fingerprint(files: dict[str, str], paths: Optional[list[str]] = None) -> str:
    """Computes a deterministic SHA-256 fingerprint over relevant project files."""
    h = hashlib.sha256()
    keys = sorted(paths) if paths is not None else sorted(files.keys())
    for k in keys:
        norm = str(k or "").replace("\\", "/")
        if norm in files:
            h.update(norm.encode("utf-8", errors="ignore"))
            h.update(b"\x00")
            h.update((files[norm] or "").encode("utf-8", errors="ignore"))
            h.update(b"\x01")
    return h.hexdigest()[:24]


@dataclass
class VerificationEvidence:
    """Consistent Stage 5.9 evidence record across all verification stages."""

    stage_name: str
    status: str
    required: bool
    executed_at: str = field(default_factory=_utc_iso)
    relevant_files: list[str] = field(default_factory=list)
    input_fingerprint: str = ""
    output_fingerprint: str = ""
    verification_result: str = "NOT EXECUTED"
    diagnostic_summary: Optional[str] = None
    execution_mode: str = "not_executed"  # real | mocked | not_executed
    invalidation_reason: Optional[str] = None
    stale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_name": self.stage_name,
            "status": self.status,
            "required": bool(self.required),
            "executed_at": self.executed_at,
            "relevant_files": list(self.relevant_files)[:30],
            "input_fingerprint": self.input_fingerprint,
            "output_fingerprint": self.output_fingerprint,
            "verification_result": self.verification_result,
            "diagnostic_summary": _redact(self.diagnostic_summary),
            "execution_mode": self.execution_mode,
            "invalidation_reason": _redact(self.invalidation_reason),
            "stale": bool(self.stale),
        }


def build_verification_evidence_records(
    report: dict[str, Any],
    files: dict[str, str],
    *,
    execution_mode: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Builds unified evidence records for every stage in a verification report."""
    stages = report.get("stages") or {}
    sandbox_ok = bool(report.get("sandbox_available"))
    in_fp = compute_files_fingerprint(files)
    all_paths = sorted(files.keys())[:30]
    req_map = {
        "static": True,
        "build": bool(stages.get("build") not in ("NOT APPLICABLE", None)),
        "runtime": bool(report.get("runtime_required")),
        "api_runtime": bool(report.get("api_runtime_required")),
        "multi_service": bool(report.get("multi_service_required")),
        "browser_e2e": bool(report.get("browser_e2e_required")),
        "integration": bool(report.get("integration_required")),
    }
    records: list[dict[str, Any]] = []
    for stage_name, st_val in stages.items():
        if st_val == "NOT APPLICABLE":
            continue
        is_exec_stage = stage_name in ("build", "tests", "runtime", "api_runtime", "multi_service", "browser_e2e", "integration")
        if st_val == "NOT EXECUTED":
            mode = "not_executed"
        elif execution_mode in ("real", "mocked", "not_executed"):
            mode = execution_mode
        elif is_exec_stage:
            mode = "real" if sandbox_ok else "mocked"
        else:
            mode = "real"
        out_fp = hashlib.sha256(f"{stage_name}|{st_val}|{in_fp}".encode("utf-8")).hexdigest()[:16]
        records.append(VerificationEvidence(
            stage_name=stage_name,
            status=str(st_val),
            required=bool(req_map.get(stage_name, False)),
            relevant_files=all_paths,
            input_fingerprint=in_fp,
            output_fingerprint=out_fp,
            verification_result=str(st_val),
            diagnostic_summary=None if st_val == "PASSED" else str(report.get("label") or st_val),
            execution_mode=mode,
        ).to_dict())
    return records


def detect_stale_evidence(
    evidence_records: list[dict[str, Any]],
    current_files: dict[str, str],
) -> list[dict[str, Any]]:
    """Checks recorded input fingerprints against current files and flags stale evidence."""
    updated: list[dict[str, Any]] = []
    for rec in evidence_records:
        if not isinstance(rec, dict):
            continue
        copy = dict(rec)
        rel = rec.get("relevant_files")
        cur_fp = compute_files_fingerprint(current_files, rel if isinstance(rel, list) and rel else None)
        old_fp = str(rec.get("input_fingerprint") or "")
        if old_fp and cur_fp != old_fp:
            copy["stale"] = True
            copy["invalidation_reason"] = "Relevant project files changed since evidence was recorded."
        updated.append(copy)
    return updated


def reconcile_lifecycle_status(
    *,
    task_status: str,
    lifecycle_state: str,
    verification_status: str,
    packaging_failed: bool = False,
) -> dict[str, Any]:
    """Detects contradictions between task, lifecycle, verification, and package status."""
    contradictions: list[str] = []
    ts = (task_status or "").lower()
    ls = (lifecycle_state or "").upper()
    vs = (verification_status or "").upper()

    if ts in ("failed", "cancelled") and ls == "COMPLETED":
        contradictions.append(f"Task status '{task_status}' contradicts lifecycle COMPLETED.")
    if ls == "COMPLETED" and vs not in ("FULLY_VERIFIED", "FULLY VERIFIED"):
        contradictions.append(f"Lifecycle COMPLETED contradicts verification status '{verification_status}'.")
    if packaging_failed and ls == "COMPLETED":
        contradictions.append("Lifecycle COMPLETED contradicts packaging failure.")
    if ls == "CANCELLED" and ts == "completed":
        contradictions.append("Lifecycle CANCELLED contradicts task status completed.")
    return {"consistent": not contradictions, "contradictions": contradictions}


def filter_and_validate_package_files(
    files: dict[str, str],
    *,
    required_files: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Filters out temp/Docker/secret/.env artifacts and validates safe paths before packaging."""
    clean_files: dict[str, str] = {}
    excluded: list[dict[str, str]] = []
    missing_required: list[str] = []

    for raw_path, content in sorted(files.items()):
        norm = str(raw_path or "").replace("\\", "/").strip()
        if not norm or "\x00" in norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
            excluded.append({"path": norm[:120], "reason": "invalid_or_absolute_path"})
            continue
        parts = [seg for seg in norm.split("/") if seg]
        if any(seg == ".." for seg in parts):
            excluded.append({"path": norm[:120], "reason": "path_traversal"})
            continue
        canon = "/".join(parts)
        fname = PurePosixPath(canon).name.lower()
        if fname in _ALLOWED_ENV_TEMPLATES:
            clean_files[canon] = content
            continue
        if any(pat.search(canon) for pat in _TEMP_OR_SENSITIVE_PATTERNS):
            excluded.append({"path": canon, "reason": "temp_or_sensitive_artifact"})
            continue
        clean_files[canon] = content

    for req in (required_files or []):
        nr = str(req or "").replace("\\", "/").lstrip("/")
        if nr and (nr not in clean_files or not (clean_files[nr] or "").strip()):
            missing_required.append(nr)

    return {
        "ok": not missing_required and bool(clean_files),
        "clean_files": clean_files,
        "excluded": excluded,
        "missing_required": missing_required,
    }


def build_requirement_traceability(
    goal: str,
    files: dict[str, str],
    verification_report: Optional[dict[str, Any]] = None,
    *,
    stack: Optional[dict[str, Any]] = None,
    requirements: Optional[Any] = None,
) -> dict[str, Any]:
    """Maps extracted user requirements to files, services, endpoints, DB models, and evidence.

    Supports both Pydantic ``ProjectRequirements`` instances (via ``model_dump()`` /
    attribute access) and legacy ``dict`` inputs. Never marks a requirement
    ``FULLY_IMPLEMENTED`` solely because a file exists; requires applicable
    verification evidence.
    """
    from app.agent.project_builder import (
        _extract_backend_entity_fields,
        detect_project_stack,
        extract_structured_requirements,
    )

    eff_stack = stack or detect_project_stack(goal)
    extracted = requirements if requirements is not None else extract_structured_requirements(goal, eff_stack)

    # Normalize Pydantic ProjectRequirements, legacy dict, or malformed input safely
    extracted_dict: dict[str, Any] = {}
    malformed_reason: Optional[str] = None
    if hasattr(extracted, "model_dump") and callable(extracted.model_dump):
        try:
            dumped = extracted.model_dump()
            if isinstance(dumped, dict):
                extracted_dict = dumped
            else:
                malformed_reason = "Requirement model dump did not produce a dictionary."
        except Exception as exc:
            malformed_reason = f"Failed to serialize requirement model: {type(exc).__name__}"
    elif isinstance(extracted, dict):
        extracted_dict = extracted
    elif extracted is not None:
        raw_mods = getattr(extracted, "modules", None)
        if isinstance(raw_mods, (list, tuple)):
            extracted_dict = {"modules": list(raw_mods)}
        else:
            malformed_reason = f"Unsupported requirements object type: {type(extracted).__name__}"

    req_modules_raw = extracted_dict.get("modules")
    req_modules: list[dict[str, Any]] = []
    if isinstance(req_modules_raw, list):
        for entry in req_modules_raw:
            if hasattr(entry, "model_dump") and callable(entry.model_dump):
                entry = entry.model_dump()
            if isinstance(entry, dict):
                label = str(entry.get("label") or entry.get("name") or entry.get("token") or "").strip()
                token = str(entry.get("token") or "").strip().lower()
                if label or token:
                    req_modules.append({
                        "label": label or token,
                        "token": token,
                        "crud_operations": list(entry.get("crud_operations") or []),
                        "source": str(entry.get("source") or "explicit"),
                    })
                else:
                    malformed_reason = malformed_reason or "Incomplete module requirement entry (missing label/token)."
            elif isinstance(entry, str) and entry.strip():
                clean_s = entry.strip()
                req_modules.append({"label": clean_s, "token": "", "crud_operations": [], "source": "legacy"})
            else:
                malformed_reason = malformed_reason or "Malformed module requirement entry."
    elif req_modules_raw is not None:
        malformed_reason = malformed_reason or "Requirements 'modules' field is not a list."

    ver = verification_report if isinstance(verification_report, dict) else {}
    stages = ver.get("stages") or {}
    static_ok = stages.get("static") == "PASSED"
    runtime_req = bool(ver.get("runtime_required"))
    runtime_ok = stages.get("runtime") == "PASSED"
    api_req = bool(ver.get("api_runtime_required"))
    api_ok = stages.get("api_runtime") == "PASSED"
    ms_ver = ver.get("multi_service_verification") if isinstance(ver.get("multi_service_verification"), dict) else {}
    ms_svcs = [s.get("service_name") for s in (ms_ver.get("services") or []) if isinstance(s, dict)]
    api_checks = list((ver.get("api_runtime_verification") or {}).get("checks") or [])
    entities = _extract_backend_entity_fields(files)
    file_paths = sorted(files.keys())
    active_checks = [k for k, v in stages.items() if v != "NOT APPLICABLE"]

    items: list[dict[str, Any]] = []
    if malformed_reason and not req_modules:
        items.append({
            "requirement_id": "req_malformed",
            "original_requirement": goal[:240],
            "extracted_requirement": goal[:240],
            "planned_implementation": f"{eff_stack.get('slug', 'project')} application",
            "relevant_files": file_paths[:12],
            "related_services": ms_svcs,
            "related_api_endpoints": [],
            "related_db_models": sorted(entities.keys())[:8],
            "verification_checks": active_checks,
            "status": "NOT_VERIFIABLE",
            "reason": malformed_reason,
        })
    elif not req_modules:
        # Fallback single high-level goal traceability item — requires real verification evidence
        if not files:
            status = "NOT_IMPLEMENTED"
        elif stages.get("static") == "FAILED" or any(v == "FAILED" for v in stages.values()):
            status = "PARTIALLY_IMPLEMENTED"
        elif static_ok and (not runtime_req or runtime_ok) and (not api_req or api_ok) and not (ver.get("multi_service_required") and not ver.get("multi_service_verified")):
            status = "FULLY_IMPLEMENTED"
        elif static_ok and (runtime_req or api_req):
            status = "NOT_VERIFIABLE"
        else:
            status = "NOT_VERIFIABLE"
        items.append({
            "requirement_id": "req_goal",
            "original_requirement": goal[:240],
            "extracted_requirement": goal[:240],
            "planned_implementation": f"{eff_stack.get('slug', 'project')} application",
            "relevant_files": file_paths[:12],
            "related_services": ms_svcs or (["backend"] if runtime_req else []),
            "related_api_endpoints": [f"{c.get('method')} {c.get('path')}" for c in api_checks[:8]],
            "related_db_models": sorted(entities.keys())[:8],
            "verification_checks": active_checks,
            "status": status,
        })
    else:
        for idx, mod in enumerate(req_modules):
            mod_label = mod["label"]
            mod_tok = mod["token"]
            toks = list(dict.fromkeys(
                ([mod_tok] if len(mod_tok) >= 2 else [])
                + [t for t in re.split(r"[^a-z0-9]+", mod_label.lower()) if len(t) >= 3]
            ))
            rel_files = [
                p for p in file_paths
                if any(t in p.lower() for t in toks)
            ][:10]
            rel_models = [m for m in sorted(entities.keys()) if any(t in m.lower() for t in toks)][:6]
            rel_eps = [
                f"{c.get('method')} {c.get('path')}"
                for c in api_checks
                if any(t in str(c.get("path") or "").lower() for t in toks)
            ][:6]
            ep_passed = any(
                c.get("status") == "PASSED"
                for c in api_checks
                if any(t in str(c.get("path") or "").lower() for t in toks)
            )
            ep_failed = any(
                c.get("status") == "FAILED"
                for c in api_checks
                if any(t in str(c.get("path") or "").lower() for t in toks)
            )
            if not rel_files:
                st = "NOT_IMPLEMENTED"
            elif ep_failed or stages.get("static") == "FAILED":
                st = "PARTIALLY_IMPLEMENTED"
            elif api_req and ep_passed and (not runtime_req or runtime_ok):
                st = "FULLY_IMPLEMENTED"
            elif api_req and not api_ok:
                # File presence alone must NEVER mark a requirement FULLY_IMPLEMENTED without API evidence
                st = "NOT_VERIFIABLE"
            elif api_req and api_ok and not rel_eps:
                st = "PARTIALLY_IMPLEMENTED"
            elif static_ok and (not runtime_req or runtime_ok) and (not api_req or ep_passed):
                st = "FULLY_IMPLEMENTED"
            else:
                st = "NOT_VERIFIABLE"
            items.append({
                "requirement_id": f"req_{idx + 1}",
                "original_requirement": goal[:200],
                "extracted_requirement": mod_label,
                "planned_implementation": f"Module '{mod_label}'",
                "crud_operations": list(mod.get("crud_operations") or []),
                "relevant_files": rel_files,
                "related_services": ms_svcs or (["backend"] if rel_eps else []),
                "related_api_endpoints": rel_eps,
                "related_db_models": rel_models,
                "verification_checks": active_checks,
                "status": st,
            })

    counts = {
        "FULLY_IMPLEMENTED": sum(1 for i in items if i["status"] == "FULLY_IMPLEMENTED"),
        "PARTIALLY_IMPLEMENTED": sum(1 for i in items if i["status"] == "PARTIALLY_IMPLEMENTED"),
        "NOT_IMPLEMENTED": sum(1 for i in items if i["status"] == "NOT_IMPLEMENTED"),
        "NOT_VERIFIABLE": sum(1 for i in items if i["status"] == "NOT_VERIFIABLE"),
    }
    all_complete = bool(items) and counts["FULLY_IMPLEMENTED"] == len(items) and not malformed_reason
    return {
        "items": items,
        "counts": counts,
        "all_required_complete": all_complete,
        "malformed_reason": malformed_reason,
    }


def render_requirement_summary_markdown(traceability: dict[str, Any]) -> str:
    """Renders REQUIREMENT_SUMMARY.md to bundle alongside VERIFICATION_REPORT.md."""
    counts = traceability.get("counts") or {}
    lines = [
        "# Requirement Implementation Summary",
        "",
        f"- **Fully Implemented:** {counts.get('FULLY_IMPLEMENTED', 0)}",
        f"- **Partially Implemented:** {counts.get('PARTIALLY_IMPLEMENTED', 0)}",
        f"- **Not Implemented:** {counts.get('NOT_IMPLEMENTED', 0)}",
        f"- **Not Verifiable:** {counts.get('NOT_VERIFIABLE', 0)}",
        "",
        "| ID | Requirement | Files | Endpoints | Models | Status |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for it in (traceability.get("items") or [])[:40]:
        f_str = ", ".join(it.get("relevant_files") or [])[:60] or "none"
        e_str = ", ".join(it.get("related_api_endpoints") or [])[:40] or "none"
        m_str = ", ".join(it.get("related_db_models") or [])[:40] or "none"
        lines.append(
            f"| {it.get('requirement_id')} | {str(it.get('extracted_requirement') or '')[:50]} | "
            f"{f_str} | {e_str} | {m_str} | **{it.get('status')}** |"
        )
    return "\n".join(lines).strip() + "\n"


def _lifecycle_lock(lifecycle_id: str) -> asyncio.Lock:
    lock = _ACTIVE_LIFECYCLE_LOCKS.get(lifecycle_id)
    if lock is None:
        lock = asyncio.Lock()
        _ACTIVE_LIFECYCLE_LOCKS[lifecycle_id] = lock
    return lock


class ProjectLifecycleOrchestrator:
    """Single source of truth for end-to-end project lifecycle state, checkpoints, and observability."""

    def __init__(
        self,
        *,
        lifecycle_id: Optional[str] = None,
        goal: str = "",
        initial_state: LifecycleState = LifecycleState.CREATED,
        lock_dir: Optional[Path] = None,
        lock_backend: Optional[LifecycleLockBackend] = None,
    ) -> None:
        self.lifecycle_id = lifecycle_id or f"lc_{uuid.uuid4().hex[:16]}"
        self.goal_hash = hashlib.sha256((goal or "").encode("utf-8", errors="ignore")).hexdigest()[:16]
        self.state: LifecycleState = initial_state
        self.previous_state: Optional[LifecycleState] = None
        self.created_at: str = _utc_iso()
        self.updated_at: str = self.created_at
        self.history: list[dict[str, Any]] = []
        self.stage_results: dict[str, StageResult] = {}
        self.repair_attempts: int = 0
        self.verification_status: Optional[str] = None
        self.final_status: Optional[str] = None
        self.failure_summaries: list[str] = []
        self.completed_batches: list[str] = []
        self.traceability: dict[str, Any] = {}
        self._running = False
        self._lock_backend: Optional[LifecycleLockBackend] = (
            lock_backend
            if lock_backend is not None
            else (FileLifecycleLock(lock_dir or _DEFAULT_LOCK_DIR) if (lock_dir or _DEFAULT_LOCK_DIR) else None)
        )
        self._lock_owner_token: Optional[str] = None

    def acquire_execution_guard(self) -> None:
        """Prevents concurrent execution (process-local AND cross-process when lock_backend is configured)."""
        if self.lifecycle_id in _ACTIVE_LIFECYCLE_IDS:
            raise LifecycleConcurrencyError(f"Lifecycle '{self.lifecycle_id}' is already executing.")
        if self._lock_backend is not None:
            self._lock_owner_token = self._lock_backend.acquire(self.lifecycle_id)
        _ACTIVE_LIFECYCLE_IDS.add(self.lifecycle_id)
        self._running = True

    def release_execution_guard(self) -> None:
        if self._running:
            _ACTIVE_LIFECYCLE_IDS.discard(self.lifecycle_id)
            if self._lock_backend is not None and self._lock_owner_token is not None:
                try:
                    self._lock_backend.release(self.lifecycle_id, self._lock_owner_token)
                finally:
                    self._lock_owner_token = None
            self._running = False

    def transition(
        self,
        target: LifecycleState,
        *,
        stage_result: Optional[StageResult] = None,
        error: Optional[str] = None,
    ) -> None:
        """Enforces valid lifecycle transitions and records sanitized observability history."""
        allowed = VALID_TRANSITIONS.get(self.state, frozenset())
        if target not in allowed:
            raise LifecycleTransitionError(
                f"Invalid lifecycle transition: {self.state.value} -> {target.value}"
            )
        prev = self.state
        self.previous_state = prev
        self.state = target
        now = _utc_iso()
        self.updated_at = now
        clean_err = _redact(error)
        if clean_err:
            self.failure_summaries.append(clean_err)
            self.failure_summaries = self.failure_summaries[-20:]
        if stage_result is not None:
            self.stage_results[stage_result.stage_name] = stage_result
        self.history.append({
            "lifecycle_id": self.lifecycle_id,
            "from_stage": prev.value,
            "to_stage": target.value,
            "timestamp": now,
            "duration_ms": stage_result.duration_ms if stage_result else 0,
            "status": stage_result.status if stage_result else target.value,
            "error_summary": clean_err,
        })
        if target in TERMINAL_STATES:
            self.final_status = target.value

    def cancel(self, reason: str = "Cancelled by user.") -> None:
        if self.state not in TERMINAL_STATES:
            self.transition(LifecycleState.CANCELLED, error=reason)

    def invalidate_evidence_for_files(self, changed_paths: list[str]) -> list[str]:
        """Invalidates affected verification evidence when source files change.

        Selectively preserves unrelated backend runtime/API evidence for docs-only or
        isolated frontend changes; invalidates conservatively whenever backend, config,
        manifest, compose, or uncertain files change.
        """
        if not changed_paths:
            return []
        norm_paths = [str(p or "").replace("\\", "/").lower().lstrip("./") for p in changed_paths if p]
        docs_only = all(p.endswith((".md", ".txt", ".rst")) and not p.endswith("requirements.txt") for p in norm_paths)
        frontend_only = all(
            p.startswith("frontend/") or p.endswith((".css", ".scss", ".html", ".svg", ".png", ".jpg"))
            for p in norm_paths
        ) and not any(
            p.endswith(("package.json", "vite.config.js", "vite.config.ts"))
            and "frontend/" not in p
            for p in norm_paths
        )
        if docs_only:
            targets = ()
        elif frontend_only:
            targets = ("static_validation", "build_verification", "multi_service_verification", "browser_e2e_verification", "integration_verification")
        else:
            targets = (
                "static_validation",
                "build_verification",
                "runtime_verification",
                "api_verification",
                "multi_service_verification",
                "browser_e2e_verification",
                "integration_verification",
            )
        invalidated: list[str] = []
        for stage_key in targets:
            if stage_key in self.stage_results:
                self.stage_results.pop(stage_key, None)
                invalidated.append(stage_key)
        return invalidated

    def transition_if_valid(
        self,
        target: LifecycleState,
        *,
        stage_result: Optional[StageResult] = None,
        error: Optional[str] = None,
    ) -> bool:
        """Performs a transition only when allowed from current state (idempotent for same state)."""
        if self.state == target:
            if stage_result is not None:
                self.stage_results[stage_result.stage_name] = stage_result
            return True
        if target in VALID_TRANSITIONS.get(self.state, frozenset()):
            self.transition(target, stage_result=stage_result, error=error)
            return True
        return False

    def resume_from_stage(self) -> LifecycleState:
        """Returns the next safe stage to run without repeating already-PASSED stages."""
        if self.state in TERMINAL_STATES:
            return self.state
        order = [
            ("requirements_extracted", LifecycleState.REQUIREMENTS_EXTRACTED),
            ("planned", LifecycleState.PLANNED),
            ("generating", LifecycleState.GENERATING),
            ("static_validation", LifecycleState.STATIC_VALIDATION),
            ("build_verification", LifecycleState.BUILD_VERIFICATION),
            ("runtime_verification", LifecycleState.RUNTIME_VERIFICATION),
            ("api_verification", LifecycleState.API_VERIFICATION),
            ("multi_service_verification", LifecycleState.MULTI_SERVICE_VERIFICATION),
            ("completion_gate", LifecycleState.COMPLETION_GATE),
            ("packaging", LifecycleState.PACKAGING),
        ]
        for key, st in order:
            sr = self.stage_results.get(key)
            if sr is None or sr.status != "PASSED":
                return st
        return LifecycleState.COMPLETION_GATE

    def evaluate_final_terminal_state(
        self,
        report: dict[str, Any],
        traceability: dict[str, Any],
        *,
        blockers: list[str],
    ) -> LifecycleState:
        """Computes honest terminal LifecycleState strictly from verification + traceability evidence."""
        from app.agent.autonomous import (
            REPAIR_STATUS_FAILED,
            REPAIR_STATUS_REQUIRED,
            REPAIR_STATUS_UNVERIFIED,
        )

        self.traceability = traceability
        v_st = report.get("verification_status")
        overall = report.get("overall_status")
        rep_st = report.get("repair_status")
        self.verification_status = str(v_st or overall or "UNVERIFIED")

        if v_st == "FAILED" or overall == "FAILED" or rep_st == REPAIR_STATUS_FAILED or report.get("packaging_failed"):
            return LifecycleState.FAILED
        if v_st == "NEEDS_REVIEW" or rep_st == REPAIR_STATUS_REQUIRED:
            return LifecycleState.NEEDS_REVIEW
        if blockers:
            return LifecycleState.NEEDS_REVIEW

        evidence_list = list(report.get("verification_evidence") or [])
        has_stale_required = any(
            isinstance(e, dict) and e.get("required") and e.get("stale")
            for e in evidence_list
        )
        stages = report.get("stages") or {}
        req_not_exec = (
            (report.get("runtime_required") and stages.get("runtime") == "NOT EXECUTED")
            or (report.get("api_runtime_required") and stages.get("api_runtime") == "NOT EXECUTED")
            or (report.get("multi_service_required") and stages.get("multi_service") == "NOT EXECUTED")
            or (report.get("browser_e2e_required") and stages.get("browser_e2e") == "NOT EXECUTED")
            or (report.get("integration_required") and stages.get("integration") == "NOT EXECUTED")
        )

        is_fully_verified = (
            overall == "FULLY VERIFIED"
            and v_st == "FULLY_VERIFIED"
            and (not report.get("runtime_required") or report.get("runtime_verified"))
            and (not report.get("api_runtime_required") or report.get("api_runtime_verified"))
            and (not report.get("multi_service_required") or report.get("multi_service_verified"))
            and (not report.get("browser_e2e_required") or report.get("browser_e2e_verified"))
            and (not report.get("integration_required") or report.get("integration_verified"))
            and not req_not_exec
            and not has_stale_required
            and not report.get("packaging_failed")
            and rep_st not in (REPAIR_STATUS_UNVERIFIED, REPAIR_STATUS_FAILED, REPAIR_STATUS_REQUIRED)
            and bool(traceability.get("all_required_complete", False))
        )
        if is_fully_verified:
            return LifecycleState.COMPLETED
        if has_stale_required:
            return LifecycleState.NEEDS_REVIEW
        if v_st in ("BUILD_VERIFIED", "PARTIALLY_VERIFIED", "UNCOMPILED") or req_not_exec or rep_st == REPAIR_STATUS_UNVERIFIED or not traceability.get("all_required_complete", False):
            return LifecycleState.COMPLETED_UNVERIFIED
        return LifecycleState.NEEDS_REVIEW

    def to_checkpoint(self) -> dict[str, Any]:
        """Returns a strictly secret-free persisted checkpoint compatible with Task.checkpoint_json."""
        return {
            "schema_version": "4.5",
            "lifecycle_id": self.lifecycle_id,
            "goal_hash": self.goal_hash,
            "state": self.state.value,
            "previous_state": self.previous_state.value if self.previous_state else None,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "repair_attempts": int(self.repair_attempts),
            "verification_status": self.verification_status,
            "final_status": self.final_status,
            "completed_batches": list(self.completed_batches)[:50],
            "failure_summaries": list(self.failure_summaries)[-20:],
            "stage_results": {k: v.to_dict() for k, v in self.stage_results.items()},
            "history": list(self.history)[-60:],
            "traceability_counts": dict((self.traceability or {}).get("counts") or {}),
        }

    @classmethod
    def from_checkpoint(cls, data: Any) -> "ProjectLifecycleOrchestrator":
        """Restores lifecycle state from checkpoint, raising LifecycleCorruptionError if invalid."""
        if not isinstance(data, dict):
            raise LifecycleCorruptionError("Lifecycle checkpoint must be a dictionary.")
        if data.get("schema_version") != "4.5" or not data.get("lifecycle_id") or not data.get("state"):
            raise LifecycleCorruptionError("Lifecycle checkpoint is missing required metadata.")
        try:
            state = LifecycleState(str(data["state"]))
        except ValueError as exc:
            raise LifecycleCorruptionError(f"Unknown lifecycle state: {data.get('state')}") from exc
        prev_raw = data.get("previous_state")
        prev_state: Optional[LifecycleState] = None
        if prev_raw is not None:
            try:
                prev_state = LifecycleState(str(prev_raw))
            except ValueError as exc:
                raise LifecycleCorruptionError(f"Unknown previous lifecycle state: {prev_raw}") from exc
        raw_sr = data.get("stage_results")
        if raw_sr is not None and not isinstance(raw_sr, dict):
            raise LifecycleCorruptionError("Lifecycle stage_results must be a dictionary.")
        raw_hist = data.get("history")
        if raw_hist is not None and not isinstance(raw_hist, list):
            raise LifecycleCorruptionError("Lifecycle history must be a list.")

        obj = cls(lifecycle_id=str(data["lifecycle_id"]), initial_state=state)
        obj.goal_hash = str(data.get("goal_hash") or "")
        obj.previous_state = prev_state
        obj.created_at = str(data.get("created_at") or _utc_iso())
        obj.updated_at = str(data.get("updated_at") or obj.created_at)
        obj.repair_attempts = int(data.get("repair_attempts") or 0)
        obj.verification_status = data.get("verification_status")
        obj.final_status = data.get("final_status")
        obj.completed_batches = list(data.get("completed_batches") or [])
        obj.failure_summaries = [_redact(s) or "" for s in (data.get("failure_summaries") or [])]
        obj.history = list(raw_hist or [])
        obj.stage_results = {
            str(k): StageResult.from_dict(v)
            for k, v in (raw_sr or {}).items()
        }
        return obj

    def observability_summary(self) -> dict[str, Any]:
        """Structured, secret-redacted execution history summary."""
        return {
            "lifecycle_id": self.lifecycle_id,
            "current_stage": self.state.value,
            "previous_stage": self.previous_state.value if self.previous_state else None,
            "transition_count": len(self.history),
            "stage_durations_ms": {k: v.duration_ms for k, v in self.stage_results.items()},
            "verification_status": self.verification_status,
            "repair_attempt_count": int(self.repair_attempts),
            "failure_summaries": list(self.failure_summaries)[-10:],
            "resume_checkpoint_stage": self.resume_from_stage().value,
            "final_completion_status": self.final_status,
            "history": list(self.history)[-30:],
        }
