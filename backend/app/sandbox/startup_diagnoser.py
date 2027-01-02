"""Universal Startup Diagnosis, Failure Classification, and Safe Template Env Extraction.

Design invariants:
- Never reads real `.env` files or exposes secret values.
- Only extracts non-secret operational defaults from `.env.example` / `.env.sample` / `.env.template`.
- Classifies container failures from bounded, secret-redacted logs into actionable categories.
- Never fabricates success or weakens Docker isolation.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from app.core.logging import redact_secrets as _log_redact_secrets
from app.sandbox.docker_runner import filter_safe_env, redact_secrets as _docker_redact_secrets


def _redact_diag(text: str) -> str:
    return _log_redact_secrets(_docker_redact_secrets(text or ""))

_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,63})\s*=\s*(.*)$")
_PLACEHOLDER_VAL_RE = re.compile(
    r"^(?:your[_-]|changeme|replace[_-]?me|<[^>]+>|\$\{[^}]+\}|xxx+|todo|none|null)$",
    re.IGNORECASE,
)
_SECRET_LIKE_VAL_RE = re.compile(
    r"(?:sk-[A-Za-z0-9]{12,}|AIza[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-|-----BEGIN )",
)


def extract_safe_template_env(files: dict[str, str], subdir: str = ".") -> dict[str, str]:
    """Extracts strictly non-secret operational defaults from .env.example/.env.sample/.env.template."""
    prefix = "" if subdir in ("", ".") else f"{subdir.strip('/')}/"
    candidates: list[str] = []
    for name in (".env.example", ".env.sample", ".env.template"):
        if f"{prefix}{name}" in files:
            candidates.append(files[f"{prefix}{name}"])
        elif name in files and prefix:
            candidates.append(files[name])

    raw_env: dict[str, str] = {}
    for content in candidates:
        for line in content.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            m = _ENV_LINE_RE.match(s)
            if not m:
                continue
            key, val = m.group(1), m.group(2).strip()
            # Strip inline comments if unquoted
            if val and val[0] not in ('"', "'") and " #" in val:
                val = val.split(" #", 1)[0].strip()
            if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
                val = val[1:-1]
            if not val or _PLACEHOLDER_VAL_RE.match(val) or _SECRET_LIKE_VAL_RE.search(val):
                continue
            raw_env.setdefault(key, val)

    return filter_safe_env(raw_env)


def diagnose_container_failure(
    logs: str,
    *,
    exit_code: Optional[str] = None,
    oom_killed: bool = False,
) -> dict[str, Any]:
    """Classifies a container startup failure from bounded redacted logs."""
    clean_logs = _redact_diag(logs or "").strip()
    low = clean_logs.lower()

    if oom_killed or "outofmemoryerror" in low or "java heap space" in low:
        return {
            "category": "out_of_memory",
            "summary": "Container exceeded its memory limit (OOMKilled).",
            "recommended_action": "Reduce memory usage or increase SANDBOX_MEMORY_LIMIT for heavy runtimes.",
            "auto_recoverable": False,
            "recovery_hint": None,
            "logs_excerpt": clean_logs[-400:],
        }

    if "enospc" in low or "no space left on device" in low:
        return {
            "category": "disk_space",
            "summary": "Container ran out of temporary writable space (ENOSPC).",
            "recommended_action": "Ensure runtime tmpfs size is sufficient or reduce package cache footprint.",
            "auto_recoverable": True,
            "recovery_hint": "clean_install_flags",
            "logs_excerpt": clean_logs[-400:],
        }

    py_mod_match = re.search(
        r"(?:ModuleNotFoundError|ImportError):\s*No module named ['\"]([^'\"]+)['\"]",
        clean_logs,
        re.IGNORECASE,
    )
    if py_mod_match:
        missing_mod = py_mod_match.group(1).strip()
        mod_top = missing_mod.split(".", 1)[0]
        if mod_top and re.search(rf"""File\s+["']/workspace/{re.escape(mod_top)}/""", clean_logs):
            return {
                "category": "import_path_mismatch",
                "summary": (
                    f"Python import root mismatch: code imports '{missing_mod}', "
                    f"but Python is running inside '/workspace/{mod_top}'."
                ),
                "recommended_action": (
                    f"Fix imports inside '{mod_top}/' to be relative to that directory "
                    f"(e.g., use 'from app...' instead of 'from {mod_top}.app...'). "
                    "Reinstalling dependencies will not fix this."
                ),
                "auto_recoverable": False,
                "recovery_hint": None,
                "logs_excerpt": clean_logs[-400:],
            }

    if "email-validator is not installed" in low:
        return {
            "category": "missing_dependency",
            "summary": "Missing Python package 'email-validator' (required by pydantic.EmailStr).",
            "recommended_action": "Add 'email-validator' (or 'pydantic[email]') to requirements.txt and restart the service to install it.",
            "auto_recoverable": True,
            "recovery_hint": "install_dependencies",
            "logs_excerpt": clean_logs[-400:],
        }

    if 'requires "python-multipart"' in low or "python-multipart" in low and "not installed" in low:
        return {
            "category": "missing_dependency",
            "summary": "Missing Python package 'python-multipart' (required by FastAPI Form/File/OAuth2PasswordRequestForm).",
            "recommended_action": "Add 'python-multipart' to requirements.txt and restart the service to install it.",
            "auto_recoverable": True,
            "recovery_hint": "install_dependencies",
            "logs_excerpt": clean_logs[-400:],
        }

    if "failed to create new os thread" in low or "fatal error: newosproc" in low:
        return {
            "category": "resource_limit_exceeded",
            "summary": "Process/thread limit (pids_limit) exceeded inside container (e.g. Vite/esbuild bundling large packages).",
            "recommended_action": "Restart the service with higher pids_limit or GOMAXPROCS=2.",
            "auto_recoverable": False,
            "recovery_hint": None,
            "logs_excerpt": clean_logs[-400:],
        }

    if (
        "cannot find module" in low
        or "err_module_not_found" in low
        or "modulenotfounderror" in low
        or "no module named" in low
        or "vite: not found" in low
        or "react-scripts: not found" in low
    ):
        if py_mod_match:
            missing_mod = py_mod_match.group(1).strip()
            if missing_mod == "email_validator":
                summary = "Missing Python package 'email-validator' (required by pydantic.EmailStr)."
                action = "Add 'email-validator' (or 'pydantic[email]') to requirements.txt and restart the service to install it."
            else:
                summary = f"Missing Python package '{missing_mod}' inside the container."
                action = (
                    f"Ensure '{missing_mod}' (or its PyPI package name) is declared in requirements.txt, "
                    "then install dependencies with approved outbound network access and restart."
                )
        else:
            summary = "Required package or dependency is missing inside the container."
            action = "Install dependencies with approved outbound network access before starting."
        return {
            "category": "missing_dependency",
            "summary": summary,
            "recommended_action": action,
            "auto_recoverable": True,
            "recovery_hint": "install_dependencies",
            "logs_excerpt": clean_logs[-400:],
        }

    if (
        "npm error `npm ci` can only install packages when your package.json and package-lock.json" in low
        or "npm err! `npm ci` can only install" in low
    ):
        return {
            "category": "lockfile_mismatch",
            "summary": "package-lock.json is out of sync with package.json for npm ci.",
            "recommended_action": "Fall back to 'npm install --no-audit --no-fund' or regenerate package-lock.json.",
            "auto_recoverable": True,
            "recovery_hint": "fallback_npm_install",
            "logs_excerpt": clean_logs[-400:],
        }

    notarget_match = re.search(
        r"no matching version found for\s+((?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*)@([^\s.;]+)",
        clean_logs,
        re.IGNORECASE,
    )
    if notarget_match or ("code etarget" in low and "notarget" in low):
        if notarget_match:
            bad_pkg, bad_ver = notarget_match.group(1), notarget_match.group(2)
            summary = f"npm could not find package '{bad_pkg}' version '{bad_ver}' (ETARGET)."
            action = (
                f"Remove '{bad_pkg}' from package.json if it is unused, "
                f"or change its version specifier ('{bad_ver}') to a valid published npm version."
            )
        else:
            summary = "npm could not find a matching published version for a declared dependency (ETARGET)."
            action = "Check package.json for hallucinated/unused packages or nonexistent version specifiers."
        return {
            "category": "invalid_dependency_version",
            "summary": summary,
            "recommended_action": action,
            "auto_recoverable": True,
            "recovery_hint": "prune_unused_invalid_npm_dependency",
            "logs_excerpt": clean_logs[-400:],
        }

    if (
        "err_invalid_arg_type" in low
        or "keyerror:" in low
        or "missing required environment" in low
        or "environment variable" in low and ("not set" in low or "missing" in low or "undefined" in low)
    ):
        return {
            "category": "missing_env_var",
            "summary": "Application failed due to a missing or undefined environment variable.",
            "recommended_action": "Provide non-secret defaults in .env.example or configure required environment variables.",
            "auto_recoverable": True,
            "recovery_hint": "apply_template_env",
            "logs_excerpt": clean_logs[-400:],
        }

    if "eaddrinuse" in low or "address already in use" in low or "port is already allocated" in low:
        return {
            "category": "port_conflict",
            "summary": "Port conflict occurred while binding the service port.",
            "recommended_action": "Retry with a fresh loopback port allocation.",
            "auto_recoverable": True,
            "recovery_hint": "retry_port",
            "logs_excerpt": clean_logs[-400:],
        }

    if "erofs" in low or "read-only file system" in low:
        return {
            "category": "read_only_fs",
            "summary": "Application attempted to write to a read-only container filesystem path.",
            "recommended_action": "Configure the application to write temporary/data files under /workspace or /tmp.",
            "auto_recoverable": False,
            "recovery_hint": None,
            "logs_excerpt": clean_logs[-400:],
        }

    if (
        "econnrefused" in low
        or "sequelizeconnection" in low
        or "could not connect to server" in low
        or "sqlite_cantopen" in low
    ):
        return {
            "category": "database_error",
            "summary": "Application failed to connect to or open its database.",
            "recommended_action": "Verify database service readiness or SQLite/database configuration.",
            "auto_recoverable": False,
            "recovery_hint": None,
            "logs_excerpt": clean_logs[-400:],
        }

    if any(k in low for k in ("cannot find symbol", "compilation error", "compilation failure", "syntaxerror", "indentationerror", "build failure")):
        # Pick the most informative compiler error lines rather than Maven's boilerplate trailer
        err_lines = [
            ln.strip() for ln in clean_logs.splitlines()
            if any(tok in ln.lower() for tok in ("error", "cannot find symbol", "symbol:", "location:", "syntaxerror", "indentationerror"))
            and "re-run maven" not in ln.lower()
            and "cwiki.apache.org" not in ln.lower()
            and "for more information about the errors" not in ln.lower()
            and "to see the full stack trace" not in ln.lower()
        ]
        excerpt = " | ".join(err_lines[:6]) if err_lines else clean_logs[-350:]
        return {
            "category": "syntax_or_build_error",
            "summary": f"Application has a syntax or compilation error: {excerpt}"[:480],
            "recommended_action": "Fix the syntax/compilation error in source code before running.",
            "auto_recoverable": False,
            "recovery_hint": None,
            "logs_excerpt": (clean_logs[-800:] if not err_lines else "\n".join(err_lines[:15])[-800:]),
        }

    detail = f"Container exited with code {exit_code or 'unknown'}."
    if clean_logs:
        err_lines = [
            ln.strip() for ln in clean_logs.splitlines()
            if any(tok in ln.lower() for tok in ("error", "exception", "caused by:", "fatal", "failed to"))
            and "re-run maven" not in ln.lower()
            and "cwiki.apache.org" not in ln.lower()
            and "for more information about the errors" not in ln.lower()
            and "to see the full stack trace" not in ln.lower()
        ]
        snippet = " | ".join(err_lines[:5]) if err_lines else clean_logs[-300:]
        detail = f"{detail} {snippet}"
    return {
        "category": "runtime_error",
        "summary": detail[:480],
        "recommended_action": "Inspect the container logs for application-level startup errors.",
        "auto_recoverable": False,
        "recovery_hint": None,
        "logs_excerpt": clean_logs[-800:],
    }


_FILE_LINE_RE = re.compile(
    r"""(?:File\s+["']([^"']+\.(?:jsx|tsx|java|php|cpp|hpp|py|js|ts|go|rs|cs|rb|c|h))["'],\s*line\s+(\d+)|"""
    r"""([A-Za-z0-9_./\\-]+\.(?:properties|yaml|json|jsx|tsx|java|toml|yml|xml|cpp|hpp|php|py|js|ts|kt|go|rs|cs|rb|c|h))\b(?::(\d+)(?::\d+)?)?)"""
)
_BLOCKED_DIAG_PATH_RE = re.compile(r"(?:^|/)\.env(?:\.|$)|\.\.|^[A-Za-z]:\\|^/", re.IGNORECASE)


def _extract_affected_locations(text: str, *, max_items: int = 8) -> list[dict[str, Any]]:
    """Extracts sanitized relative file paths and optional line numbers from redacted error text."""
    seen: set[tuple[str, Optional[int]]] = set()
    out: list[dict[str, Any]] = []
    for m in _FILE_LINE_RE.finditer(_redact_diag(text or "")):
        raw_path = (m.group(1) or m.group(3) or "").replace("\\", "/").strip("./")
        raw_line = m.group(2) or m.group(4)
        if not raw_path or len(raw_path) > 180 or _BLOCKED_DIAG_PATH_RE.search(raw_path):
            continue
        lineno = int(raw_line) if (raw_line and raw_line.isdigit()) else None
        key = (raw_path, lineno)
        if key in seen:
            continue
        seen.add(key)
        out.append({"file": raw_path, "line": lineno})
        if len(out) >= max_items:
            break
    return out


def _classify_static_check(check: dict[str, Any]) -> tuple[str, str, bool]:
    """Returns (category, suggested_fix, can_auto_repair) for a failed static verification check."""
    name = str(check.get("name") or "").lower()
    detail = str(check.get("detail") or "").lower()

    if "security_scan" in name:
        return (
            "security_finding",
            "Remove hardcoded secrets or .env files and use environment variable placeholders instead.",
            False,
        )
    if any(k in name for k in ("syntax", "ast", "notebook")) or any(
        k in detail for k in ("syntaxerror", "indentationerror", "invalid syntax", "unexpected indent")
    ):
        return (
            "syntax_error",
            "Fix the reported syntax error at the exact file and line using replace_in_file.",
            True,
        )
    if any(k in name for k in ("import", "module", "cross_file_references", "named_exports_match")) or "unresolved" in detail or "does not exist" in detail or "not exported" in detail:
        return (
            "dependency_error",
            "Fix the broken import/export, create the missing module, or implement the missing method/field with matching signatures.",
            True,
        )
    if any(k in name for k in ("package_json", "maven_xml", "csproj_xml", "composer_json", "tsconfig", "angular_config", "vue_config", "go_mod", "cargo_toml", "spring_boot_layout", "cors", "api_route", "cdn_react")):
        return (
            "configuration_error",
            "Repair the configuration/manifest file or align frontend/backend routes and project layout.",
            True,
        )
    if "no_placeholders" in name:
        return (
            "incomplete_code",
            "Replace placeholder TODO/stub sections with real implementation code.",
            True,
        )
    return (
        "configuration_error",
        "Inspect the failing check detail and apply a minimal targeted fix.",
        True,
    )


def _classify_execution_log(entry: dict[str, Any]) -> tuple[str, str, bool]:
    """Returns (category, suggested_fix, can_auto_repair) for a failed sandbox execution log."""
    stage = str(entry.get("stage") or "").lower()
    stdout = str(entry.get("stdout") or "")
    stderr = str(entry.get("stderr") or "")
    err_msg = str(entry.get("error_message") or "")
    combined = "\n".join(part for part in (stderr, stdout, err_msg) if part)
    low = combined.lower()

    if stage == "dependencies":
        return (
            "dependency_error",
            "Verify package names/versions and ensure approved network access for dependency installation.",
            False,
        )
    if stage == "tests" or any(k in low for k in ("assertionerror", "pytest", "failed (", "test failed", "--- fail:")):
        return (
            "test_failure",
            "Inspect the failing test assertion and fix the underlying logic defect (never delete or weaken tests).",
            True,
        )

    container_diag = diagnose_container_failure(
        combined,
        exit_code=str(entry.get("exit_code")) if entry.get("exit_code") is not None else None,
        oom_killed=bool(entry.get("oom_killed", False)),
    )
    cat = container_diag["category"]
    if cat == "import_path_mismatch":
        return (
            "dependency_error",
            container_diag["recommended_action"],
            True,
        )
    if cat == "missing_dependency":
        return (
            "dependency_error",
            "Add/fix the missing dependency or import path. Installing external packages requires approved network access.",
            False,
        )
    if cat == "invalid_dependency_version":
        return (
            "dependency_error",
            container_diag["recommended_action"],
            True,
        )
    if cat == "lockfile_mismatch":
        return (
            "configuration_error",
            "Reconcile package.json and lockfile versions before re-running the build.",
            False,
        )
    if cat == "syntax_or_build_error":
        kind = "build_failure" if stage == "build" else "syntax_error"
        return (
            kind,
            "Fix the reported syntax or compilation error in the affected source file(s).",
            True,
        )
    if stage == "build":
        return (
            "build_failure",
            "Inspect compiler/bundler output and fix the build error in the affected file(s).",
            True,
        )
    if cat in ("out_of_memory", "disk_space", "read_only_fs", "database_error", "missing_env_var", "port_conflict"):
        return (
            cat,
            container_diag["recommended_action"],
            False,
        )
    return (
        "runtime_error",
        container_diag["recommended_action"],
        False,
    )


def build_stage4_failure_diagnoses(
    *,
    failed_checks: Optional[list[dict[str, Any]]] = None,
    execution_logs: Optional[list[dict[str, Any]]] = None,
    runtime_verifications: Optional[list[dict[str, Any]]] = None,
    api_runtime_verifications: Optional[list[dict[str, Any]]] = None,
    multi_service_verification: Optional[dict[str, Any]] = None,
    browser_e2e_verification: Optional[dict[str, Any]] = None,
    integration_verification: Optional[dict[str, Any]] = None,
    files: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    """Builds structured, evidence-based Stage 4.4 failure diagnoses across static/runtime/API/DB/service layers.

    Distinguishes confirmed causes (backed by explicit file/line/status evidence) from
    hypotheses and marks downstream blocked services separately from root causes.
    Never exposes secrets or reads .env files.
    """
    import hashlib

    known_files = set((files or {}).keys())
    diagnoses: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _make_id(stage: str, category: str, service: str, summary: str) -> str:
        seed = f"{stage}|{category}|{service}|{summary[:120]}"
        return "diag_" + hashlib.sha256(seed.encode("utf-8", errors="ignore")).hexdigest()[:12]

    def _filter_files(candidates: list[str], fallback_text: str = "") -> list[str]:
        out: list[str] = []
        for raw in candidates:
            norm = (raw or "").replace("\\", "/").lstrip("./")
            if not norm or _BLOCKED_DIAG_PATH_RE.search(norm):
                continue
            if not known_files or norm in known_files:
                if norm not in out:
                    out.append(norm)
        if not out and fallback_text:
            for loc in _extract_affected_locations(fallback_text, max_items=6):
                fp = loc["file"]
                if (not known_files or fp in known_files) and fp not in out:
                    out.append(fp)
        return out[:8]

    def _add(
        *,
        failure_category: str,
        affected_service: str,
        affected_files: list[str],
        error_summary: str,
        relevant_logs: str,
        verification_stage: str,
        root_cause_hypothesis: str,
        cause_status: str,
        confidence: str,
        suggested_repair_strategy: str,
        can_auto_repair: bool,
        is_downstream: bool = False,
    ) -> None:
        clean_sum = _redact_diag(error_summary)[:400]
        clean_logs = _redact_diag(relevant_logs)[:800]
        fid = _make_id(verification_stage, failure_category, affected_service, clean_sum)
        if fid in seen_ids:
            return
        seen_ids.add(fid)
        diagnoses.append({
            "failure_id": fid,
            "failure_category": failure_category,
            "affected_service": affected_service,
            "affected_files": affected_files,
            "error_summary": clean_sum,
            "relevant_logs": clean_logs,
            "verification_stage": verification_stage,
            "root_cause_hypothesis": _redact_diag(root_cause_hypothesis)[:300],
            "cause_status": cause_status,  # confirmed | hypothesis | insufficient_evidence
            "confidence": confidence,      # high | medium | low
            "suggested_repair_strategy": suggested_repair_strategy,
            "can_auto_repair": bool(can_auto_repair),
            "is_downstream": bool(is_downstream),
        })

    # 1. Stage 4.1 runtime verification failures
    for rt in (runtime_verifications or []):
        if not isinstance(rt, dict) or rt.get("status") != "FAILED":
            continue
        stack = str(rt.get("stack") or "backend")
        err = str(rt.get("error_summary") or "Runtime startup failed.")
        low = err.lower()
        rel_files = _filter_files(list(rt.get("relevant_files") or []), err)
        if "importerror" in low or "modulenotfounderror" in low or "cannot find module" in low:
            cat, hyp, status, conf, strat, safe = (
                "import_error",
                "Backend failed to import a required module or local file during startup.",
                "confirmed" if rel_files else "hypothesis",
                "high" if rel_files else "medium",
                "Fix the import path, add the missing module/symbol, or verify declared dependency.",
                True,
            )
        elif "eaddrinuse" in low or "address already in use" in low:
            cat, hyp, status, conf, strat, safe = (
                "port_conflict",
                "Configured server port is already bound inside the container.",
                "confirmed",
                "high",
                "Respect process.env.PORT / PORT env var and bind to the injected ephemeral port.",
                True,
            )
        elif "missing" in low and ("entry" in low or "module" in low or "app" in low):
            cat, hyp, status, conf, strat, safe = (
                "invalid_entry_point",
                "Detected startup entry point does not expose the expected application object.",
                "hypothesis",
                "medium",
                "Align startup script or export `app` from the configured entry point.",
                True,
            )
        elif rt.get("timed_out"):
            cat, hyp, status, conf, strat, safe = (
                "service_startup_failure",
                "Server did not accept HTTP connections before the readiness timeout.",
                "hypothesis",
                "medium",
                "Check startup blocking calls, host binding (must listen on 127.0.0.1/0.0.0.0), and port config.",
                False,
            )
        elif rt.get("http_status") is not None and int(rt["http_status"]) >= 400:
            cat, hyp, status, conf, strat, safe = (
                "http_status_mismatch",
                f"Startup HTTP probe returned HTTP {rt['http_status']} on {rt.get('probe_path') or '/'}.",
                "confirmed",
                "high",
                "Ensure the probed route exists, returns 2xx/3xx, and does not throw unhandled errors.",
                True,
            )
        else:
            cat, hyp, status, conf, strat, safe = (
                "runtime_exception",
                "Server exited abnormally or threw a runtime exception during startup.",
                "confirmed" if rel_files else "insufficient_evidence",
                "medium" if rel_files else "low",
                "Inspect sanitized startup logs and fix the failing code path.",
                bool(rel_files),
            )
        _add(
            failure_category=cat,
            affected_service=stack,
            affected_files=rel_files,
            error_summary=err,
            relevant_logs=err,
            verification_stage="runtime",
            root_cause_hypothesis=hyp,
            cause_status=status,
            confidence=conf,
            suggested_repair_strategy=strat,
            can_auto_repair=safe,
        )

    # 2. Stage 4.2 API runtime failures
    for art in (api_runtime_verifications or []):
        if not isinstance(art, dict):
            continue
        stack = str(art.get("stack") or "backend")
        for chk in (art.get("checks") or []):
            if not isinstance(chk, dict) or chk.get("status") != "FAILED":
                continue
            kind = str(chk.get("category") or "endpoint_check")
            path = str(chk.get("path") or "/")
            method = str(chk.get("method") or "GET")
            detail = str(chk.get("error_detail") or f"{method} {path} failed.")
            actual = chk.get("actual_status")
            expected = chk.get("expected_status")
            if kind == "cors_preflight":
                cat, hyp, strat, safe = (
                    "cors_error",
                    f"CORS preflight OPTIONS {path} did not return Access-Control-Allow-Origin.",
                    "Configure CORS middleware allowing the frontend origin.",
                    True,
                )
            elif kind == "auth_unauthenticated":
                cat, hyp, strat, safe = (
                    "auth_config_error",
                    f"Protected route {method} {path} did not reject unauthenticated request (got {actual}).",
                    "Attach authentication guard/middleware returning 401/403 when credentials are missing.",
                    True,
                )
            elif actual == 404 and kind in ("endpoint_get", "crud_create"):
                cat, hyp, strat, safe = (
                    "api_route_failure",
                    f"Declared route {method} {path} returned HTTP 404 at runtime.",
                    "Register the router/controller prefix and ensure the endpoint path and method match.",
                    True,
                )
            elif "missing expected json field" in detail.lower() or "invalid json" in detail.lower():
                cat, hyp, strat, safe = (
                    "contract_mismatch",
                    f"Response from {method} {path} did not match expected JSON contract.",
                    "Align response schema/serializer fields with the frontend API contract.",
                    True,
                )
            else:
                cat, hyp, strat, safe = (
                    "http_status_mismatch",
                    f"{method} {path} returned HTTP {actual} (expected {expected}).",
                    "Inspect handler logic, status code, and request/response validation.",
                    True,
                )
            _add(
                failure_category=cat,
                affected_service=stack,
                affected_files=_filter_files([], f"{detail} {path}"),
                error_summary=f"{method} {path}: {detail}",
                relevant_logs=str(chk.get("response_summary") or detail),
                verification_stage="api_runtime",
                root_cause_hypothesis=hyp,
                cause_status="confirmed",
                confidence="high",
                suggested_repair_strategy=strat,
                can_auto_repair=safe,
            )

    # 3. Stage 4.3 multi-service & database verification failures
    ms = multi_service_verification if isinstance(multi_service_verification, dict) else {}
    if ms.get("is_multi_service"):
        for cyc in (ms.get("circular_dependencies") or []):
            _add(
                failure_category="dependency_startup_failure",
                affected_service=str(cyc),
                affected_files=_filter_files(["docker-compose.yml", "docker-compose.yaml", "compose.yml"]),
                error_summary=f"Circular service dependency involving '{cyc}'.",
                relevant_logs=str(ms.get("error_summary") or ""),
                verification_stage="multi_service",
                root_cause_hypothesis="Service dependency graph contains a cycle preventing topological startup.",
                cause_status="confirmed",
                confidence="high",
                suggested_repair_strategy="Break the circular depends_on edge in compose/service configuration.",
                can_auto_repair=True,
            )
        for miss in (ms.get("missing_dependencies") or []):
            _add(
                failure_category="dependency_startup_failure",
                affected_service=str(miss).split(" ", 1)[0],
                affected_files=_filter_files(["docker-compose.yml", "docker-compose.yaml", "compose.yml"]),
                error_summary=str(miss),
                relevant_logs=str(ms.get("error_summary") or ""),
                verification_stage="multi_service",
                root_cause_hypothesis="A service declares depends_on referencing a service that does not exist.",
                cause_status="confirmed",
                confidence="high",
                suggested_repair_strategy="Add the missing service definition or fix the depends_on service name.",
                can_auto_repair=True,
            )
        failed_roots = {
            s.get("service_id")
            for s in (ms.get("services") or [])
            if isinstance(s, dict) and (s.get("startup_status") == "FAILED" or s.get("db_connection_status") == "FAILED")
        }
        for s in (ms.get("services") or []):
            if not isinstance(s, dict):
                continue
            sid = str(s.get("service_id") or "service")
            stype = str(s.get("service_type") or "service")
            skip_r = str(s.get("skip_reason") or "")
            is_down = any(d in failed_roots for d in (s.get("dependencies") or [])) or "blocked because" in skip_r.lower()
            if s.get("db_connection_status") == "FAILED" and stype in ("database", "cache"):
                _add(
                    failure_category="database_connection_failure",
                    affected_service=sid,
                    affected_files=_filter_files([], str(s.get("error_summary") or "")),
                    error_summary=str(s.get("error_summary") or f"Database '{sid}' verification failed."),
                    relevant_logs=str(s.get("error_summary") or ""),
                    verification_stage="multi_service",
                    root_cause_hypothesis=f"Database/cache service '{sid}' failed isolated connectivity or read/write probe.",
                    cause_status="confirmed",
                    confidence="high",
                    suggested_repair_strategy="Verify database connection configuration, driver initialization, and schema setup.",
                    can_auto_repair=False,
                    is_downstream=False,
                )
            elif is_down and s.get("startup_status") == "NOT EXECUTED":
                _add(
                    failure_category="inter_service_failure",
                    affected_service=sid,
                    affected_files=[],
                    error_summary=skip_r or f"Service '{sid}' skipped due to failed dependency.",
                    relevant_logs=skip_r,
                    verification_stage="multi_service",
                    root_cause_hypothesis="Downstream service was blocked by an upstream required dependency failure.",
                    cause_status="confirmed",
                    confidence="high",
                    suggested_repair_strategy="Fix the upstream root-cause service first; do not edit this downstream service blindly.",
                    can_auto_repair=False,
                    is_downstream=True,
                )

    # 3b. Stage 5.6 browser E2E verification failures
    be = browser_e2e_verification if isinstance(browser_e2e_verification, dict) else {}
    if be.get("status") == "FAILED":
        b_err = str(be.get("error_summary") or "Browser E2E verification failed.")
        if be.get("cors_status") == "FAILED":
            _add(
                failure_category="cors_error",
                affected_service="frontend",
                affected_files=_filter_files([], b_err),
                error_summary=b_err,
                relevant_logs=b_err,
                verification_stage="browser_e2e",
                root_cause_hypothesis="Browser blocked cross-origin request from frontend to backend.",
                cause_status="confirmed",
                confidence="high",
                suggested_repair_strategy="Configure backend CORS middleware to allow the frontend origin.",
                can_auto_repair=True,
            )
        elif be.get("console_errors") or be.get("unhandled_exceptions"):
            first = str((be.get("console_errors") or be.get("unhandled_exceptions") or [""])[0])
            _add(
                failure_category="runtime_exception",
                affected_service="frontend",
                affected_files=_filter_files([], first),
                error_summary=f"Frontend browser error: {first}",
                relevant_logs=first,
                verification_stage="browser_e2e",
                root_cause_hypothesis="Frontend emitted console errors or unhandled JS exceptions in the browser.",
                cause_status="confirmed",
                confidence="high",
                suggested_repair_strategy="Fix the frontend runtime exception or broken component render.",
                can_auto_repair=True,
            )
        elif be.get("failed_requests"):
            fr = be["failed_requests"][0]
            _add(
                failure_category="api_route_failure",
                affected_service="frontend",
                affected_files=_filter_files([], str(fr.get("url") or "")),
                error_summary=f"Browser request failed: {fr.get('method', 'GET')} {fr.get('url', '')} ({fr.get('status')})",
                relevant_logs=b_err,
                verification_stage="browser_e2e",
                root_cause_hypothesis="Frontend sent a network request that failed with HTTP >= 400.",
                cause_status="confirmed",
                confidence="high",
                suggested_repair_strategy="Align frontend API base URL/route with the backend endpoint contract.",
                can_auto_repair=True,
            )
        else:
            _add(
                failure_category="service_startup_failure",
                affected_service="frontend",
                affected_files=[],
                error_summary=b_err,
                relevant_logs=b_err,
                verification_stage="browser_e2e",
                root_cause_hypothesis="Frontend failed readiness or rendering check in the isolated browser.",
                cause_status="hypothesis",
                confidence="medium",
                suggested_repair_strategy="Verify frontend startup command, rendering root element, and backend connectivity.",
                can_auto_repair=False,
            )

    # 3c. Stage 5.8 full application integration failures
    integ = integration_verification if isinstance(integration_verification, dict) else {}
    if integ.get("status") == "FAILED":
        for inf in (integ.get("failures") or []):
            if not isinstance(inf, dict):
                continue
            icat = str(inf.get("category") or "failed_browser_request")
            isum = str(inf.get("summary") or "Full application integration failed.")
            isvc = str(inf.get("service") or "fullstack")
            safe_auto = icat in (
                "cors_error",
                "proxy_misconfiguration",
                "frontend_api_base_url_failure",
                "invalid_api_payload",
                "backend_response_parsing_failure",
                "frontend_runtime_exception",
                "failed_browser_request",
            )
            _add(
                failure_category=icat,
                affected_service=isvc,
                affected_files=_filter_files([], isum),
                error_summary=isum,
                relevant_logs=isum,
                verification_stage="integration",
                root_cause_hypothesis=f"End-to-end integration failure ({icat}) on '{isvc}'.",
                cause_status="confirmed",
                confidence="high" if safe_auto else "medium",
                suggested_repair_strategy="Inspect sanitized integration logs and align frontend, backend, and DB contracts.",
                can_auto_repair=safe_auto,
            )

    # 4. Static & build/config failures
    for chk in (failed_checks or []):
        if not chk.get("required", True):
            continue
        cat, fix, auto_ok = _classify_static_check(chk)
        name = str(chk.get("name") or "check")
        detail = str(chk.get("detail") or "")
        low_n = name.lower()
        if "datasource" in low_n or "database" in low_n or "sqlalchemy" in low_n or "mongoose" in low_n:
            s4_cat = "database_config_mismatch"
        elif "cors" in low_n:
            s4_cat = "cors_error"
        elif "auth" in low_n:
            s4_cat = "auth_config_error"
        elif "api" in low_n:
            s4_cat = "contract_mismatch"
        elif "entrypoint" in low_n:
            s4_cat = "invalid_entry_point"
        elif "dependencies" in low_n or "dependency" in low_n:
            s4_cat = "missing_dependency"
        elif "import" in low_n:
            s4_cat = "import_error"
        else:
            s4_cat = cat
        _add(
            failure_category=s4_cat,
            affected_service=str(chk.get("adapter") or "project"),
            affected_files=_filter_files([], f"{name} {detail}"),
            error_summary=f"{name}: {detail}",
            relevant_logs=detail,
            verification_stage="static",
            root_cause_hypothesis=f"Static verification check '{name}' failed.",
            cause_status="confirmed",
            confidence="high",
            suggested_repair_strategy=fix,
            can_auto_repair=auto_ok,
        )

    # Sort root causes before downstream failures
    diagnoses.sort(key=lambda d: (1 if d["is_downstream"] else 0, 0 if d["cause_status"] == "confirmed" else 1))
    return diagnoses[:30]


def diagnose_verification_report(
    *,
    failed_checks: list[dict[str, Any]],
    execution_logs: list[dict[str, Any]],
    stages: Optional[dict[str, str]] = None,
    runtime_verifications: Optional[list[dict[str, Any]]] = None,
    api_runtime_verifications: Optional[list[dict[str, Any]]] = None,
    multi_service_verification: Optional[dict[str, Any]] = None,
    browser_e2e_verification: Optional[dict[str, Any]] = None,
    integration_verification: Optional[dict[str, Any]] = None,
    files: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Builds a structured, secret-redacted root-cause diagnosis from verification evidence.

    Pure Python helper: zero LLM calls, zero host execution, zero secret leakage.
    """
    import hashlib

    findings: list[dict[str, Any]] = []
    targeted_files: list[str] = []
    seen_targets: set[str] = set()
    category_counts: dict[str, int] = {}

    def _add_targets(locs: list[dict[str, Any]]) -> None:
        for loc in locs:
            fp = loc["file"]
            if fp not in seen_targets:
                seen_targets.add(fp)
                targeted_files.append(fp)

    for chk in failed_checks or []:
        if not chk.get("required", True):
            continue
        cat, fix, auto_ok = _classify_static_check(chk)
        name = _redact_diag(str(chk.get("name") or "check"))
        detail = _redact_diag(str(chk.get("detail") or ""))[:400]
        locs = _extract_affected_locations(f"{name} {detail}")
        _add_targets(locs)
        category_counts[cat] = category_counts.get(cat, 0) + 1
        findings.append(
            {
                "source": "static",
                "name": name,
                "category": cat,
                "message": detail,
                "affected_files": locs,
                "suggested_fix": fix,
                "can_auto_repair": auto_ok,
                "exit_code": None,
                "command": None,
            }
        )

    for entry in execution_logs or []:
        st = str(entry.get("status") or "").lower()
        stage_key = str(entry.get("stage") or "").lower()
        explicitly_skipped_stage = (
            st == "skipped"
            and (
                (stages or {}).get(stage_key) == "NOT EXECUTED"
                or entry.get("exit_code") is None
            )
        )
        if st in ("passed", "sandbox_unavailable", "no_workspace", "skipped_dependencies_unavailable", "") or explicitly_skipped_stage:
            continue
        cat, fix, auto_ok = _classify_execution_log(entry)
        stage = str(entry.get("stage") or "execution")
        label = _redact_diag(str(entry.get("label") or stage))
        stderr = _redact_diag(str(entry.get("stderr") or "")).strip()
        stdout = _redact_diag(str(entry.get("stdout") or "")).strip()
        err_msg = _redact_diag(str(entry.get("error_message") or "")).strip()
        excerpt = (stderr or err_msg or stdout)[-500:]
        locs = _extract_affected_locations(f"{stderr}\n{stdout}\n{err_msg}")
        _add_targets(locs)
        category_counts[cat] = category_counts.get(cat, 0) + 1
        cmd_raw = entry.get("command")
        cmd_str = _redact_diag(" ".join(cmd_raw) if isinstance(cmd_raw, list) else str(cmd_raw or ""))[:200] or None
        findings.append(
            {
                "source": stage,
                "name": label,
                "category": cat,
                "message": excerpt or f"Stage '{stage}' exited with status '{st}'.",
                "affected_files": locs,
                "suggested_fix": fix,
                "can_auto_repair": auto_ok,
                "exit_code": entry.get("exit_code"),
                "command": cmd_str,
            }
        )

    stage4_diagnoses = build_stage4_failure_diagnoses(
        failed_checks=failed_checks,
        execution_logs=execution_logs,
        runtime_verifications=runtime_verifications,
        api_runtime_verifications=api_runtime_verifications,
        multi_service_verification=multi_service_verification,
        browser_e2e_verification=browser_e2e_verification,
        integration_verification=integration_verification,
        files=files,
    )
    if not findings and not stage4_diagnoses:
        return {
            "primary_category": "none",
            "category_counts": {},
            "findings": [],
            "stage4_diagnoses": [],
            "targeted_files": [],
            "can_auto_repair": False,
            "fingerprint": "",
            "summary": "No required verification failures detected.",
        }

    # Priority order for primary root cause
    priority = (
        "security_finding",
        "syntax_error",
        "configuration_error",
        "dependency_error",
        "build_failure",
        "test_failure",
        "runtime_error",
    )
    primary = next((p for p in priority if category_counts.get(p, 0) > 0), (findings[0]["category"] if findings else stage4_diagnoses[0]["failure_category"]))
    can_auto_repair = any(f["can_auto_repair"] for f in findings) or any(
        d["can_auto_repair"] and not d["is_downstream"] for d in stage4_diagnoses
    )
    fp_seed = "|".join(
        sorted(f"{f['category']}:{f['name']}:{f['message'][:120]}" for f in findings)
    )
    fingerprint = hashlib.sha256(fp_seed.encode("utf-8", errors="ignore")).hexdigest()[:20]

    return {
        "primary_category": primary,
        "category_counts": category_counts,
        "findings": findings[:20],
        "stage4_diagnoses": stage4_diagnoses,
        "targeted_files": targeted_files[:15],
        "can_auto_repair": can_auto_repair,
        "fingerprint": fingerprint,
        "summary": (
            f"{len(findings)} failure(s) diagnosed (primary: {primary})"
            + (f"; affected: {', '.join(targeted_files[:5])}" if targeted_files else "")
        ),
    }
