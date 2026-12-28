import difflib
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.services.workspace.constants import (
    ALLOWED_EXTENSIONLESS,
    ALLOWED_TEXT_EXTENSIONS,
    BLOCKED_EXTENSIONS,
    CONFIG_NAMES,
    ENTRY_POINT_NAMES,
    EXCLUDED_DIRS,
    EXT_LANGUAGE_MAP,
    LARGE_DIFF_BYTES_THRESHOLD,
    LARGE_DIFF_LINES_THRESHOLD,
    MAX_SINGLE_FILE_BYTES,
    SECRET_FILE_RE,
    _SECRET_VALUE_PATTERNS,
)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_file_secrets(text: str) -> tuple[str, int]:
    """Redacts known credential patterns before sending project snippets to any AI model."""
    out = text or ""
    hits = 0
    for rx in _SECRET_VALUE_PATTERNS:
        out, n = rx.subn("[REDACTED_SECRET]", out)
        hits += n
    return out, hits


def detect_language(rel_path: str) -> str:
    name_low = Path(rel_path).name.lower()
    if name_low == "dockerfile":
        return "dockerfile"
    if name_low.endswith(".env.example"):
        return "ini"
    return EXT_LANGUAGE_MAP.get(Path(rel_path).suffix.lower(), "plaintext")


def check_exclusion_reason(rel_path: str, size_bytes: int) -> Optional[str]:
    """Returns a clear exclusion reason string if a file should be excluded, else None."""
    norm = rel_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return "Invalid empty path"
    lower_parts = [p.lower() for p in parts]
    filename = parts[-1]
    fn_low = filename.lower()

    for p_low in lower_parts[:-1]:
        if p_low in EXCLUDED_DIRS:
            return f"Excluded directory ({p_low})"

    if SECRET_FILE_RE.search(norm) or fn_low.endswith((".pem", ".key", ".pfx", ".p12", ".jks", ".keystore")):
        return "Sensitive secret/credential file excluded for security"

    if fn_low in ALLOWED_EXTENSIONLESS or fn_low.endswith(".env.example"):
        if size_bytes > MAX_SINGLE_FILE_BYTES:
            return f"File exceeds {MAX_SINGLE_FILE_BYTES // 1024} KB text limit"
        return None

    ext = Path(fn_low).suffix
    if ext in BLOCKED_EXTENSIONS:
        return f"Binary, archive, executable, or restricted file type ({ext})"
    if ext and ext not in ALLOWED_TEXT_EXTENSIONS:
        return f"Unsupported or non-text file type ({ext})"
    if not ext and fn_low not in ALLOWED_EXTENSIONLESS:
        return "Unknown extensionless file excluded"
    if size_bytes > MAX_SINGLE_FILE_BYTES:
        return f"File exceeds {MAX_SINGLE_FILE_BYTES // 1024} KB limit"
    return None


def is_binary_bytes(data: bytes) -> bool:
    if not data:
        return False
    return b"\x00" in data[:4096]


def strip_common_root_prefix(paths: list[str]) -> str:
    norm = [p.replace("\\", "/").lstrip("./") for p in paths if p.strip()]
    roots = {p.split("/", 1)[0] for p in norm if "/" in p}
    if len(roots) == 1:
        root = next(iter(roots))
        if all(p.startswith(root + "/") for p in norm):
            return root + "/"
    return ""


def make_unified_diff(path: str, original: Optional[str], updated: Optional[str]) -> str:
    orig_lines = (original or "").splitlines(keepends=True)
    upd_lines = (updated or "").splitlines(keepends=True)
    diff = difflib.unified_diff(
        orig_lines,
        upd_lines,
        fromfile=f"a/{path}" if original is not None else "/dev/null",
        tofile=f"b/{path}" if updated is not None else "/dev/null",
        n=3,
    )
    return "".join(diff)


def compute_diff_stats(
    original: Optional[str],
    updated: Optional[str],
    *,
    action: str = "update",
    is_binary: bool = False,
) -> dict[str, Any]:
    """Computes exact Git-style line addition/deletion counts (never counts unchanged lines)."""
    if is_binary:
        return {"additions": 0, "deletions": 0, "is_binary": True, "is_large": False}
    orig_str = "" if original is None else str(original)
    upd_str = "" if updated is None else str(updated)
    if "\x00" in orig_str or "\x00" in upd_str:
        return {"additions": 0, "deletions": 0, "is_binary": True, "is_large": False}
    if action == "create":
        adds = len(upd_str.splitlines()) if upd_str else 0
        return {
            "additions": adds,
            "deletions": 0,
            "is_binary": False,
            "is_large": adds > LARGE_DIFF_LINES_THRESHOLD or len(upd_str.encode("utf-8", errors="ignore")) > LARGE_DIFF_BYTES_THRESHOLD,
        }
    if action == "delete":
        dels = len(orig_str.splitlines()) if orig_str else 0
        return {
            "additions": 0,
            "deletions": dels,
            "is_binary": False,
            "is_large": dels > LARGE_DIFF_LINES_THRESHOLD or len(orig_str.encode("utf-8", errors="ignore")) > LARGE_DIFF_BYTES_THRESHOLD,
        }
    diff_lines = difflib.unified_diff(
        orig_str.splitlines(),
        upd_str.splitlines(),
        n=0,
        lineterm="",
    )
    additions = 0
    deletions = 0
    for ln in diff_lines:
        if ln.startswith("+++") or ln.startswith("---") or ln.startswith("@@"):
            continue
        if ln.startswith("+"):
            additions += 1
        elif ln.startswith("-"):
            deletions += 1
    total_bytes = len(orig_str.encode("utf-8", errors="ignore")) + len(upd_str.encode("utf-8", errors="ignore"))
    is_large = (additions + deletions) > LARGE_DIFF_LINES_THRESHOLD or total_bytes > LARGE_DIFF_BYTES_THRESHOLD
    return {
        "additions": additions,
        "deletions": deletions,
        "is_binary": False,
        "is_large": is_large,
    }


def compute_staged_diff_summary(staged_json: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Aggregates exact per-file and total diff statistics across all pending staged edits."""
    if not staged_json or staged_json.get("status") != "pending":
        return {
            "total_files": 0,
            "added_files": 0,
            "modified_files": 0,
            "deleted_files": 0,
            "renamed_files": 0,
            "total_additions": 0,
            "total_deletions": 0,
            "files": [],
        }
    added_files = 0
    modified_files = 0
    deleted_files = 0
    renamed_files = 0
    total_additions = 0
    total_deletions = 0
    files_out: list[dict[str, Any]] = []
    for ed in staged_json.get("edits") or []:
        path = str(ed.get("path") or "")
        action = str(ed.get("action") or "update").lower()
        if action == "create":
            added_files += 1
        elif action == "delete":
            deleted_files += 1
        elif action == "rename":
            renamed_files += 1
        else:
            modified_files += 1
        orig = ed.get("original_content")
        upd = ed.get("updated_content")
        stats = compute_diff_stats(orig, upd, action=action, is_binary=bool(ed.get("is_binary")))
        total_additions += stats["additions"]
        total_deletions += stats["deletions"]
        base_hash = ed.get("base_hash")
        if not base_hash and orig is not None:
            base_hash = hashlib.sha256(str(orig).encode("utf-8")).hexdigest()[:32]
        files_out.append({
            "path": path,
            "old_path": ed.get("old_path"),
            "action": action,
            "summary": ed.get("summary", ""),
            "additions": stats["additions"],
            "deletions": stats["deletions"],
            "is_binary": stats["is_binary"],
            "is_large": stats["is_large"],
            "base_hash": base_hash,
        })
    return {
        "total_files": len(files_out),
        "added_files": added_files,
        "modified_files": modified_files,
        "deleted_files": deleted_files,
        "renamed_files": renamed_files,
        "total_additions": total_additions,
        "total_deletions": total_deletions,
        "files": files_out,
    }


def classify_file_role(rel_path: str) -> str:
    low = rel_path.lower()
    name = Path(low).name
    if name in CONFIG_NAMES or name.endswith((".csproj", "config.js", "config.ts")):
        return "config"
    if name in ENTRY_POINT_NAMES:
        return "entry"
    if "test" in low or name.startswith("test_") or name.endswith((".test.js", ".test.jsx", ".spec.ts", ".spec.js")):
        return "test"
    if name.endswith(".md") or "docs/" in low or "documentation/" in low:
        return "doc"
    if any(k in low for k in ("model", "schema", "entity", "repository", "migration", ".sql")):
        return "data"
    if any(k in low for k in ("route", "router", "controller", "api/", "endpoint", "views.py")):
        return "api"
    if any(k in low for k in ("component", "pages/", "src/", "ui/", "templates/", ".jsx", ".tsx", ".css", ".html")):
        return "frontend"
    if any(k in low for k in ("service", "util", "helper", "core/", "lib/")):
        return "service"
    return "source"
