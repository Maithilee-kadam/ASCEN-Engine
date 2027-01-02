import ast
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from sqlalchemy.orm import Session
from app.core.exceptions import (
    AllProvidersFailedError,
    BudgetExceededError,
    ConfigurationError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    QuotaExhaustedError,
    TaskCancelledError,
)
from app.core.logging import logger
from app.database.models import ModelConfiguration, Task, TaskExecutionHistory
from app.integrations.base import ChatMessage, ProviderChatResponse
from app.router.omni_router import (
    OmniRouter,
    RouteAttemptEvent,
    get_active_cooldown,
    mark_cooldown,
    omni_router,
)
from app.router.token_budget import (
    BudgetLimits,
    TokenBudgetService,
    estimate_input_tokens,
    token_budget_service,
)
from app.security.api_keys import mark_dynamic_key_used, use_api_key_user
from app.tasks.events import task_event_bus
from app.tasks.manager import cancellation_registry, task_manager

OutputValidator = Callable[[str], Optional[str]]


@dataclass
class FailureClassification:
    category: str
    strategy: str  # immediate_failover | cooldown_and_failover | abort_cancelled
    cooldown_seconds: float = 0.0
    is_daily_quota: bool = False
    scope_provider: bool = False
    safe_reason: str = "Temporary service issue"


def classify_failure(exc: Exception) -> FailureClassification:
    """Classifies provider, output, and tool failures into explicit recovery strategies."""
    if isinstance(exc, TaskCancelledError):
        return FailureClassification(
            category="cancelled",
            strategy="abort_cancelled",
            safe_reason="Cancelled by user",
        )
    if isinstance(exc, ProviderRateLimitError):
        return FailureClassification(
            category="daily_quota_exhausted" if exc.is_daily_quota else "rate_limit",
            strategy="cooldown_and_failover",
            cooldown_seconds=exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
            is_daily_quota=exc.is_daily_quota,
            scope_provider=exc.scope_provider,
            safe_reason="Usage quota reached" if exc.is_daily_quota else "Rate limit reached",
        )
    if isinstance(exc, ProviderTimeoutError):
        return FailureClassification(
            category="timeout",
            strategy="immediate_failover",
            safe_reason="Request timed out",
        )
    if isinstance(exc, ProviderError):
        code = (exc.error_code or "").lower()
        detail_low = (exc.internal_detail or "").lower()
        if code == "unsupported_model" or "model_not_supported" in detail_low or "http 410" in detail_low or "http 404" in detail_low:
            return FailureClassification(
                category="unsupported_model",
                strategy="cooldown_and_failover",
                cooldown_seconds=21600.0,  # 6h cooldown for known unsupported/deprecated models
                safe_reason="Model unavailable",
            )
        if code == "provider_billing_required":
            return FailureClassification(
                category="billing_required",
                strategy="cooldown_and_failover",
                cooldown_seconds=3600.0,
                safe_reason="Account billing required",
            )
        if code == "provider_auth_error":
            return FailureClassification(
                category="auth_error",
                strategy="cooldown_and_failover",
                cooldown_seconds=1800.0,
                safe_reason="Credential validation failed",
            )
        if code == "empty_content":
            return FailureClassification(
                category="empty_response",
                strategy="immediate_failover",
                safe_reason="Empty response returned",
            )
        if code == "malformed_output":
            return FailureClassification(
                category="malformed_output",
                strategy="immediate_failover",
                safe_reason="Output format was invalid",
            )
        if code == "incomplete_result":
            return FailureClassification(
                category="incomplete_result",
                strategy="immediate_failover",
                safe_reason="Returned output was incomplete",
            )
        if code == "low_quality_output":
            return FailureClassification(
                category="low_quality_output",
                strategy="immediate_failover",
                safe_reason="Returned code output was empty, placeholder, or stub-only",
            )
        if code == "truncated_output":
            return FailureClassification(
                category="truncated_output",
                strategy="immediate_failover",
                safe_reason="Output was truncated before completion",
            )
        if "http 5" in detail_low:
            return FailureClassification(
                category="http_5xx",
                strategy="immediate_failover",
                safe_reason="Upstream server error",
            )
        if any(k in detail_low for k in ("connect", "network", "dns", "reset", "unreachable")):
            return FailureClassification(
                category="connection_error",
                strategy="immediate_failover",
                safe_reason="Connection failed",
            )
        return FailureClassification(
            category="provider_error",
            strategy="immediate_failover",
            safe_reason="Service error occurred",
        )
    return FailureClassification(
        category="tool_error",
        strategy="immediate_failover",
        safe_reason="Step execution error",
    )


_CODE_SOURCE_EXTENSIONS = (
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".go", ".rs", ".php", ".cs", ".vue", ".svelte",
)
_SMALL_CONFIG_FILENAMES = frozenset(
    {
        "requirements.txt", "package.json", "pom.xml",
        "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
        "go.mod", "go.sum", "cargo.toml", "composer.json", "pyproject.toml",
        "tsconfig.json", "jsconfig.json", "vite.config.js", "vite.config.ts",
        "vite.config.mjs", "tailwind.config.js", "tailwind.config.ts",
        "postcss.config.js", "postcss.config.cjs", "next.config.js",
        "next.config.mjs", "next.config.ts", "svelte.config.js",
        "application.properties", "application.yml", "application.yaml",
        ".env.example", ".gitignore", "dockerfile", "docker-compose.yml",
        "docker-compose.yaml", "index.html", "app.html", "__init__.py",
    }
)
_SMALL_CONFIG_EXTENSIONS = (
    ".md", ".markdown", ".txt", ".json", ".toml", ".yml", ".yaml",
    ".xml", ".properties", ".cfg", ".ini", ".env", ".css", ".scss", ".html", ".sql",
)
_BATCH_PLACEHOLDER_RE = re.compile(
    r"(?:"
    r"\bYOUR_CODE_HERE\b"
    r"|\bimplement\s+(?:me|here|this|later)\b"
    r"|\bnot\s+implemented\s+yet\b"
    r"|\braise\s+NotImplementedError\b"
    r"|\bthrow\s+new\s+UnsupportedOperationException\b"
    r"|//\s*\.\.\.\s*(?:existing|rest|other|implement|add more)"
    r"|#\s*\.\.\.\s*(?:existing|rest|other|implement|add more)"
    r"|/\*\s*\.\.\.\s*\*/"
    r"|['\"](?:dummy|mock|fake|test|static|placeholder)-token['\"]"
    r")",
    re.IGNORECASE,
)
_COMMENT_PLACEHOLDER_UPPER_RE = re.compile(r"\b(?:FIXME|XXX)\b|\bTODO\b(?!\s*(?:[,/|]\s*(?:IN[_-]?PROGRESS|DOING|DONE|OPEN|CLOSED)\b|=\s*['\"]))")
_COMMENT_PLACEHOLDER_LOWER_RE = re.compile(
    r"^\s*(?:todo|fixme|xxx)\s*(?::|\(|-\s|\b(?:implement|add|fix|build|replace|handle|remove|finish|update|fill|complete|write|create|wire|hook|check|later|me|this|here)\b)",
    re.IGNORECASE,
)
_HASH_COMMENT_EXTS = (".py", ".sh", ".bash", ".zsh", ".rb", ".pl", ".r")
_HTML_COMMENT_EXTS = (".html", ".htm", ".xml", ".svg", ".vue", ".svelte", ".jsx", ".tsx")
_SLASH_COMMENT_EXTS = (
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".go", ".rs", ".php", ".cs", ".css", ".scss", ".less",
    ".c", ".cpp", ".cc", ".h", ".hpp", ".kt", ".swift", ".dart",
)
_BLOCK_COMMENT_EXTS = _SLASH_COMMENT_EXTS + (".vue", ".svelte")


def _iter_source_comments(content: str, norm_path: str):
    """Yields comment text segments for the given file type (excluding code/strings)."""
    txt = content or ""
    if norm_path.endswith(_HASH_COMMENT_EXTS):
        for m in re.finditer(r"(?m)#([^\n]*)", txt):
            yield m.group(1)
    if norm_path.endswith(".sql"):
        for m in re.finditer(r"(?m)--([^\n]*)", txt):
            yield m.group(1)
    if norm_path.endswith(_SLASH_COMMENT_EXTS) and not norm_path.endswith((".css", ".scss")):
        for m in re.finditer(r"(?m)(?<!:)//([^\n]*)", txt):
            yield m.group(1)
    if norm_path.endswith(_BLOCK_COMMENT_EXTS):
        for m in re.finditer(r"/\*([\s\S]*?)\*/", txt):
            yield m.group(1)
    if norm_path.endswith(_HTML_COMMENT_EXTS):
        for m in re.finditer(r"<!--([\s\S]*?)-->", txt):
            yield m.group(1)


def _find_placeholder_marker(content: str, norm_path: str) -> Optional[str]:
    """Returns matched placeholder text if content contains a real placeholder/stub marker.

    Matches TODO/FIXME/XXX only inside comments (not string literals, enums, identifiers, or CSS vars)
    so domain values like ``status = "todo"``, ``TaskStatus.TODO``, or ``# todo, in_progress, done``
    do not trigger false rejections.
    """
    ph = _BATCH_PLACEHOLDER_RE.search(content or "")
    if ph:
        return ph.group(0).strip()[:40]
    for comment in _iter_source_comments(content or "", norm_path):
        mu = _COMMENT_PLACEHOLDER_UPPER_RE.search(comment)
        if mu:
            return mu.group(0).strip()[:40]
        ml = _COMMENT_PLACEHOLDER_LOWER_RE.search(comment)
        if ml:
            return ml.group(0).strip()[:40]
    return None
_MARKUP_STYLE_SQL_EXTENSIONS = (".html", ".css", ".scss", ".sql")
_MARKUP_JSX_EXTENSIONS = (".jsx", ".tsx", ".html", ".htm", ".vue", ".svelte")
_ESCAPED_JSX_ATTR_RE = re.compile(r'(?:^|[\s<])[A-Za-z_:][A-Za-z0-9_.:-]*\s*=\s*\\"')
_JSONC_EXCLUDED_PREFIXES = ("tsconfig", "jsconfig", ".eslintrc", ".prettierrc", ".babelrc")


def _is_small_config_or_doc_file(path: str) -> bool:
    norm = (path or "").replace("\\", "/").lower()
    name = norm.rsplit("/", 1)[-1]
    if name in _SMALL_CONFIG_FILENAMES:
        return True
    if name.startswith(("docker-compose", ".env", "vite.config.", "tailwind.config.", "postcss.config.")):
        return True
    return name.endswith(_SMALL_CONFIG_EXTENSIONS)


def _strip_comments_for_stub_check(content: str, path: str) -> str:
    txt = content or ""
    if path.lower().endswith(".py"):
        txt = re.sub(r"(?m)^\s*#.*$", "", txt)
        txt = re.sub(r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'', "", txt)
    else:
        txt = re.sub(r"/\*[\s\S]*?\*/", "", txt)
        txt = re.sub(r"(?m)^\s*//.*$", "", txt)
    return txt.strip()


def _check_single_generated_file_quality(path: str, content: str) -> Optional[str]:
    """Returns a failure reason string if a single generated file is empty, placeholder, or stub-only."""
    if not (content or "").strip():
        return "empty_file"
    norm = (path or "").replace("\\", "/").lower()
    is_config_or_doc = _is_small_config_or_doc_file(norm)
    is_source = norm.endswith(_CODE_SOURCE_EXTENSIONS) and not is_config_or_doc
    is_test_file = "/tests/" in f"/{norm}" or norm.rsplit("/", 1)[-1].startswith("test_")

    if is_source and not is_test_file:
        ph = _find_placeholder_marker(content, norm)
        if ph:
            return f"placeholder_or_stub ({ph})"
        code_only = _strip_comments_for_stub_check(content, norm)
        if not code_only or code_only in ("pass", "...", "{}", "return null;", "return;", "null"):
            return "stub_only_file"
        # Universal fast parse & undefined-name gate for Python source files
        if norm.endswith(".py"):
            try:
                ast.parse(content, filename=norm)
            except SyntaxError as exc:
                return f"python_syntax_error (line {exc.lineno}: {exc.msg})"
            from app.sandbox.universal_verifier import _find_python_undefined_names

            undef = _find_python_undefined_names({norm: content})
            if undef:
                return f"python_undefined_name ({undef[0][:80]})"
        # Catch corrupted JSON-escaped quotes in JSX/TSX/Vue/Svelte (e.g. className=\"card\")
        if norm.endswith(_MARKUP_JSX_EXTENSIONS) and _ESCAPED_JSX_ATTR_RE.search(content):
            return "escaped_jsx_attr_quotes"
    elif is_source and is_test_file:
        ph = _find_placeholder_marker(content, norm)
        if ph:
            return f"placeholder_or_stub ({ph})"
        code_only = _strip_comments_for_stub_check(content, norm)
        if not code_only or code_only in ("pass", "..."):
            return "stub_only_file"
        if norm.endswith(".py"):
            try:
                ast.parse(content, filename=norm)
            except SyntaxError as exc:
                return f"python_syntax_error (line {exc.lineno}: {exc.msg})"
    elif is_config_or_doc and not norm.endswith((".md", ".markdown", ".txt")):
        # Config files may legitimately be short; check placeholder markers on markup/style/SQL files.
        if norm.endswith(_MARKUP_STYLE_SQL_EXTENSIONS):
            ph = _find_placeholder_marker(content, norm)
            if ph:
                return f"placeholder_or_stub ({ph})"
        if norm.endswith(_MARKUP_JSX_EXTENSIONS) and _ESCAPED_JSX_ATTR_RE.search(content):
            return "escaped_jsx_attr_quotes"
        if norm.endswith(".json"):
            fname = norm.rsplit("/", 1)[-1]
            if not fname.startswith(_JSONC_EXCLUDED_PREFIXES):
                try:
                    json.loads(content)
                except json.JSONDecodeError as exc:
                    return f"invalid_json (line {exc.lineno}: {exc.msg})"
        if norm.endswith((".css", ".scss")):
            stripped = re.sub(r"/\*[\s\S]*?\*/", "", content).strip()
            if not stripped:
                return "empty_stylesheet"
        elif norm.endswith(".sql"):
            stripped = re.sub(r"/\*[\s\S]*?\*/|--[^\n]*", "", content).strip()
            if not stripped:
                return "stub_only_file"
    return None


def validate_batch_output_quality(
    complete_files: dict[str, str],
    *,
    expected_targets: Optional[list[str]] = None,
    truncated_files: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Validates a generated file batch deterministically against expected targets and quality rules.

    Separates valid files from invalid (empty/stub/placeholder), missing, and truncated files
    so callers can preserve good files in SafeFileStaging and retry ONLY failing targets.
    """
    valid_files: dict[str, str] = {}
    invalid_files: list[dict[str, str]] = []
    for rel_path, content in (complete_files or {}).items():
        issue = _check_single_generated_file_quality(rel_path, content)
        if issue:
            invalid_files.append({"path": rel_path, "reason": issue})
        else:
            valid_files[rel_path] = content

    trunc_list = list(dict.fromkeys(truncated_files or []))
    trunc_set = set(trunc_list)
    expected_list = list(dict.fromkeys(expected_targets or []))
    missing_files = [
        p for p in expected_list if p not in valid_files and p not in trunc_set
        and not any(inv["path"] == p for inv in invalid_files)
    ]
    invalid_paths = [inv["path"] for inv in invalid_files]
    retry_targets = list(dict.fromkeys(trunc_list + invalid_paths + missing_files))
    severe_under_delivery = bool(
        len(expected_list) >= 2
        and len(valid_files) < len(expected_list)
        and (len(valid_files) == 0 or bool(invalid_files))
    )

    error_code: Optional[str] = None
    reason: Optional[str] = None
    if invalid_files:
        error_code = "low_quality_output"
        summary_items = ", ".join(f"{inv['path']} ({inv['reason']})" for inv in invalid_files[:5])
        reason = f"low_quality_output: Invalid/stub file(s): {summary_items}."
    elif trunc_list:
        error_code = "truncated_output"
        reason = f"truncated_output: Unclosed or truncated file section(s): {', '.join(trunc_list[:5])}."
    elif missing_files:
        error_code = "incomplete_result"
        reason = f"incomplete_result: Missing expected file(s): {', '.join(missing_files[:6])}."

    return {
        "valid": not invalid_files and not trunc_list and not missing_files,
        "error_code": error_code,
        "reason": reason,
        "valid_files": valid_files,
        "invalid_files": invalid_files,
        "missing_files": missing_files,
        "truncated_files": trunc_list,
        "retry_targets": retry_targets,
        "severe_under_delivery": severe_under_delivery,
    }


def default_output_validator(
    text: str,
    *,
    expect_files: bool = False,
    expected_targets: Optional[list[str]] = None,
) -> Optional[str]:
    """Returns a failure reason string if output is empty, malformed, incomplete, or low-quality; else None."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "empty_content: Model returned blank output."
    # Detect raw hallucinated tool-call JSON leaking into task step outputs
    if re.search(r'"action"\s*:\s*"[^"]*(?:text2im|dalle)[^"]*"', cleaned, re.IGNORECASE):
        return "malformed_output: Model returned raw tool-call JSON instead of task output."
    if expect_files:
        from app.agent.project_builder import parse_multi_file_output_detailed
        parsed = parse_multi_file_output_detailed(cleaned)
        if not parsed.files:
            return "incomplete_result: Expected structured multi-file output (=== FILE: path ===) but received none."
        if parsed.truncated_files:
            return (
                f"truncated_output: Unclosed or truncated file section(s): "
                f"{', '.join(parsed.truncated_files[:5])}."
            )
        if expected_targets is not None:
            quality = validate_batch_output_quality(
                parsed.complete_files,
                expected_targets=expected_targets,
                truncated_files=parsed.truncated_files,
            )
            if not quality["valid"]:
                return quality["reason"]
    return None


_MAX_PROVENANCE_FILES = 200


def _normalize_provenance_value(value: Any, fallback: str = "unknown") -> str:
    """Returns a bounded, secret-free provider/model/batch identifier."""
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned[:120]
    return fallback


def sanitize_batch_provenance(
    records: Optional[list[Any]],
    *,
    max_entries: int = 40,
) -> list[dict[str, Any]]:
    """Returns bounded, secret-free batch provenance dicts with whitelisted keys only."""
    if not isinstance(records, list):
        return []
    out: list[dict[str, Any]] = []
    for r in records[-max(int(max_entries), 1) :]:
        if not isinstance(r, dict):
            continue
        tok = r.get("tokens_out")
        out.append(
            {
                "batch_key": _normalize_provenance_value(r.get("batch_key")),
                "provider": _normalize_provenance_value(r.get("provider")),
                "model_id": _normalize_provenance_value(r.get("model_id")),
                "tokens_out": int(tok) if isinstance(tok, int) and not isinstance(tok, bool) and tok >= 0 else 0,
                "output_chars": max(int(r.get("output_chars") or 0), 0),
                "finish_reason": (
                    _normalize_provenance_value(r.get("finish_reason"))
                    if r.get("finish_reason") is not None
                    else None
                ),
                "truncated": bool(r.get("truncated")),
                "files_received": max(int(r.get("files_received") or 0), 0),
                "files_expected": max(int(r.get("files_expected") or 0), 0),
            }
        )
    return out


def sanitize_degradation_avoided(
    records: Optional[list[Any]],
    *,
    max_entries: int = 20,
) -> list[dict[str, Any]]:
    """Returns bounded, deduplicated, secret-free degradation-avoidance metadata."""
    if not isinstance(records, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    limit = max(int(max_entries), 1)
    for d in records:
        if not isinstance(d, dict):
            continue
        prov = _normalize_provenance_value(d.get("provider"))
        mdl = _normalize_provenance_value(d.get("model_id"))
        rsn = _normalize_provenance_value(d.get("reason"), fallback="degraded")[:60]
        sig = (prov, mdl, rsn)
        if sig in seen:
            continue
        seen.add(sig)
        rem = d.get("remaining_seconds")
        out.append(
            {
                "provider": prov,
                "model_id": mdl,
                "reason": rsn,
                "remaining_seconds": round(max(float(rem), 0.0), 1) if isinstance(rem, (int, float)) else 0.0,
            }
        )
        if len(out) >= limit:
            break
    return out


def merge_parse_diagnostics(
    existing: Any,
    *,
    batch_key: str,
    rejected_files: Optional[list[dict[str, str]]] = None,
    duplicate_files: Optional[list[str]] = None,
    max_entries: int = 20,
) -> list[dict[str, Any]]:
    """Appends a bounded, secret-free parse diagnostics record (kept separate from batch_quality_issues
    so harmless non-target rejections/duplicates do not distort adaptive batch sizing).
    """
    out: list[dict[str, Any]] = [dict(x) for x in (existing or []) if isinstance(x, dict)]
    rej = [
        {
            "path": _normalize_provenance_value(r.get("path"), fallback="<unknown>")[:120],
            "reason": _normalize_provenance_value(r.get("reason"), fallback="rejected")[:120],
        }
        for r in (rejected_files or [])[:10]
        if isinstance(r, dict)
    ]
    dups = [
        _normalize_provenance_value(d, fallback="")[:120]
        for d in (duplicate_files or [])[:10]
        if isinstance(d, str) and d.strip()
    ]
    if rej or dups:
        out.append(
            {
                "batch_key": _normalize_provenance_value(batch_key),
                "rejected_files": rej,
                "duplicate_files": dups,
            }
        )
    limit = max(int(max_entries), 1)
    return out[-limit:]


def _merge_preserved_checkpoint(
    target: dict[str, Any],
    preserved: dict[str, Any],
) -> dict[str, Any]:
    """Copies non-None preserved step metadata keys onto a newly built checkpoint dict."""
    for key, val in preserved.items():
        if val is not None:
            target[key] = val
    return target


@dataclass
class SafeFileStaging:
    """Task-scoped staging area preserving previous successful file versions
    and preventing a fallback attempt from clobbering unrelated completed files.
    """

    files: dict[str, str] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)
    versions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    provenance: dict[str, dict[str, Any]] = field(default_factory=dict)

    def stage_and_merge(
        self,
        *,
        task_id: str,
        candidate_files: dict[str, str],
        allow_overwrite_other_task: bool = False,
        source_batch: Optional[str] = None,
        source_provider: Optional[str] = None,
        source_model_id: Optional[str] = None,
    ) -> dict[str, Any]:
        accepted: list[str] = []
        skipped_conflicts: list[str] = []
        for rel_path, content in candidate_files.items():
            if not (content or "").strip():
                continue
            existing_owner = self.owners.get(rel_path)
            if existing_owner and existing_owner != task_id and not allow_overwrite_other_task:
                skipped_conflicts.append(rel_path)
                continue
            sha = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
            prev_list = self.versions.setdefault(rel_path, [])
            content_changed = self.files.get(rel_path) != content
            is_new = rel_path not in self.files
            if content_changed:
                prev_list.append(
                    {
                        "version": len(prev_list) + 1,
                        "task_id": task_id,
                        "sha256": sha,
                        "bytes": len(content.encode("utf-8")),
                    }
                )
            self.files[rel_path] = content
            self.owners[rel_path] = task_id
            if (is_new or content_changed or rel_path not in self.provenance) and (
                source_batch is not None or source_provider is not None or source_model_id is not None
            ):
                prev_prov = self.provenance.get(rel_path) or {}
                self.provenance[rel_path] = {
                    "batch_key": _normalize_provenance_value(
                        source_batch, fallback=prev_prov.get("batch_key", "unknown")
                    ),
                    "provider": _normalize_provenance_value(source_provider),
                    "model_id": _normalize_provenance_value(source_model_id),
                    "task_id": str(task_id)[:64],
                    "version": len(prev_list),
                }
            accepted.append(rel_path)
        return {"accepted": accepted, "skipped_conflicts": skipped_conflicts}

    def restore_provenance(self, mapping: Optional[dict[str, Any]]) -> None:
        """Restores previously persisted file provenance without overwriting existing entries."""
        if not isinstance(mapping, dict):
            return
        for rel_path, entry in mapping.items():
            if not isinstance(rel_path, str) or not isinstance(entry, dict):
                continue
            if rel_path in self.provenance or len(self.provenance) >= _MAX_PROVENANCE_FILES:
                continue
            self.provenance[rel_path] = {
                "batch_key": _normalize_provenance_value(entry.get("batch_key")),
                "provider": _normalize_provenance_value(entry.get("provider")),
                "model_id": _normalize_provenance_value(entry.get("model_id")),
                "task_id": _normalize_provenance_value(entry.get("task_id"), fallback="")[:64] or None,
                "version": int(entry.get("version") or 1),
            }

    def export_provenance(self, max_files: int = _MAX_PROVENANCE_FILES) -> dict[str, dict[str, Any]]:
        """Returns a bounded, secret-free copy of per-file provenance."""
        out: dict[str, dict[str, Any]] = {}
        for rel_path in sorted(self.provenance.keys())[: max(int(max_files), 1)]:
            e = self.provenance[rel_path]
            out[rel_path] = {
                "batch_key": _normalize_provenance_value(e.get("batch_key")),
                "provider": _normalize_provenance_value(e.get("provider")),
                "model_id": _normalize_provenance_value(e.get("model_id")),
                "task_id": e.get("task_id"),
                "version": int(e.get("version") or 1),
            }
        return out

    def snapshot(self) -> dict[str, Any]:
        """Captures an immutable-style snapshot of staged files, owners, versions, and provenance for rollback."""
        return {
            "files": dict(self.files),
            "owners": dict(self.owners),
            "versions": {k: [dict(v) for v in vals] for k, vals in self.versions.items()},
            "provenance": {k: dict(v) for k, v in self.provenance.items()},
        }

    def restore(self, snap: dict[str, Any]) -> None:
        """Atomically restores staging state from a prior snapshot."""
        self.files = dict(snap.get("files") or {})
        self.owners = dict(snap.get("owners") or {})
        self.versions = {k: [dict(v) for v in vals] for k, vals in (snap.get("versions") or {}).items()}
        self.provenance = {k: dict(v) for k, v in (snap.get("provenance") or {}).items()}

    def validate_safe_paths(
        self,
        candidate_files: dict[str, str],
        *,
        workspace_root: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Validates repair candidate paths against traversal, symlink escape, .env access, and duplicates."""
        from pathlib import Path

        rejected: dict[str, str] = {}
        seen_norm: set[str] = set()
        resolved_root = Path(workspace_root).resolve() if workspace_root is not None else None
        for raw_path in candidate_files.keys():
            p = str(raw_path or "")
            norm = p.replace("\\", "/")
            if not norm or "\x00" in norm:
                rejected[p] = "empty_or_null_path"
                continue
            if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
                rejected[p] = "absolute_path_forbidden"
                continue
            parts = [seg for seg in norm.split("/") if seg]
            if any(seg == ".." for seg in parts):
                rejected[p] = "path_traversal_forbidden"
                continue
            low_name = parts[-1].lower() if parts else ""
            if low_name == ".env" or low_name.startswith(".env."):
                if low_name not in (".env.example", ".env.sample", ".env.template"):
                    rejected[p] = "env_file_forbidden"
                    continue
            if (
                low_name in ("id_rsa", "id_ed25519", "credentials.json", "secrets.json", "ascen_engine.db")
                or low_name.endswith((".pem", ".key", ".p12", ".pfx"))
            ):
                rejected[p] = "protected_secret_file_forbidden"
                continue
            canon = "/".join(parts)
            if canon in seen_norm:
                rejected[p] = "duplicate_path_modification"
                continue
            seen_norm.add(canon)
            if resolved_root is not None:
                cand_path = resolved_root / canon
                if cand_path.is_symlink():
                    rejected[p] = "symlink_escape_forbidden"
                    continue
                try:
                    cand_resolved = cand_path.resolve()
                    cand_resolved.relative_to(resolved_root)
                except ValueError:
                    rejected[p] = "workspace_boundary_escape"
                    continue
                # Check any existing ancestor directory inside workspace_root for symlink escape
                cur = cand_path.parent
                escaped = False
                while cur != resolved_root and len(cur.parts) >= len(resolved_root.parts):
                    if cur.is_symlink():
                        escaped = True
                        break
                    cur = cur.parent
                if escaped:
                    rejected[p] = "symlink_ancestor_escape"
                    continue
        return {"ok": not rejected, "rejected": rejected}

    def apply_atomic_repair_batch(
        self,
        *,
        task_id: str,
        candidate_files: dict[str, str],
        workspace_root: Optional[Any] = None,
        source_batch: Optional[str] = None,
        source_provider: Optional[str] = None,
        source_model_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Validates all candidate repair paths and stages them atomically (zero partial application)."""
        check = self.validate_safe_paths(candidate_files, workspace_root=workspace_root)
        if not check["ok"]:
            return {
                "applied": False,
                "accepted": [],
                "rejected": check["rejected"],
                "snapshot": None,
            }
        snap = self.snapshot()
        res = self.stage_and_merge(
            task_id=task_id,
            candidate_files=candidate_files,
            allow_overwrite_other_task=True,
            source_batch=source_batch,
            source_provider=source_provider,
            source_model_id=source_model_id,
        )
        return {
            "applied": True,
            "accepted": res["accepted"],
            "rejected": {},
            "snapshot": snap,
        }

    def manifest(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for p in sorted(self.files.keys()):
            entry: dict[str, Any] = {
                "path": p,
                "owner_task_id": self.owners.get(p),
                "version": len(self.versions.get(p) or []),
                "bytes": len(self.files[p].encode("utf-8")),
            }
            prov = self.provenance.get(p)
            if prov:
                entry["batch_key"] = prov.get("batch_key")
                entry["provider"] = prov.get("provider")
                entry["model_id"] = prov.get("model_id")
            items.append(entry)
        return items


def build_persistent_checkpoint(
    *,
    original_request: str,
    parent_task_id: Optional[str],
    task_id: str,
    step_key: str,
    plan_steps: list[dict[str, Any]],
    completed_subtasks: list[str],
    remaining_work: list[str],
    dependencies: list[str],
    staged_manifest: list[dict[str, Any]],
    previous_failure_reason: Optional[str],
    attempt: int,
    recovery_active: bool,
) -> dict[str, Any]:
    """Builds a secret-free persistent checkpoint saved before each model attempt."""
    return {
        "original_request": (original_request or "")[:1000],
        "parent_task_id": parent_task_id,
        "task_id": task_id,
        "step_key": step_key,
        "plan_steps": plan_steps,
        "completed_subtasks": list(completed_subtasks),
        "remaining_work": list(remaining_work),
        "dependencies": list(dependencies),
        "generated_files": staged_manifest,
        "previous_failure_reason": previous_failure_reason,
        "attempt": attempt,
        "recovery_active": recovery_active,
    }


def recover_unfinished_tasks(db: Session) -> int:
    """Called on backend startup: marks any interrupted `running` autonomous tasks
    as resumable `failed` while preserving all completed subtasks, checkpoints, and files.
    """
    stuck = (
        db.query(Task)
        .filter(Task.status == "running")
        .all()
    )
    recovered = 0
    for task in stuck:
        task.status = "failed"
        task.error_message = (
            "Task was interrupted by a server restart. Use Resume to continue from the last completed checkpoint."
        )
        cp = dict(task.checkpoint_json or {})
        cp["interrupted_by_restart"] = True
        cp["recovery_active"] = False
        task.checkpoint_json = cp
        db.add(
            TaskExecutionHistory(
                task_id=task.id,
                event_type="restart_recovery_pending",
                status="failed",
                message="Interrupted by server restart; ready to resume from checkpoint.",
                checkpoint_json=cp,
            )
        )
        recovered += 1
    if recovered:
        db.commit()
        logger.warning(f"Startup recovery flagged {recovered} interrupted task(s) as resumable.")
    return recovered


_DEGRADATION_CATEGORIES = frozenset(
    {
        "timeout",
        "empty_response",
        "incomplete_result",
        "truncated_output",
        "under_generated",
        "low_quality_output",
    }
)
_DEGRADATION_THRESHOLD = 2
_DEGRADATION_WINDOW_SECONDS = 300.0
_DEGRADATION_COOLDOWN_SECONDS = 60.0
_DEGRADATION_MAX_ENTRIES = 200
_DEGRADATION_MAX_EVENTS_PER_KEY = 10


def is_under_generated_code_batch(
    *,
    files_received: int,
    files_expected: int,
    tokens_out: Optional[int],
    min_tokens: int = 150,
) -> bool:
    """Returns True only when a multi-file batch severely under-delivers with low token output.

    An isolated 1-file short valid response never qualifies as under-generated.
    """
    if files_expected < 2 or files_received >= files_expected:
        return False
    if tokens_out is None or isinstance(tokens_out, bool) or tokens_out <= 0:
        return False
    return int(tokens_out) < int(min_tokens)


class ModelDegradationTracker:
    """Bounded, thread-safe in-memory per-(provider, model_id) quality & degradation tracker.

    Never tracks provider-wide state alone, never penalizes permanently, and exposes
    only secret-free metadata.
    """

    def __init__(
        self,
        *,
        threshold: int = _DEGRADATION_THRESHOLD,
        window_seconds: float = _DEGRADATION_WINDOW_SECONDS,
        cooldown_seconds: float = _DEGRADATION_COOLDOWN_SECONDS,
        max_entries: int = _DEGRADATION_MAX_ENTRIES,
    ) -> None:
        self.threshold = max(int(threshold), 1)
        self.window_seconds = max(float(window_seconds), 10.0)
        self.cooldown_seconds = min(max(float(cooldown_seconds), 30.0), 600.0)
        self.max_entries = max(int(max_entries), 10)
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}

    def _key(self, provider: str, model_id: str) -> tuple[str, str]:
        return (
            _normalize_provenance_value(provider),
            _normalize_provenance_value(model_id),
        )

    def _prune_entry_locked(self, entry: dict[str, Any], now: float) -> None:
        cutoff = now - self.window_seconds
        events = [(ts, r) for ts, r in (entry.get("events") or []) if ts >= cutoff]
        entry["events"] = events[-_DEGRADATION_MAX_EVENTS_PER_KEY:]
        if float(entry.get("cooldown_until") or 0.0) <= now:
            entry["cooldown_until"] = 0.0
            entry["cooldown_reason"] = None

    def _evict_if_needed_locked(self, now: float) -> None:
        # First drop entries with no active cooldown and no recent events
        for k in list(self._entries.keys()):
            e = self._entries[k]
            self._prune_entry_locked(e, now)
            if not e["events"] and float(e["cooldown_until"] or 0.0) <= now:
                self._entries.pop(k, None)
        if len(self._entries) <= self.max_entries:
            return
        # Evict oldest-updated entries to stay strictly bounded
        ordered = sorted(
            self._entries.items(),
            key=lambda kv: float(kv[1].get("last_updated") or 0.0),
        )
        for k, _ in ordered[: len(self._entries) - self.max_entries]:
            self._entries.pop(k, None)

    def record_failure(
        self,
        provider: str,
        model_id: str,
        reason: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        norm_reason = str(reason or "").strip().lower()
        if norm_reason not in _DEGRADATION_CATEGORIES:
            return None
        ts = float(time.time() if now is None else now)
        key = self._key(provider, model_id)
        with self._lock:
            entry = self._entries.setdefault(
                key,
                {
                    "events": [],
                    "cooldown_until": 0.0,
                    "cooldown_reason": None,
                    "cooldown_count": 0,
                    "last_updated": ts,
                },
            )
            self._prune_entry_locked(entry, ts)
            entry["events"].append((ts, norm_reason))
            entry["events"] = entry["events"][-_DEGRADATION_MAX_EVENTS_PER_KEY:]
            entry["last_updated"] = ts
            triggered = False
            if len(entry["events"]) >= self.threshold:
                entry["cooldown_until"] = ts + self.cooldown_seconds
                entry["cooldown_reason"] = norm_reason
                entry["cooldown_count"] = int(entry.get("cooldown_count") or 0) + 1
                triggered = True
            self._evict_if_needed_locked(ts)
            remaining = max(float(entry["cooldown_until"]) - ts, 0.0)
            snap = {
                "provider": key[0],
                "model_id": key[1],
                "cooldown_active": remaining > 0,
                "remaining_seconds": round(remaining, 2),
                "reason": entry.get("cooldown_reason") or norm_reason,
                "recent_failure_count": len(entry["events"]),
            }
        if triggered:
            logger.warning(
                f"ModelDegradation cooldown set [{key[0]}/{key[1]}] "
                f"reason={norm_reason} failures={snap['recent_failure_count']} ttl={int(self.cooldown_seconds)}s"
            )
        return snap

    def record_success(
        self,
        provider: str,
        model_id: str,
        *,
        under_generated: bool = False,
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        if under_generated:
            return self.record_failure(provider, model_id, "under_generated", now=now)
        ts = float(time.time() if now is None else now)
        key = self._key(provider, model_id)
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return None
            self._prune_entry_locked(entry, ts)
            # Clear failure streak only when not actively cooling down
            if float(entry.get("cooldown_until") or 0.0) <= ts:
                self._entries.pop(key, None)
            else:
                entry["events"] = []
                entry["last_updated"] = ts
        return None

    def get_cooldown(
        self,
        provider: str,
        model_id: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        ts = float(time.time() if now is None else now)
        key = self._key(provider, model_id)
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return None
            self._prune_entry_locked(entry, ts)
            until = float(entry.get("cooldown_until") or 0.0)
            if until <= ts:
                if not entry["events"]:
                    self._entries.pop(key, None)
                return None
            return {
                "provider": key[0],
                "model_id": key[1],
                "reason": entry.get("cooldown_reason") or "degraded",
                "remaining_seconds": round(until - ts, 2),
                "recent_failure_count": len(entry["events"]),
            }

    def is_degraded(
        self,
        provider: str,
        model_id: str,
        *,
        now: Optional[float] = None,
    ) -> bool:
        return self.get_cooldown(provider, model_id, now=now) is not None

    def get_status(
        self,
        provider: str,
        model_id: str,
        *,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        """Returns safe thread-safe health status for a specific (provider, model_id)."""
        ts = float(time.time() if now is None else now)
        key = self._key(provider, model_id)
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return {
                    "provider": key[0],
                    "model_id": key[1],
                    "cooldown_active": False,
                    "recent_failure_count": 0,
                    "reason": None,
                    "remaining_seconds": 0.0,
                }
            self._prune_entry_locked(entry, ts)
            until = float(entry.get("cooldown_until") or 0.0)
            active = until > ts
            if not active and not entry["events"]:
                self._entries.pop(key, None)
                return {
                    "provider": key[0],
                    "model_id": key[1],
                    "cooldown_active": False,
                    "recent_failure_count": 0,
                    "reason": None,
                    "remaining_seconds": 0.0,
                }
            last_reason = entry.get("cooldown_reason") or (
                entry["events"][-1][1] if entry["events"] else None
            )
            return {
                "provider": key[0],
                "model_id": key[1],
                "cooldown_active": active,
                "recent_failure_count": len(entry["events"]),
                "reason": last_reason,
                "remaining_seconds": round(max(until - ts, 0.0), 2),
            }

    def get_snapshot(self, *, now: Optional[float] = None) -> list[dict[str, Any]]:
        ts = float(time.time() if now is None else now)
        out: list[dict[str, Any]] = []
        with self._lock:
            for key in list(self._entries.keys()):
                entry = self._entries[key]
                self._prune_entry_locked(entry, ts)
                until = float(entry.get("cooldown_until") or 0.0)
                if until > ts:
                    out.append(
                        {
                            "provider": key[0],
                            "model_id": key[1],
                            "reason": entry.get("cooldown_reason") or "degraded",
                            "remaining_seconds": round(until - ts, 2),
                            "recent_failure_count": len(entry["events"]),
                        }
                    )
                elif not entry["events"]:
                    self._entries.pop(key, None)
        return out

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


model_degradation_tracker = ModelDegradationTracker()


_LIGHTWEIGHT_MODEL_RE = re.compile(
    r"(?:flash[-_]?lite|\blite\b|\bnano\b|\bmini\b|\btiny\b|\bsmall\b|\b[1378]b\b)",
    re.IGNORECASE,
)


def is_lightweight_coding_model(model_id: Optional[str]) -> bool:
    """Returns True for small/lite models that under-generate on large multi-file batches."""
    if not model_id:
        return False
    return bool(_LIGHTWEIGHT_MODEL_RE.search(str(model_id)))


def compute_adaptive_batch_size(
    provider: Optional[str] = None,
    model_id: Optional[str] = None,
    *,
    default_max: int = 6,
    degraded_min: int = 2,
    caution_size: int = 3,
    max_files_cap: Optional[int] = None,
    tracker: Optional[ModelDegradationTracker] = None,
    batch_provenance: Optional[list[dict[str, Any]]] = None,
    batch_quality_issues: Optional[list[dict[str, Any]]] = None,
    now: Optional[float] = None,
) -> int:
    """Deterministically selects batch size in [degraded_min, default_max].

    - Returns default_max (6) when no degradation or quality-issue data exists.
    - Returns degraded_min (2) when the model is on cooldown or has >= 2 recent
      degradation/truncation/quality/under-generation signals.
    - Returns caution_size (3) when the model has 1 recent failure, truncation,
      under-delivery, or quality issue.
    - Applies optional ``max_files_cap`` when the caller wants a tighter ceiling
      (e.g. lightweight coding models generating full-stack files).
    """
    hi = max(int(default_max), 1)
    if max_files_cap is not None:
        hi = min(hi, max(int(max_files_cap), 1))
    lo = max(min(int(degraded_min), hi), 1)
    mid = max(min(int(caution_size), hi), lo)
    active_tracker = tracker if tracker is not None else model_degradation_tracker

    signals = 0
    in_cooldown = False

    if provider and model_id:
        st = active_tracker.get_status(provider, model_id, now=now)
        if st["cooldown_active"]:
            in_cooldown = True
        signals += int(st["recent_failure_count"] or 0)

    for rec in (batch_provenance or [])[-6:]:
        if not isinstance(rec, dict):
            continue
        if provider and model_id:
            if rec.get("provider") != provider or rec.get("model_id") != model_id:
                continue
        f_exp = int(rec.get("files_expected") or 0)
        f_rec = int(rec.get("files_received") or 0)
        t_out = rec.get("tokens_out")
        if rec.get("truncated"):
            signals += 1
        elif f_exp >= 2 and f_rec < f_exp:
            signals += 1
        elif f_exp >= 2 and isinstance(t_out, int) and 0 < t_out < 300:
            signals += 1

    if batch_quality_issues:
        # Weight only recent quality issues relevant to current step
        signals += min(len(batch_quality_issues[-4:]), 2)

    if in_cooldown or signals >= 2:
        return lo
    if signals == 1:
        return mid
    return hi


class TaskFailoverEngine:
    """Multi-model task-level failover coordinator.

    Uses the existing OmniRouter & dynamic DB model registry, never hardcodes
    models, enforces capability permissions & ALLOW_PAID_FALLBACK=false, persists
    checkpoints BEFORE every model attempt, validates output completeness, and
    forwards preserved task context + previous failure reason to fallback models.
    """

    def __init__(
        self,
        router: Optional[OmniRouter] = None,
        budget: Optional[TokenBudgetService] = None,
    ) -> None:
        self.router = router or omni_router
        self.budget = budget or token_budget_service

    def _select_candidates(
        self, db: Session, capability: str, user_id: Optional[str] = None
    ) -> tuple[list[ModelConfiguration], bool, bool, bool]:
        eligible, had_configured, had_quota, had_rate = self.router._select_eligible(
            db, capability, user_id=user_id
        )
        seen: set[tuple[str, str]] = {(c.provider, c.model_id) for c in eligible}
        if capability in ("reasoning", "code"):
            chat_eligible, c2, q2, r2 = self.router._select_eligible(
                db, "chat", user_id=user_id
            )
            had_configured = had_configured or c2
            had_quota = had_quota or q2
            had_rate = had_rate or r2
            for cfg in chat_eligible:
                pair = (cfg.provider, cfg.model_id)
                if pair not in seen:
                    eligible.append(cfg)
                    seen.add(pair)
        return eligible, had_configured, had_quota, had_rate

    def _record_attempt_failure(
        self,
        db: Session,
        *,
        cfg: ModelConfiguration,
        capability: str,
        user_id: str,
        conversation_id: Optional[str],
        task_id: str,
        error_code: str,
        is_recovery: bool,
        step_key: str,
        attempt_num: int,
        strategy: str,
        cooldown_seconds: float = 0.0,
        is_daily_quota: bool = False,
        scope_provider: bool = False,
        record_degradation: bool = True,
    ) -> None:
        """Shared failure cooldown, degradation tracking, usage telemetry, and warning log helper."""
        if strategy == "cooldown_and_failover" and cooldown_seconds > 0:
            mark_cooldown(
                cfg.provider,
                cfg.model_id,
                cooldown_seconds,
                is_daily_quota=is_daily_quota,
                scope_provider=scope_provider,
            )
        if record_degradation and error_code in _DEGRADATION_CATEGORIES:
            model_degradation_tracker.record_failure(cfg.provider, cfg.model_id, error_code)
        self.router.tracker.record(
            db,
            provider=cfg.provider,
            model_id=cfg.model_id,
            capability=capability,
            tier=cfg.tier,
            user_id=user_id,
            conversation_id=conversation_id,
            task_id=task_id,
            tokens_in=0,
            tokens_out=0,
            tokens_thinking=0,
            tokens_cached=0,
            success=False,
            error_code=error_code,
            was_fallback=is_recovery,
        )
        logger.warning(
            f"TaskFailover [{step_key}] {cfg.provider}/{cfg.model_id} "
            f"category={error_code} strategy={strategy} attempt={attempt_num}"
        )

    async def execute_step_with_failover(
        self,
        db: Session,
        *,
        task_obj: Task,
        parent_task: Optional[Task],
        user_id: str,
        capability: str,
        system_prompt: str,
        user_prompt: str,
        original_request: str,
        plan_steps: list[dict[str, Any]],
        completed_subtasks: list[str],
        remaining_work: list[str],
        staging: SafeFileStaging,
        max_tokens: int = 1800,
        temperature: float = 0.5,
        output_validator: Optional[OutputValidator] = None,
        failover_on_truncation: bool = True,
        budget_limits: Optional[BudgetLimits] = None,
        turn_scope: Optional[str] = None,
        turn_scope_used: int = 0,
        max_turns_per_scope: Optional[int] = None,
        exclude_pairs: Optional[set[tuple[str, str]]] = None,
        deprioritize_pairs: Optional[set[tuple[str, str]]] = None,
        expected_files: int = 0,
        strip_root_prefix: Optional[str] = None,
    ) -> ProviderChatResponse:
        eligible, had_configured, had_quota, had_rate = self._select_candidates(
            db, capability, user_id=user_id
        )
        if not eligible:
            self.router._raise_if_none(capability, had_configured, had_quota, had_rate)

        # Apply explicit exclusions safely (never drop all candidates if no alternative exists)
        excluded_set = set(exclude_pairs or ())
        if excluded_set:
            non_excluded = [c for c in eligible if (c.provider, c.model_id) not in excluded_set]
            if non_excluded:
                eligible = non_excluded

        # Build soft deprioritization set from explicit args, active degradation cooldowns,
        # and (for continuation/repair calls) degraded/truncated source models in provenance.
        soft_deprioritize: set[tuple[str, str]] = set(deprioritize_pairs or ())
        degradation_avoided: list[dict[str, Any]] = []
        seen_avoided: set[tuple[str, str]] = set()
        prompt_text = user_prompt or ""
        is_cont_or_repair = (
            prompt_text.startswith("CONTINUATION FOR:")
            or "repair attempt" in prompt_text.lower()
        )
        existing_cp = task_obj.checkpoint_json if isinstance(task_obj.checkpoint_json, dict) else {}
        preserved_meta = {
            k: existing_cp.get(k)
            for k in (
                "batch_provenance",
                "file_provenance",
                "batch_quality_issues",
                "completed_batches",
                "parse_diagnostics",
            )
            if existing_cp.get(k) is not None
        }
        preserved_batch_prov = preserved_meta.get("batch_provenance")
        provenance_bad_pairs: set[tuple[str, str]] = set()
        if is_cont_or_repair:
            for rec in preserved_batch_prov or []:
                if not isinstance(rec, dict):
                    continue
                pair = (
                    _normalize_provenance_value(rec.get("provider")),
                    _normalize_provenance_value(rec.get("model_id")),
                )
                if pair[0] == "unknown" or pair[1] == "unknown":
                    continue
                if model_degradation_tracker.is_degraded(pair[0], pair[1]):
                    provenance_bad_pairs.add(pair)
            soft_deprioritize.update(provenance_bad_pairs)

        healthy_candidates: list[ModelConfiguration] = []
        deprioritized_candidates: list[ModelConfiguration] = []
        for cfg_cand in eligible:
            pair = (cfg_cand.provider, cfg_cand.model_id)
            deg_info = model_degradation_tracker.get_cooldown(pair[0], pair[1])
            if deg_info is not None or pair in soft_deprioritize:
                deprioritized_candidates.append(cfg_cand)
                if pair not in seen_avoided:
                    seen_avoided.add(pair)
                    if deg_info is not None:
                        degradation_avoided.append(deg_info)
                    else:
                        degradation_avoided.append(
                            {
                                "provider": pair[0],
                                "model_id": pair[1],
                                "reason": "source_model_avoided" if pair in provenance_bad_pairs else "deprioritized",
                                "remaining_seconds": 0.0,
                            }
                        )
            else:
                healthy_candidates.append(cfg_cand)
        # Prefer healthy eligible models first; keep degraded models as safe last-resort fallback
        if healthy_candidates:
            eligible = healthy_candidates + deprioritized_candidates
        else:
            # No healthy alternative available: preserve normal fallback behavior
            eligible = deprioritized_candidates

        step_key = str((task_obj.context_json or {}).get("key") or task_obj.id[:8])
        last_error: Optional[Exception] = None
        last_reason: Optional[str] = None
        attempt_num = 0
        attempted_pairs: set[tuple[str, str]] = set()

        # Check & reserve conservative input estimate + capped output tokens and 1 logical
        # turn before any failover attempt (never triggers paid fallback).
        preflight_messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_prompt),
        ]
        reserve_kwargs: dict[str, Any] = {
            "user_id": user_id,
            "task_id": task_obj.id,
            "estimated_input_tokens": estimate_input_tokens(preflight_messages),
            "requested_max_output_tokens": max_tokens,
            "reserve_turn": True,
        }
        if budget_limits is not None:
            reserve_kwargs["limits"] = budget_limits
        if turn_scope is not None:
            reserve_kwargs["turn_scope"] = turn_scope
            reserve_kwargs["turn_scope_used"] = turn_scope_used
            reserve_kwargs["max_turns_per_scope"] = max_turns_per_scope
        reservation = self.budget.check_and_reserve(db, **reserve_kwargs)
        effective_max_tokens = reservation.effective_max_output_tokens or max_tokens
        try:
            for idx, cfg in enumerate(eligible):
                # Cooperative user cancellation check before every attempt
                if cancellation_registry.is_cancelled(task_obj.id) or (
                    parent_task and cancellation_registry.is_cancelled(parent_task.id)
                ):
                    raise TaskCancelledError()

                pair = (cfg.provider, cfg.model_id)
                if pair in attempted_pairs:
                    continue

                cooldown = get_active_cooldown(cfg.provider, cfg.model_id)
                if cooldown is not None:
                    rem_sec, reason = cooldown
                    logger.info(
                        f"TaskFailover skipped {cfg.provider}/{cfg.model_id}: "
                        f"cooldown active ({int(rem_sec)}s, reason={reason})."
                    )
                    continue

                provider = self.router.registry.get(cfg.provider)
                if provider is None:
                    continue

                attempt_num += 1
                attempted_pairs.add(pair)
                is_recovery = attempt_num > 1

                # 1. Persist complete secret-free checkpoint BEFORE calling the model
                checkpoint = build_persistent_checkpoint(
                    original_request=original_request,
                    parent_task_id=parent_task.id if parent_task else None,
                    task_id=task_obj.id,
                    step_key=step_key,
                    plan_steps=plan_steps,
                    completed_subtasks=completed_subtasks,
                    remaining_work=remaining_work,
                    dependencies=list(task_obj.dependencies or []),
                    staged_manifest=staging.manifest(),
                    previous_failure_reason=last_reason,
                    attempt=attempt_num,
                    recovery_active=is_recovery,
                )
                task_obj.checkpoint_json = checkpoint
                db.commit()

                task_manager.add_history(
                    db,
                    task_id=task_obj.id,
                    event_type="task_recovery_attempt" if is_recovery else "task_model_attempt",
                    status="running",
                    message=(
                        f"Automatic recovery attempt {attempt_num}."
                        if is_recovery
                        else f"Executing step (attempt {attempt_num})."
                    ),
                    provider_internal=cfg.provider,
                    model_internal=cfg.model_id,
                    attempt=attempt_num,
                    checkpoint_json=checkpoint,
                )

                # Notify UI cleanly during automatic recovery (NO provider/model names!)
                if is_recovery:
                    await task_event_bus.broadcast(
                        user_id,
                        "task_recovery",
                        {
                            "task_id": task_obj.id,
                            "parent_task_id": parent_task.id if parent_task else None,
                            "status": "recovering",
                            "message": "Automatically recovering this step from the last checkpoint...",
                        },
                    )

                # 2. Enrich prompt with recovery continuation context when failing over
                effective_prompt = user_prompt
                if is_recovery and last_reason:
                    staged_list = ", ".join(m["path"] for m in staging.manifest()[:20]) or "none yet"
                    effective_prompt = (
                        f"[Recovery context: A previous attempt could not finish ({last_reason}). "
                        f"Completed subtasks: {', '.join(completed_subtasks) or 'none'}. "
                        f"Existing saved files (do NOT overwrite unrelated files): {staged_list}. "
                        "Continue and complete ONLY the current step cleanly.]\n\n"
                        f"{user_prompt}"
                    )

                try:
                    with use_api_key_user(user_id):
                        response = await provider.generate_chat(
                            messages=[
                                ChatMessage(role="system", content=system_prompt),
                                ChatMessage(role="user", content=effective_prompt),
                            ],
                            model_id=cfg.model_id,
                            timeout_seconds=cfg.timeout_seconds,
                            temperature=temperature,
                            max_tokens=effective_max_tokens,
                        )

                    # Re-check cancellation after network call returns
                    if cancellation_registry.is_cancelled(task_obj.id) or (
                        parent_task and cancellation_registry.is_cancelled(parent_task.id)
                    ):
                        raise TaskCancelledError()

                    # 3. Detect provider-level truncation (finish_reason/raw_metadata) BEFORE accepting
                    from app.agent.project_builder import (
                        is_response_truncated,
                        parse_multi_file_output_detailed,
                    )
                    resp_meta = getattr(response, "raw_metadata", None) or {}
                    meta_truncated, meta_trunc_reason = is_response_truncated(
                        response.content,
                        resp_meta,
                        expect_files=False,
                    )
                    actual_prov = _normalize_provenance_value(
                        getattr(response, "provider", None) or cfg.provider
                    )
                    actual_model = _normalize_provenance_value(
                        getattr(response, "model_id", None) or cfg.model_id
                    )
                    if meta_truncated:
                        parsed_partial = parse_multi_file_output_detailed(
                            response.content,
                            strip_root_prefix=strip_root_prefix,
                        )
                        trunc_files_list = list(parsed_partial.truncated_files)
                        preserved_paths: list[str] = []
                        trunc_quality_invalid: list[dict[str, str]] = []
                        trunc_quality_reason: Optional[str] = None
                        if parsed_partial.complete_files:
                            # If provider hit max_tokens, also exclude the very last section
                            # because it may have ended mid-statement even without an open fence.
                            all_parsed_keys = list(parsed_partial.files.keys())
                            last_key = all_parsed_keys[-1] if all_parsed_keys else None
                            safe_complete = {
                                p: c
                                for p, c in parsed_partial.complete_files.items()
                                if p != last_key or not parsed_partial.unclosed_tail
                            }
                            if parsed_partial.unclosed_tail is False and last_key in safe_complete:
                                safe_complete.pop(last_key, None)
                                if last_key and last_key not in trunc_files_list:
                                    trunc_files_list.append(last_key)
                            if safe_complete:
                                trunc_quality = validate_batch_output_quality(
                                    safe_complete,
                                    expected_targets=None,
                                    truncated_files=trunc_files_list,
                                )
                                trunc_quality_invalid = list(trunc_quality["invalid_files"])
                                trunc_quality_reason = trunc_quality["reason"]
                                if trunc_quality["valid_files"]:
                                    merge_res = staging.stage_and_merge(
                                        task_id=task_obj.id,
                                        candidate_files=trunc_quality["valid_files"],
                                        allow_overwrite_other_task=False,
                                        source_batch=turn_scope or step_key,
                                        source_provider=actual_prov,
                                        source_model_id=actual_model,
                                    )
                                    preserved_paths = list(merge_res.get("accepted") or [])
                        trunc_cp = _merge_preserved_checkpoint(dict(checkpoint), preserved_meta)
                        trunc_cp["provider"] = actual_prov
                        trunc_cp["model_id"] = actual_model
                        trunc_cp["output_chars"] = len(response.content or "")
                        trunc_cp["tokens_out"] = response.tokens_out
                        trunc_cp["truncated"] = True
                        trunc_cp["finish_reason"] = resp_meta.get("finish_reason")
                        trunc_cp["truncated_files"] = trunc_files_list
                        trunc_cp["staged_manifest"] = staging.manifest()
                        trunc_cp["file_provenance"] = staging.export_provenance()
                        if trunc_quality_invalid:
                            prev_qi = list(trunc_cp.get("batch_quality_issues") or [])
                            prev_qi.append(
                                {
                                    "batch_key": turn_scope or step_key,
                                    "error_code": "low_quality_output",
                                    "reason": trunc_quality_reason,
                                    "invalid_files": trunc_quality_invalid,
                                    "missing_files": [],
                                    "severe_under_delivery": False,
                                }
                            )
                            trunc_cp["batch_quality_issues"] = prev_qi[-20:]
                        merged_diag = merge_parse_diagnostics(
                            trunc_cp.get("parse_diagnostics"),
                            batch_key=turn_scope or step_key,
                            rejected_files=parsed_partial.rejected_files,
                            duplicate_files=parsed_partial.duplicate_files,
                        )
                        if merged_diag:
                            trunc_cp["parse_diagnostics"] = merged_diag
                        if degradation_avoided:
                            trunc_cp["degradation_avoided"] = list(degradation_avoided)
                        task_obj.checkpoint_json = trunc_cp
                        db.commit()
                        model_degradation_tracker.record_failure(
                            cfg.provider, cfg.model_id, "truncated_output"
                        )
                        trunc_exc = ProviderError(
                            error_code="truncated_output",
                            internal_detail=(
                                f"{cfg.provider}/{cfg.model_id} {meta_trunc_reason}; "
                                f"preserved={len(preserved_paths)} truncated={trunc_files_list[:5]}"
                            ),
                            retryable=False,
                        )
                        if not failover_on_truncation:
                            self._record_attempt_failure(
                                db,
                                cfg=cfg,
                                capability=capability,
                                user_id=user_id,
                                conversation_id=task_obj.conversation_id,
                                task_id=task_obj.id,
                                error_code="truncated_output",
                                is_recovery=is_recovery,
                                step_key=step_key,
                                attempt_num=attempt_num,
                                strategy="targeted_continuation",
                                record_degradation=False,
                            )
                            raise trunc_exc
                        raise trunc_exc

                    # 4. Validate response completeness/format BEFORE accepting
                    val_err = (
                        output_validator(response.content)
                        if output_validator
                        else default_output_validator(response.content)
                    )
                    if val_err:
                        err_code = val_err.split(":", 1)[0].strip() if ":" in val_err else "malformed_output"
                        if err_code == "truncated_output":
                            parsed_partial = parse_multi_file_output_detailed(
                                response.content,
                                strip_root_prefix=strip_root_prefix,
                            )
                            trunc_quality_invalid: list[dict[str, str]] = []
                            trunc_quality_reason: Optional[str] = None
                            if parsed_partial.complete_files:
                                trunc_quality = validate_batch_output_quality(
                                    parsed_partial.complete_files,
                                    expected_targets=None,
                                    truncated_files=parsed_partial.truncated_files,
                                )
                                trunc_quality_invalid = list(trunc_quality["invalid_files"])
                                trunc_quality_reason = trunc_quality["reason"]
                                if trunc_quality["valid_files"]:
                                    staging.stage_and_merge(
                                        task_id=task_obj.id,
                                        candidate_files=trunc_quality["valid_files"],
                                        allow_overwrite_other_task=False,
                                        source_batch=turn_scope or step_key,
                                        source_provider=actual_prov,
                                        source_model_id=actual_model,
                                    )
                            trunc_cp = _merge_preserved_checkpoint(dict(checkpoint), preserved_meta)
                            trunc_cp["provider"] = actual_prov
                            trunc_cp["model_id"] = actual_model
                            trunc_cp["output_chars"] = len(response.content or "")
                            trunc_cp["tokens_out"] = response.tokens_out
                            trunc_cp["finish_reason"] = resp_meta.get("finish_reason")
                            trunc_cp["truncated"] = True
                            trunc_cp["truncated_files"] = list(parsed_partial.truncated_files)
                            trunc_cp["staged_manifest"] = staging.manifest()
                            trunc_cp["file_provenance"] = staging.export_provenance()
                            if trunc_quality_invalid:
                                prev_qi = list(trunc_cp.get("batch_quality_issues") or [])
                                prev_qi.append(
                                    {
                                        "batch_key": turn_scope or step_key,
                                        "error_code": "low_quality_output",
                                        "reason": trunc_quality_reason,
                                        "invalid_files": trunc_quality_invalid,
                                        "missing_files": [],
                                        "severe_under_delivery": False,
                                    }
                                )
                                trunc_cp["batch_quality_issues"] = prev_qi[-20:]
                            merged_diag = merge_parse_diagnostics(
                                trunc_cp.get("parse_diagnostics"),
                                batch_key=turn_scope or step_key,
                                rejected_files=parsed_partial.rejected_files,
                                duplicate_files=parsed_partial.duplicate_files,
                            )
                            if merged_diag:
                                trunc_cp["parse_diagnostics"] = merged_diag
                            if degradation_avoided:
                                trunc_cp["degradation_avoided"] = list(degradation_avoided)
                            task_obj.checkpoint_json = trunc_cp
                            db.commit()
                            model_degradation_tracker.record_failure(
                                cfg.provider, cfg.model_id, "truncated_output"
                            )
                            trunc_exc = ProviderError(
                                error_code=err_code,
                                internal_detail=f"{cfg.provider}/{cfg.model_id} rejected by output validator: {val_err}",
                                retryable=False,
                            )
                            if not failover_on_truncation:
                                self._record_attempt_failure(
                                    db,
                                    cfg=cfg,
                                    capability=capability,
                                    user_id=user_id,
                                    conversation_id=task_obj.conversation_id,
                                    task_id=task_obj.id,
                                    error_code="truncated_output",
                                    is_recovery=is_recovery,
                                    step_key=step_key,
                                    attempt_num=attempt_num,
                                    strategy="targeted_continuation",
                                    record_degradation=False,
                                )
                                raise trunc_exc
                            raise trunc_exc
                        raise ProviderError(
                            error_code=err_code,
                            internal_detail=f"{cfg.provider}/{cfg.model_id} rejected by output validator: {val_err}",
                            retryable=False,
                        )

                    mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                    self.budget.reconcile_and_release(
                        reservation,
                        lambda: self.router.tracker.record(
                            db,
                            provider=cfg.provider,
                            model_id=cfg.model_id,
                            capability=capability,
                            tier=cfg.tier,
                            user_id=user_id,
                            conversation_id=task_obj.conversation_id,
                            task_id=task_obj.id,
                            tokens_in=response.tokens_in,
                            tokens_out=response.tokens_out,
                            tokens_thinking=response.tokens_thinking,
                            tokens_cached=response.tokens_cached,
                            latency_ms=response.latency_ms,
                            success=True,
                            was_fallback=is_recovery,
                        ),
                    )
                    done_cp = _merge_preserved_checkpoint(dict(checkpoint), preserved_meta)
                    done_cp["recovery_active"] = False
                    done_cp["provider"] = _normalize_provenance_value(
                        getattr(response, "provider", None) or cfg.provider
                    )
                    done_cp["model_id"] = _normalize_provenance_value(
                        getattr(response, "model_id", None) or cfg.model_id
                    )
                    done_cp["output_chars"] = len(response.content)
                    done_cp["tokens_out"] = response.tokens_out
                    done_cp["latency_ms"] = response.latency_ms
                    done_cp["finish_reason"] = resp_meta.get("finish_reason")
                    done_cp["truncated"] = False
                    if degradation_avoided:
                        done_cp["degradation_avoided"] = list(degradation_avoided)
                    task_obj.checkpoint_json = done_cp
                    db.commit()
                    actual_prov = _normalize_provenance_value(
                        getattr(response, "provider", None) or cfg.provider
                    )
                    actual_model = _normalize_provenance_value(
                        getattr(response, "model_id", None) or cfg.model_id
                    )
                    under_gen = False
                    quality_fail_code: Optional[str] = None
                    if expected_files >= 1:
                        parsed_ok = parse_multi_file_output_detailed(
                            response.content,
                            strip_root_prefix=strip_root_prefix,
                        )
                        quality_ok = validate_batch_output_quality(
                            parsed_ok.complete_files,
                            expected_targets=None,
                            truncated_files=parsed_ok.truncated_files,
                        )
                        if not quality_ok["valid"]:
                            quality_fail_code = quality_ok["error_code"] or "low_quality_output"
                        elif expected_files >= 2:
                            under_gen = is_under_generated_code_batch(
                                files_received=len(quality_ok["valid_files"]),
                                files_expected=expected_files,
                                tokens_out=response.tokens_out,
                            )
                    if quality_fail_code:
                        model_degradation_tracker.record_failure(
                            actual_prov, actual_model, quality_fail_code
                        )
                    else:
                        model_degradation_tracker.record_success(
                            actual_prov, actual_model, under_generated=under_gen
                        )
                    return response

                except (TaskCancelledError, BudgetExceededError):
                    raise
                except ProviderError as exc:
                    if exc.error_code == "truncated_output" and not failover_on_truncation:
                        raise
                    fc = classify_failure(exc)
                    last_error = exc
                    last_reason = fc.safe_reason
                    self._record_attempt_failure(
                        db,
                        cfg=cfg,
                        capability=capability,
                        user_id=user_id,
                        conversation_id=task_obj.conversation_id,
                        task_id=task_obj.id,
                        error_code=fc.category,
                        is_recovery=is_recovery,
                        step_key=step_key,
                        attempt_num=attempt_num,
                        strategy=fc.strategy,
                        cooldown_seconds=fc.cooldown_seconds if fc.strategy == "cooldown_and_failover" else 0.0,
                        is_daily_quota=fc.is_daily_quota,
                        scope_provider=fc.scope_provider,
                    )
                    if fc.strategy == "abort_cancelled":
                        raise TaskCancelledError()
                except Exception as exc:
                    fc = classify_failure(exc)
                    last_error = exc
                    last_reason = fc.safe_reason
                    self._record_attempt_failure(
                        db,
                        cfg=cfg,
                        capability=capability,
                        user_id=user_id,
                        conversation_id=task_obj.conversation_id,
                        task_id=task_obj.id,
                        error_code=fc.category,
                        is_recovery=is_recovery,
                        step_key=step_key,
                        attempt_num=attempt_num,
                        strategy=fc.strategy,
                        cooldown_seconds=fc.cooldown_seconds if fc.strategy == "cooldown_and_failover" else 0.0,
                        is_daily_quota=fc.is_daily_quota,
                        scope_provider=fc.scope_provider,
                    )
                    if fc.strategy == "abort_cancelled":
                        raise TaskCancelledError()

            if attempt_num == 0 and had_quota:
                raise QuotaExhaustedError()
            raise AllProvidersFailedError(
                internal_detail=f"All eligible models failed for task step '{step_key}'. Last: {last_error}"
            )
        finally:
            self.budget.release_reservation(reservation)


task_failover = TaskFailoverEngine()
