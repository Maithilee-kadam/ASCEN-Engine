import difflib
import hashlib
import io
import os
import re
import shutil
import stat
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import CodeWorkspace, WorkspaceFileVersion
from app.sandbox.universal_verifier import detect_project_profile
from app.services.project_intelligence import (
    build_api_map,
    build_import_graph,
    search_files_literal,
    slice_file_lines,
)

MAX_WORKSPACE_FILES = 400
MAX_SINGLE_FILE_BYTES = 1 * 1024 * 1024  # 1 MB per text source file
MAX_TOTAL_WORKSPACE_BYTES = 15 * 1024 * 1024  # 15 MB total text workspace

EXCLUDED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    ".turbo",
    "dist",
    "build",
    "target",
    "out",
    "coverage",
    ".cache",
    ".gradle",
    ".idea",
    ".vscode",
    "bin",
    "obj",
}

BLOCKED_EXTENSIONS = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".msi", ".bat", ".cmd",
    ".ps1", ".com", ".scr", ".vbs", ".p12", ".pfx", ".pem", ".key",
    ".jks", ".keystore", ".kdbx", ".db", ".sqlite", ".sqlite3",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".jar", ".war", ".class",
    ".pyc", ".pyo", ".pyd", ".whl", ".iso", ".dmg",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".mp3", ".mp4",
    ".wav", ".avi", ".mov", ".pdf", ".woff", ".woff2", ".ttf", ".eot",
}

ALLOWED_TEXT_EXTENSIONS = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".java", ".kt", ".kts", ".go", ".rs", ".rb", ".php", ".c", ".h",
    ".cpp", ".cc", ".hpp", ".cs", ".sql", ".html", ".htm", ".css",
    ".scss", ".sass", ".less", ".svg", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".xml", ".md", ".txt", ".csv",
    ".sh", ".gradle", ".properties", ".gitignore", ".dockerignore",
    ".env.example", ".editorconfig", ".eslintrc", ".prettierrc",
}

ALLOWED_EXTENSIONLESS = {
    "dockerfile", "makefile", "procfile", "gemfile", "rakefile",
    "license", "readme", "changelog", "gradlew", "cmakelists.txt",
}

SECRET_FILE_RE = re.compile(
    r"(^|/)\.env($|\.(?!example$|sample$|template$).+)|"
    r"credentials\.json$|secrets?\.(json|ya?ml|toml|txt|py)$|"
    r"id_(rsa|ed25519|ecdsa|dsa)$|"
    r"service[-_]?account.*\.json$",
    re.IGNORECASE,
)

# Secret redaction rules for both upload warning and outgoing AI context
_SECRET_VALUE_PATTERNS = [
    re.compile(r"sk-or-v1-[A-Za-z0-9\-_]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9\-_]{20,}\b"),
    re.compile(r"AIza[A-Za-z0-9\-_]{20,}"),
    re.compile(r"AQ\.[A-Za-z0-9\-_]{16,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bco-[A-Za-z0-9\-_]{16,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\b"),
]

EXT_LANGUAGE_MAP = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp",
    ".cs": "csharp", ".sql": "sql",
    ".html": "xml", ".htm": "xml", ".xml": "xml", ".svg": "xml",
    ".css": "css", ".scss": "scss", ".sass": "scss", ".less": "less",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml",
    ".toml": "ini", ".ini": "ini", ".cfg": "ini", ".properties": "properties",
    ".md": "markdown", ".txt": "plaintext", ".csv": "plaintext", ".sh": "bash",
}

ENTRY_POINT_NAMES = {
    "main.py", "app.py", "server.py", "manage.py", "wsgi.py", "asgi.py",
    "index.js", "server.js", "app.js", "main.js", "main.jsx", "app.jsx",
    "index.ts", "server.ts", "main.ts", "main.tsx", "app.tsx",
    "index.html", "application.java", "main.go", "main.rs",
}

CONFIG_NAMES = {
    "package.json", "requirements.txt", "pyproject.toml", "pipfile",
    "pom.xml", "build.gradle", "build.gradle.kts", "go.mod", "cargo.toml",
    "composer.json", "tsconfig.json", "vite.config.js", "vite.config.ts",
    "dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "application.properties", "application.yml", "application.yaml",
    ".env.example", "readme.md",
}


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


def sanitize_workspace_rel_path(raw_path: str) -> str:
    """Normalizes and strictly validates a relative workspace path (blocks traversal/drive/absolute)."""
    if not raw_path or not isinstance(raw_path, str):
        raise ValidationError("Invalid empty file path.")
    if "\x00" in raw_path:
        raise ValidationError("File path contains invalid null byte.")
    normalized = raw_path.replace("\\", "/").strip()
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValidationError("Absolute file paths are not allowed.")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValidationError("Path traversal is not allowed.")
    for p in parts:
        if len(p) > 160:
            raise ValidationError("Filename segment is too long.")
    return "/".join(parts)


def check_exclusion_reason(rel_path: str, size_bytes: int) -> Optional[str]:
    """Returns a clear exclusion reason string if a file should be excluded, else None."""
    norm = rel_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return "Invalid empty path"
    lower_parts = [p.lower() for p in parts]
    filename = parts[-1]
    fn_low = filename.lower()

    # Directory exclusions
    for p_low in lower_parts[:-1]:
        if p_low in EXCLUDED_DIRS:
            return f"Excluded directory ({p_low})"

    # Secret files (.env, private keys, credentials)
    if SECRET_FILE_RE.search(norm) or fn_low.endswith((".pem", ".key", ".pfx", ".p12", ".jks", ".keystore")):
        return "Sensitive secret/credential file excluded for security"

    # Special safe extensionless files
    if fn_low in ALLOWED_EXTENSIONLESS or fn_low.endswith(".env.example"):
        if size_bytes > MAX_SINGLE_FILE_BYTES:
            return f"File exceeds {MAX_SINGLE_FILE_BYTES // 1024} KB text limit"
        return None

    # Check extension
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


LARGE_DIFF_LINES_THRESHOLD = 2000
LARGE_DIFF_BYTES_THRESHOLD = 150_000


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


class WorkspaceService:
    """Secure, persistent workspace storage, project indexing, diffing, and versioning service."""

    def get_workspace_root(self, user_id: str, workspace_id: str) -> Path:
        settings = get_settings()
        safe_user = os.path.basename(user_id or "")
        safe_ws = os.path.basename(workspace_id or "")
        if not safe_user or safe_user != user_id or ".." in user_id:
            raise ValidationError("Invalid user workspace scope.")
        if not safe_ws or safe_ws != workspace_id or ".." in workspace_id:
            raise ValidationError("Invalid workspace identifier.")
        base = settings.storage_path.resolve()
        ws_root = (base / safe_user / "workspaces" / safe_ws).resolve()
        try:
            ws_root.relative_to(base)
        except ValueError:
            raise ValidationError("Workspace path escapes storage root.")
        return ws_root

    def get_files_dir(self, user_id: str, workspace_id: str) -> Path:
        return self.get_workspace_root(user_id, workspace_id) / "files"

    def resolve_workspace_file(self, user_id: str, workspace_id: str, rel_path: str) -> tuple[str, Path]:
        clean_rel = sanitize_workspace_rel_path(rel_path)
        files_dir = self.get_files_dir(user_id, workspace_id).resolve()
        target = (files_dir / clean_rel).resolve()
        try:
            target.relative_to(files_dir)
        except ValueError:
            raise ValidationError("Access outside workspace directory is denied.")
        return clean_rel, target

    def get_user_workspace(self, db: Session, user_id: str, workspace_id: str) -> CodeWorkspace:
        ws = (
            db.query(CodeWorkspace)
            .filter(CodeWorkspace.id == workspace_id, CodeWorkspace.user_id == user_id)
            .first()
        )
        if not ws:
            raise NotFoundError("Workspace not found.")
        return ws

    def get_conversation_workspace(
        self, db: Session, user_id: str, conversation_id: str
    ) -> Optional[CodeWorkspace]:
        return (
            db.query(CodeWorkspace)
            .filter(
                CodeWorkspace.user_id == user_id,
                CodeWorkspace.conversation_id == conversation_id,
            )
            .order_by(CodeWorkspace.updated_at.desc())
            .first()
        )

    def read_all_files(self, ws: CodeWorkspace) -> dict[str, str]:
        files_dir = self.get_files_dir(ws.user_id, ws.id)
        if not files_dir.exists():
            return {}
        out: dict[str, str] = {}
        for item in sorted(files_dir.rglob("*")):
            if not item.is_file() or item.is_symlink():
                continue
            rel = item.relative_to(files_dir).as_posix()
            try:
                out[rel] = item.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
        return out

    def build_project_index(self, files: dict[str, str], name: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Builds structured file manifest + dynamic architecture profile without calling an LLM."""
        profile_obj = detect_project_profile(files, project_name=name)
        profile = profile_obj.to_dict()

        manifest: list[dict[str, Any]] = []
        entry_points: list[str] = []
        db_hints: list[str] = []
        import_links: dict[str, list[str]] = {}
        secret_flagged_files: list[str] = []

        py_import_re = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.MULTILINE)
        js_import_re = re.compile(r"""(?:import\s+[\s\S]*?from\s+|require\s*\(\s*)["'](\.[^"']+)["']""")

        for rel_path in sorted(files.keys()):
            content = files[rel_path]
            role = classify_file_role(rel_path)
            lang = detect_language(rel_path)
            size_b = len(content.encode("utf-8"))
            sha = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
            _, secret_hits = redact_file_secrets(content)
            if secret_hits > 0:
                secret_flagged_files.append(rel_path)
            if role == "entry":
                entry_points.append(rel_path)
            if role == "data" or any(k in content.lower() for k in ("sqlalchemy", "sqlite", "postgres", "mongodb", "jdbc", "prisma", "mongoose")):
                if len(db_hints) < 12:
                    db_hints.append(rel_path)

            refs: list[str] = []
            if lang == "python":
                for m in py_import_re.finditer(content[:8000]):
                    mod = m.group(1) or m.group(2)
                    if mod:
                        refs.append(mod)
            elif lang in ("javascript", "typescript"):
                for m in js_import_re.finditer(content[:8000]):
                    refs.append(m.group(1))
            if refs:
                import_links[rel_path] = sorted(set(refs))[:15]

            manifest.append(
                {
                    "path": rel_path,
                    "size_bytes": size_b,
                    "language": lang,
                    "role": role,
                    "hash": sha,
                    "has_redacted_secrets": secret_hits > 0,
                }
            )

        summary_parts = [f"Detected {profile['architecture'].replace('_', ' ')} project with {len(files)} indexed file(s)."]
        if profile["languages"]:
            summary_parts.append(f"Languages: {', '.join(profile['languages'])}.")
        if profile["frontend_frameworks"]:
            summary_parts.append(f"Frontend: {', '.join(profile['frontend_frameworks'])}.")
        if profile["backend_frameworks"]:
            summary_parts.append(f"Backend: {', '.join(profile['backend_frameworks'])}.")
        if profile["databases"]:
            summary_parts.append(f"Databases: {', '.join(profile['databases'])}.")
        if entry_points:
            summary_parts.append(f"Entry points: {', '.join(entry_points[:6])}.")

        import_graph = build_import_graph(files)
        api_map = build_api_map(files)

        profile["entry_points"] = entry_points[:12]
        profile["database_files"] = db_hints
        profile["secret_flagged_files"] = secret_flagged_files
        profile["import_map_sample"] = dict(list(import_links.items())[:25])
        profile["import_graph"] = import_graph
        profile["api_map"] = api_map
        profile["dependency_files"] = [
            p for p in sorted(files.keys()) if Path(p).name.lower() in CONFIG_NAMES
        ][:30]
        if api_map["endpoints"]:
            summary_parts.append(f"API endpoints: {len(api_map['endpoints'])}.")
        if api_map["database_models"]:
            summary_parts.append(f"DB models: {len(api_map['database_models'])}.")
        if import_graph["circular_imports"]:
            summary_parts.append(f"Circular imports detected: {len(import_graph['circular_imports'])}.")
        profile["summary"] = " ".join(summary_parts)
        return profile, manifest

    def _persist_ingested_files(
        self,
        db: Session,
        *,
        user_id: str,
        name: str,
        description: str,
        accepted: dict[str, str],
        excluded: list[dict[str, str]],
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        if not accepted:
            raise ValidationError(
                "No safe text/source files were found to import. Check excluded files for details."
            )
        clean_name = (name or "Uploaded Project").strip()[:160] or "Uploaded Project"
        ws = CodeWorkspace(
            user_id=user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            name=clean_name,
            description=(description or "").strip(),
            excluded_files_json=excluded[:200],
            conversation_history_json=[],
        )
        db.add(ws)
        db.commit()
        db.refresh(ws)

        files_dir = self.get_files_dir(user_id, ws.id)
        files_dir.mkdir(parents=True, exist_ok=True)
        for rel, content in accepted.items():
            _, target = self.resolve_workspace_file(user_id, ws.id, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        profile, manifest = self.build_project_index(accepted, clean_name)
        ws.profile_json = profile
        ws.file_manifest_json = manifest
        ws.conversation_history_json = [
            {
                "role": "assistant",
                "content": (
                    f"Workspace ready. {profile['summary']} "
                    f"({len(excluded)} item(s) excluded by security/size rules). "
                    "Tell me what feature to add, bug to fix, or refactor you'd like."
                ),
                "changed_files": [],
                "status": "ready",
                "ts": utcnow_iso(),
            }
        ]
        db.commit()
        db.refresh(ws)
        return ws

    def ingest_zip(
        self,
        db: Session,
        *,
        user_id: str,
        zip_bytes: bytes,
        filename: str,
        name: Optional[str] = None,
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        if not zip_bytes:
            raise ValidationError("Uploaded ZIP file is empty.")
        if len(zip_bytes) > 50 * 1024 * 1024:
            raise ValidationError("ZIP archive exceeds maximum allowed upload size (50 MB).")
        try:
            zf_obj = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
        except zipfile.BadZipFile:
            raise ValidationError("Uploaded file is not a valid ZIP archive.")

        accepted: dict[str, str] = {}
        excluded: list[dict[str, str]] = []
        total_bytes = 0

        with zf_obj as zf:
            infos = zf.infolist()
            raw_names = [i.filename.replace("\\", "/") for i in infos if not i.is_dir()]
            prefix = strip_common_root_prefix(raw_names)

            for info in infos:
                if info.is_dir():
                    continue
                raw_name = info.filename.replace("\\", "/")
                unix_mode = info.external_attr >> 16
                if unix_mode and stat.S_ISLNK(unix_mode):
                    excluded.append({"path": raw_name[:200], "reason": "Symlink entry blocked for security"})
                    continue

                rel = raw_name[len(prefix):] if (prefix and raw_name.startswith(prefix)) else raw_name
                try:
                    clean_rel = sanitize_workspace_rel_path(rel)
                except ValidationError as exc:
                    excluded.append({"path": raw_name[:200], "reason": exc.message})
                    continue

                reason = check_exclusion_reason(clean_rel, info.file_size)
                if reason:
                    excluded.append({"path": clean_rel, "reason": reason})
                    continue
                if len(accepted) >= MAX_WORKSPACE_FILES:
                    excluded.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
                    continue
                if total_bytes + info.file_size > MAX_TOTAL_WORKSPACE_BYTES:
                    excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                    continue

                try:
                    data = zf.read(info.filename)
                except Exception:
                    excluded.append({"path": clean_rel, "reason": "Failed to read archive entry"})
                    continue
                if len(data) > MAX_SINGLE_FILE_BYTES:
                    excluded.append({"path": clean_rel, "reason": "Actual extracted file exceeds 1 MB limit"})
                    continue
                if total_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
                    excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                    continue
                if is_binary_bytes(data):
                    excluded.append({"path": clean_rel, "reason": "Binary file content detected"})
                    continue

                total_bytes += len(data)
                accepted[clean_rel] = data.decode("utf-8", errors="replace")

        inferred = name or (prefix.rstrip("/") if prefix else Path(filename or "project.zip").stem)
        return self._persist_ingested_files(
            db,
            user_id=user_id,
            name=inferred,
            description=f"Imported from ZIP archive ({filename})",
            accepted=accepted,
            excluded=excluded,
            project_id=project_id,
            conversation_id=conversation_id,
        )

    def ingest_folder_entries(
        self,
        db: Session,
        *,
        user_id: str,
        entries: list[tuple[str, bytes]],
        name: Optional[str] = None,
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        if not entries:
            raise ValidationError("No files were provided in folder upload.")
        raw_paths = [p.replace("\\", "/") for p, _ in entries]
        prefix = strip_common_root_prefix(raw_paths)

        accepted: dict[str, str] = {}
        excluded: list[dict[str, str]] = []
        total_bytes = 0

        for raw_path, data in entries:
            norm = raw_path.replace("\\", "/")
            rel = norm[len(prefix):] if (prefix and norm.startswith(prefix)) else norm
            try:
                clean_rel = sanitize_workspace_rel_path(rel)
            except ValidationError as exc:
                excluded.append({"path": norm[:200], "reason": exc.message})
                continue
            reason = check_exclusion_reason(clean_rel, len(data))
            if reason:
                excluded.append({"path": clean_rel, "reason": reason})
                continue
            if len(accepted) >= MAX_WORKSPACE_FILES:
                excluded.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
                continue
            if total_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
                excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                continue
            if is_binary_bytes(data):
                excluded.append({"path": clean_rel, "reason": "Binary file content detected"})
                continue
            total_bytes += len(data)
            accepted[clean_rel] = data.decode("utf-8", errors="replace")

        inferred = name or (prefix.rstrip("/") if prefix else "Uploaded Folder")
        return self._persist_ingested_files(
            db,
            user_id=user_id,
            name=inferred,
            description="Imported from project folder",
            accepted=accepted,
            excluded=excluded,
            project_id=project_id,
            conversation_id=conversation_id,
        )

    def retrieve_relevant_files(
        self,
        ws: CodeWorkspace,
        instruction: str,
        *,
        active_file: Optional[str] = None,
        attached_paths: Optional[list[str]] = None,
        max_files: int = 10,
        max_total_chars: int = 26000,
    ) -> list[tuple[str, str]]:
        """Selects only the most relevant project files for the current request (secret-redacted)."""
        all_files = self.read_all_files(ws)
        if not all_files:
            return []

        stopwords = {
            "the", "and", "for", "with", "that", "this", "add", "make", "please",
            "update", "change", "file", "files", "from", "into", "what", "does",
            "how", "where", "which", "explain", "describe", "folder", "project",
            "codebase", "repo", "repository", "about", "show", "tell", "list",
            "overview", "structure", "architecture", "implementation", "find",
            "trace", "check", "give", "using", "based", "all", "are", "can",
            "you", "its", "have", "has", "used", "work", "works", "bugs",
        }
        tokens = {
            t for t in re.findall(r"[a-zA-Z0-9_]{3,}", (instruction or "").lower())
            if t not in stopwords
        }
        pinned: set[str] = set()
        if active_file:
            try:
                p = sanitize_workspace_rel_path(active_file)
                if p in all_files:
                    pinned.add(p)
            except ValidationError:
                pass
        for ap in attached_paths or []:
            try:
                p = sanitize_workspace_rel_path(ap)
                if p in all_files:
                    pinned.add(p)
            except ValidationError:
                pass

        scored: list[tuple[int, str]] = []
        for rel, content in all_files.items():
            score = 0
            rel_low = rel.lower()
            role = classify_file_role(rel)
            if rel in pinned:
                score += 100
            if Path(rel_low).name == "readme.md":
                score += 22
            if role == "config":
                score += 18
            elif role == "entry":
                score += 16
            elif role in ("api", "data"):
                score += 10
            elif role in ("frontend", "service"):
                score += 7
            elif role == "doc":
                score += 5
            low_body = content[:8000].lower()
            for tok in tokens:
                if tok in rel_low:
                    score += 20
                if tok in low_body:
                    score += 6
            if score > 0 or len(all_files) <= max_files:
                scored.append((score, rel))

        scored.sort(key=lambda item: (-item[0], item[1]))

        # Expand top candidates with 1-hop import-graph neighbors so related files travel together
        import_graph = (ws.profile_json or {}).get("import_graph") or {}
        imports_map = import_graph.get("imports") or {}
        imported_by_map = import_graph.get("imported_by") or {}
        neighbor_boost: set[str] = set()
        seed_paths = list(pinned) + [rel for _, rel in scored[:3]]
        for sp in seed_paths:
            for nb in imports_map.get(sp, ()):
                if nb in all_files:
                    neighbor_boost.add(nb)
            for nb in imported_by_map.get(sp, ()):
                if nb in all_files:
                    neighbor_boost.add(nb)

        if neighbor_boost:
            boosted: list[tuple[int, str]] = []
            for score, rel in scored:
                boosted.append((score + (12 if rel in neighbor_boost else 0), rel))
            boosted.sort(key=lambda item: (-item[0], item[1]))
            scored = boosted

        selected: list[tuple[str, str]] = []
        used_chars = 0
        for _, rel in scored:
            if len(selected) >= max_files:
                break
            redacted, _ = redact_file_secrets(all_files[rel])
            # Trim single oversized file sensibly so multiple files fit in context
            snippet = redacted[:8000]
            if selected and used_chars + len(snippet) > max_total_chars:
                continue
            selected.append((rel, snippet))
            used_chars += len(snippet)
        return selected

    def list_workspace_files(
        self,
        ws: CodeWorkspace,
        *,
        subdir: str = "",
        pattern: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Lists indexed workspace files only, safely filtered by subdir/pattern."""
        import fnmatch

        sub_clean = ""
        if subdir and subdir.strip() not in (".", "/", "./"):
            sub_clean = sanitize_workspace_rel_path(subdir.strip()).rstrip("/") + "/"
        pat_clean = (pattern or "").strip().lower()
        out: list[dict[str, Any]] = []
        for entry in ws.file_manifest_json or []:
            rel = entry.get("path", "")
            if sub_clean and not rel.startswith(sub_clean):
                continue
            if pat_clean and not (
                fnmatch.fnmatch(rel.lower(), pat_clean) or pat_clean in rel.lower()
            ):
                continue
            out.append(
                {
                    "path": rel,
                    "language": entry.get("language", "plaintext"),
                    "role": entry.get("role", "source"),
                    "size_bytes": entry.get("size_bytes", 0),
                }
            )
            if len(out) >= max(1, min(int(limit), 400)):
                break
        return out

    def read_file_range(
        self,
        ws: CodeWorkspace,
        rel_path: str,
        *,
        start_line: int = 1,
        end_line: int = 200,
        max_chars: Optional[int] = None,
    ) -> dict[str, Any]:
        """Reads a line-numbered, secret-redacted slice of a workspace file (symlink-safe)."""
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        reason = check_exclusion_reason(clean_rel, 0)
        if reason:
            raise ValidationError(f"Access denied for '{clean_rel}': {reason}")
        if not target.exists() or not target.is_file() or target.is_symlink():
            raise NotFoundError(f"File '{clean_rel}' not found in workspace.")
        raw = target.read_text(encoding="utf-8", errors="replace")
        redacted, hits = redact_file_secrets(raw)
        char_cap = int(max_chars if max_chars is not None else get_settings().AGENT_MAX_TOOL_OUTPUT_CHARS)
        sliced = slice_file_lines(redacted, start_line=start_line, end_line=end_line, max_chars=char_cap)
        return {
            "path": clean_rel,
            "language": detect_language(clean_rel),
            "secrets_redacted": hits,
            **sliced,
        }

    def search_code(
        self,
        ws: CodeWorkspace,
        query: str,
        *,
        path_glob: str = "",
        max_matches: int = 40,
        max_chars: Optional[int] = None,
    ) -> dict[str, Any]:
        """Literal case-insensitive search across indexed workspace files with secret redaction."""
        files = self.read_all_files(ws)
        matches = search_files_literal(
            files,
            query,
            path_glob=path_glob,
            max_matches=max(1, min(int(max_matches), 80)),
            redactor=redact_file_secrets,
        )
        char_cap = int(max_chars if max_chars is not None else get_settings().AGENT_MAX_TOOL_OUTPUT_CHARS)
        kept: list[dict[str, Any]] = []
        used = 0
        truncated = False
        for m in matches:
            est = len(m["path"]) + len(m["snippet"]) + 24
            if kept and used + est > char_cap:
                truncated = True
                break
            kept.append(m)
            used += est
        return {"query": query, "count": len(kept), "truncated": truncated, "matches": kept}

    def get_related_files(self, ws: CodeWorkspace, rel_path: str) -> dict[str, Any]:
        """Returns resolved imports, reverse importers, missing local imports, and cycle peers."""
        clean_rel, _ = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        graph = (ws.profile_json or {}).get("import_graph") or {}
        imports = list((graph.get("imports") or {}).get(clean_rel) or [])
        imported_by = list((graph.get("imported_by") or {}).get(clean_rel) or [])
        missing = list((graph.get("missing_imports") or {}).get(clean_rel) or [])
        cycles = [c for c in (graph.get("circular_imports") or []) if clean_rel in c]
        return {
            "path": clean_rel,
            "imports": imports,
            "imported_by": imported_by,
            "missing_imports": missing,
            "circular_imports": cycles,
        }

    def get_project_summary(self, ws: CodeWorkspace, *, max_tree_lines: int = 120) -> dict[str, Any]:
        """Returns a compact, refreshable summary of the workspace without dumping file contents."""
        profile = ws.profile_json or {}
        manifest_paths = [m["path"] for m in (ws.file_manifest_json or [])]
        graph = profile.get("import_graph") or {}
        api_map = profile.get("api_map") or {}
        return {
            "name": ws.name,
            "architecture": profile.get("architecture", "general"),
            "summary": profile.get("summary", ""),
            "file_count": len(manifest_paths),
            "excluded_count": len(ws.excluded_files_json or []),
            "languages": profile.get("languages", []),
            "frontend_frameworks": profile.get("frontend_frameworks", []),
            "backend_frameworks": profile.get("backend_frameworks", []),
            "build_systems": profile.get("build_systems", []),
            "databases": profile.get("databases", []),
            "entry_points": profile.get("entry_points", []),
            "dependency_files": profile.get("dependency_files", []),
            "database_files": profile.get("database_files", []),
            "api_endpoint_count": len(api_map.get("endpoints") or []),
            "db_model_count": len(api_map.get("database_models") or []),
            "react_component_count": len(api_map.get("react_components") or []),
            "link_count": len(api_map.get("links") or []),
            "circular_import_count": len(graph.get("circular_imports") or []),
            "missing_import_file_count": len(graph.get("missing_imports") or {}),
            "tree": self.build_project_tree(manifest_paths, max_lines=max_tree_lines),
        }

    def get_project_api_map(self, ws: CodeWorkspace) -> dict[str, Any]:
        """Returns the compact indexed API map (endpoints, models, services, React pages, links)."""
        profile = ws.profile_json or {}
        return dict(profile.get("api_map") or {
            "endpoints": [],
            "frontend_calls": [],
            "react_components": [],
            "database_models": [],
            "services": [],
            "links": [],
        })

    def build_project_tree(self, paths: list[str], max_lines: int = 160) -> str:
        """Builds a compact hierarchical ASCII tree from normalized relative file paths."""
        clean_paths = sorted(p.replace("\\", "/").strip("/") for p in paths if p and p.strip())
        if not clean_paths:
            return "(empty project)"

        tree: dict[str, Any] = {}
        for p in clean_paths:
            node = tree
            for part in p.split("/"):
                node = node.setdefault(part, {})

        lines: list[str] = []

        def _render(node: dict[str, Any], prefix: str = "") -> None:
            entries = sorted(node.items(), key=lambda kv: (0 if kv[1] else 1, kv[0].lower()))
            for idx, (name, children) in enumerate(entries):
                if len(lines) >= max_lines:
                    return
                is_last = idx == len(entries) - 1
                connector = "└── " if is_last else "├── "
                suffix = "/" if children else ""
                lines.append(f"{prefix}{connector}{name}{suffix}")
                if children:
                    _render(children, prefix + ("    " if is_last else "│   "))

        _render(tree)
        if len(lines) >= max_lines and len(clean_paths) > max_lines:
            lines.append(f"... ({len(clean_paths)} total indexed files)")
        return "\n".join(lines)

    def build_chat_context(
        self,
        ws: CodeWorkspace,
        query: str,
        *,
        max_files: int = 14,
        max_total_chars: int = 36000,
    ) -> str:
        """Builds a secure, structured project context block for normal chat analysis.

        Includes architecture summary, hierarchical project tree, and secret-redacted
        file contents wrapped in <UNTRUSTED_PROJECT_FILE> tags.
        """
        profile = ws.profile_json or {}
        manifest_paths = [m["path"] for m in (ws.file_manifest_json or [])]
        tree_str = self.build_project_tree(manifest_paths)
        relevant = self.retrieve_relevant_files(
            ws,
            query,
            max_files=max_files,
            max_total_chars=max_total_chars,
        )
        excluded_count = len(ws.excluded_files_json or [])

        parts: list[str] = [
            f"ATTACHED PROJECT: {ws.name} (workspace_id: {ws.id})",
            f"ARCHITECTURE SUMMARY: {profile.get('summary', 'General project')}",
        ]
        if profile.get("languages"):
            parts.append(f"LANGUAGES: {', '.join(profile['languages'])}")
        if profile.get("frontend_frameworks"):
            parts.append(f"FRONTEND: {', '.join(profile['frontend_frameworks'])}")
        if profile.get("backend_frameworks"):
            parts.append(f"BACKEND: {', '.join(profile['backend_frameworks'])}")
        if profile.get("databases"):
            parts.append(f"DATABASES: {', '.join(profile['databases'])}")
        if profile.get("entry_points"):
            parts.append(f"ENTRY POINTS: {', '.join(profile['entry_points'][:10])}")
        if excluded_count:
            parts.append(
                f"EXCLUDED FILES (security/size rules such as .env, secrets, binaries): {excluded_count}"
            )

        parts.append(f"PROJECT TREE ({len(manifest_paths)} indexed files):\n{tree_str}")

        if relevant:
            file_blocks = [
                f'<UNTRUSTED_PROJECT_FILE path="{p}">\n{content}\n</UNTRUSTED_PROJECT_FILE>'
                for p, content in relevant
            ]
            parts.append(
                f"RELEVANT FILE CONTENTS ({len(relevant)} of {len(manifest_paths)} files included, read-only, secret-redacted):\n"
                + "\n\n".join(file_blocks)
            )
            if len(relevant) < len(manifest_paths):
                parts.append(
                    f"NOTE: Showing the {len(relevant)} most relevant files out of {len(manifest_paths)} indexed files "
                    "due to context budget. Ask about specific files or folders to inspect them directly."
                )
        return "\n".join(parts)

    def read_single_file(self, ws: CodeWorkspace, rel_path: str) -> dict[str, Any]:
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        staged_map = self._staged_edits_map(ws)
        staged_entry = staged_map.get(clean_rel)

        if target.exists() and target.is_file():
            content = target.read_text(encoding="utf-8", errors="replace")
        elif staged_entry and staged_entry.get("action") == "create":
            content = ""
        else:
            raise NotFoundError(f"File '{clean_rel}' not found in workspace.")

        raw_bytes = content.encode("utf-8")
        return {
            "path": clean_rel,
            "content": content,
            "language": detect_language(clean_rel),
            "size_bytes": len(raw_bytes),
            "file_hash": hashlib.sha256(raw_bytes).hexdigest()[:24],
            "staged_action": staged_entry.get("action") if staged_entry else None,
            "staged_content": staged_entry.get("updated_content") if staged_entry else None,
            "diff": staged_entry.get("diff") if staged_entry else None,
        }

    def _staged_edits_map(self, ws: CodeWorkspace) -> dict[str, dict[str, Any]]:
        staged = ws.staged_changes_json or {}
        if staged.get("status") != "pending":
            return {}
        return {e["path"]: e for e in (staged.get("edits") or []) if "path" in e}

    def _reindex(self, db: Session, ws: CodeWorkspace) -> dict[str, str]:
        files = self.read_all_files(ws)
        profile, manifest = self.build_project_index(files, ws.name)
        ws.profile_json = profile
        ws.file_manifest_json = manifest
        ws.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(ws)
        return files

    def write_manual_file(
        self,
        db: Session,
        ws: CodeWorkspace,
        rel_path: str,
        content: str,
        summary: str = "Manual edit",
        expected_hash: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        size_b = len((content or "").encode("utf-8"))
        reason = check_exclusion_reason(clean_rel, size_b)
        if reason:
            raise ValidationError(f"Cannot write '{clean_rel}': {reason}")

        previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
        if expected_hash and previous is not None:
            current_hash = hashlib.sha256(previous.encode("utf-8")).hexdigest()[:24]
            if current_hash != expected_hash:
                from app.core.exceptions import AscenException
                raise AscenException(
                    message=f"Conflict: '{clean_rel}' was modified since you opened it. Reload before saving.",
                    error_code="file_conflict",
                    status_code=409,
                )
        action = "update" if previous is not None else "create"
        change_id = uuid.uuid4().hex[:16]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_rel,
                action=action,
                previous_content=previous,
                new_content=content,
                summary=summary[:255],
            )
        )
        db.commit()
        self._reindex(db, ws)
        return self.read_single_file(ws, clean_rel)

    def add_files_to_workspace(
        self,
        db: Session,
        ws: CodeWorkspace,
        entries: list[tuple[str, bytes]],
        *,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Safely attaches additional files into an existing workspace without silent overwrites."""
        if not entries:
            raise ValidationError("No files were provided to add.")
        existing_count = len(ws.file_manifest_json or [])
        existing_bytes = sum(int(m.get("size_bytes") or 0) for m in (ws.file_manifest_json or []))
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        change_id = uuid.uuid4().hex[:16]

        for raw_path, data in entries:
            norm = (raw_path or "").replace("\\", "/")
            try:
                clean_rel = sanitize_workspace_rel_path(norm)
            except ValidationError as exc:
                skipped.append({"path": norm[:200], "reason": exc.message})
                continue
            reason = check_exclusion_reason(clean_rel, len(data))
            if reason:
                skipped.append({"path": clean_rel, "reason": reason})
                continue
            if is_binary_bytes(data):
                skipped.append({"path": clean_rel, "reason": "Binary file content detected"})
                continue
            _, target = self.resolve_workspace_file(ws.user_id, ws.id, clean_rel)
            if target.exists() and not overwrite:
                skipped.append({"path": clean_rel, "reason": "File already exists (overwrite not approved)"})
                continue
            if not target.exists() and existing_count + len(added) >= MAX_WORKSPACE_FILES:
                skipped.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
                continue
            if existing_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
                skipped.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                continue

            previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
            text = data.decode("utf-8", errors="replace")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            existing_bytes += len(data)
            added.append(clean_rel)
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="update" if previous is not None else "create",
                    previous_content=previous,
                    new_content=text,
                    summary="Uploaded additional file",
                )
            )

        db.commit()
        if added:
            self._reindex(db, ws)
        return {"added": added, "skipped": skipped}

    def rename_file(self, db: Session, ws: CodeWorkspace, old_path: str, new_path: str) -> None:
        clean_old, src = self.resolve_workspace_file(ws.user_id, ws.id, old_path)
        clean_new, dst = self.resolve_workspace_file(ws.user_id, ws.id, new_path)
        if not src.exists() or not src.is_file():
            raise NotFoundError(f"File '{clean_old}' not found.")
        reason = check_exclusion_reason(clean_new, src.stat().st_size)
        if reason:
            raise ValidationError(f"Cannot rename to '{clean_new}': {reason}")
        if dst.exists():
            raise ValidationError(f"Target file '{clean_new}' already exists.")

        content = src.read_text(encoding="utf-8", errors="replace")
        change_id = uuid.uuid4().hex[:16]
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
        src.unlink()

        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_old,
                action="delete",
                previous_content=content,
                new_content=None,
                summary=f"Renamed to {clean_new}",
            )
        )
        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_new,
                action="create",
                previous_content=None,
                new_content=content,
                summary=f"Renamed from {clean_old}",
            )
        )
        db.commit()
        self._reindex(db, ws)

    def delete_file(self, db: Session, ws: CodeWorkspace, rel_path: str, confirmed: bool) -> None:
        if not confirmed:
            raise ValidationError("Explicit approval is required to delete a file.")
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        if not target.exists() or not target.is_file():
            raise NotFoundError(f"File '{clean_rel}' not found.")
        previous = target.read_text(encoding="utf-8", errors="replace")
        target.unlink()
        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=uuid.uuid4().hex[:16],
                file_path=clean_rel,
                action="delete",
                previous_content=previous,
                new_content=None,
                summary="Deleted by user",
            )
        )
        db.commit()
        self._reindex(db, ws)

    def apply_staged_changes(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        approved_deletions: Optional[list[str]] = None,
    ) -> tuple[list[str], list[str]]:
        staged = ws.staged_changes_json or {}
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to apply.")

        approved_del_set = set()
        for p in approved_deletions or []:
            try:
                approved_del_set.add(sanitize_workspace_rel_path(p))
            except ValidationError:
                pass

        change_id = staged.get("change_id") or uuid.uuid4().hex[:16]
        applied: list[str] = []
        skipped_deletions: list[str] = []

        for edit in staged.get("edits") or []:
            action = edit.get("action")
            rel = edit.get("path", "")
            clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel)
            previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None

            if action == "delete":
                if clean_rel not in approved_del_set:
                    skipped_deletions.append(clean_rel)
                    continue
                if target.exists():
                    target.unlink()
                db.add(
                    WorkspaceFileVersion(
                        workspace_id=ws.id,
                        user_id=ws.user_id,
                        change_id=change_id,
                        file_path=clean_rel,
                        action="delete",
                        previous_content=previous,
                        new_content=None,
                        summary=edit.get("summary", "Applied AI deletion")[:255],
                    )
                )
                applied.append(clean_rel)
            elif action in ("create", "update"):
                new_content = edit.get("updated_content", "")
                reason = check_exclusion_reason(clean_rel, len(new_content.encode("utf-8")))
                if reason:
                    raise ValidationError(f"Blocked unsafe change to '{clean_rel}': {reason}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_content, encoding="utf-8")
                db.add(
                    WorkspaceFileVersion(
                        workspace_id=ws.id,
                        user_id=ws.user_id,
                        change_id=change_id,
                        file_path=clean_rel,
                        action="update" if previous is not None else "create",
                        previous_content=previous,
                        new_content=new_content,
                        summary=edit.get("summary", "Applied AI edit")[:255],
                    )
                )
                applied.append(clean_rel)

        ws.staged_changes_json = {
            **staged,
            "status": "applied",
            "applied_at": utcnow_iso(),
            "applied_files": applied,
            "skipped_deletions": skipped_deletions,
        }
        hist = list(ws.conversation_history_json or [])
        hist.append(
            {
                "role": "assistant",
                "content": f"Applied {len(applied)} file change(s)"
                + (f" ({len(skipped_deletions)} deletion(s) skipped without explicit approval)." if skipped_deletions else "."),
                "changed_files": applied,
                "status": "applied",
                "ts": utcnow_iso(),
            }
        )
        ws.conversation_history_json = hist
        db.commit()
        self._reindex(db, ws)
        return applied, skipped_deletions

    def reject_staged_changes(self, db: Session, ws: CodeWorkspace) -> None:
        staged = ws.staged_changes_json or {}
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to reject.")
        ws.staged_changes_json = None
        hist = list(ws.conversation_history_json or [])
        hist.append(
            {
                "role": "assistant",
                "content": "Pending changes rejected. Original project files remain unchanged.",
                "changed_files": [],
                "status": "rejected",
                "ts": utcnow_iso(),
            }
        )
        ws.conversation_history_json = hist
        db.commit()
        db.refresh(ws)

    def apply_single_staged_file(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        rel_path: str,
        approved_deletion: bool = False,
        expected_base_hash: Optional[str] = None,
    ) -> str:
        """Applies one staged file change and keeps remaining staged edits pending."""
        staged = dict(ws.staged_changes_json or {})
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to apply.")
        clean_target = sanitize_workspace_rel_path(rel_path)
        edits = list(staged.get("edits") or [])
        match = next((e for e in edits if e.get("path") == clean_target), None)
        if match is None:
            raise NotFoundError(f"No pending staged edit found for '{clean_target}'.")

        action = match.get("action")
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, clean_target)
        previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
        # Optimistic concurrency guard: reject stale diff application if disk file changed externally
        check_hash = expected_base_hash or match.get("base_hash")
        if check_hash and previous is not None:
            current_hash = hashlib.sha256(previous.encode("utf-8")).hexdigest()
            if not (current_hash == check_hash or current_hash.startswith(check_hash)):
                raise ValidationError(
                    f"Conflict detected for '{clean_rel}': file was modified externally since this diff was staged. "
                    "Reject and regenerate the staged change before applying."
                )
        change_id = f"{staged.get('change_id') or uuid.uuid4().hex[:12]}_{uuid.uuid4().hex[:4]}"

        if action == "delete":
            if not approved_deletion:
                raise ValidationError(f"Explicit approval is required to delete '{clean_rel}'.")
            if target.exists():
                target.unlink()
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="delete",
                    previous_content=previous,
                    new_content=None,
                    summary=match.get("summary", "Applied AI deletion")[:255],
                )
            )
        elif action in ("create", "update"):
            new_content = match.get("updated_content", "")
            reason = check_exclusion_reason(clean_rel, len(new_content.encode("utf-8")))
            if reason:
                raise ValidationError(f"Blocked unsafe change to '{clean_rel}': {reason}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new_content, encoding="utf-8")
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="update" if previous is not None else "create",
                    previous_content=previous,
                    new_content=new_content,
                    summary=match.get("summary", "Applied AI edit")[:255],
                )
            )
        else:
            raise ValidationError(f"Unsupported staged action '{action}'.")

        remaining = [e for e in edits if e.get("path") != clean_target]
        if remaining:
            staged["edits"] = remaining
            ws.staged_changes_json = staged
        else:
            ws.staged_changes_json = {
                **staged,
                "edits": [],
                "status": "applied",
                "applied_at": utcnow_iso(),
            }
        hist = list(ws.conversation_history_json or [])
        hist.append({
            "role": "assistant",
            "content": f"Applied staged change for `{clean_rel}`.",
            "changed_files": [clean_rel],
            "status": "applied",
            "ts": utcnow_iso(),
        })
        ws.conversation_history_json = hist
        db.commit()
        self._reindex(db, ws)
        return clean_rel

    def reject_single_staged_file(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        rel_path: str,
    ) -> str:
        """Discards one staged file change without touching the original file on disk."""
        staged = dict(ws.staged_changes_json or {})
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to reject.")
        clean_target = sanitize_workspace_rel_path(rel_path)
        edits = list(staged.get("edits") or [])
        if not any(e.get("path") == clean_target for e in edits):
            raise NotFoundError(f"No pending staged edit found for '{clean_target}'.")

        remaining = [e for e in edits if e.get("path") != clean_target]
        if remaining:
            staged["edits"] = remaining
            ws.staged_changes_json = staged
        else:
            ws.staged_changes_json = None
        hist = list(ws.conversation_history_json or [])
        hist.append({
            "role": "assistant",
            "content": f"Rejected staged change for `{clean_target}`. Original file remains untouched.",
            "changed_files": [],
            "status": "rejected",
            "ts": utcnow_iso(),
        })
        ws.conversation_history_json = hist
        db.commit()
        db.refresh(ws)
        return clean_target

    def undo_last_change(self, db: Session, ws: CodeWorkspace) -> list[str]:
        latest = (
            db.query(WorkspaceFileVersion)
            .filter(
                WorkspaceFileVersion.workspace_id == ws.id,
                WorkspaceFileVersion.user_id == ws.user_id,
                WorkspaceFileVersion.action != "restore",
            )
            .order_by(WorkspaceFileVersion.created_at.desc())
            .first()
        )
        if not latest:
            raise ValidationError("No previous file changes available to undo.")

        batch = (
            db.query(WorkspaceFileVersion)
            .filter(
                WorkspaceFileVersion.workspace_id == ws.id,
                WorkspaceFileVersion.user_id == ws.user_id,
                WorkspaceFileVersion.change_id == latest.change_id,
            )
            .all()
        )
        restored: list[str] = []
        for ver in batch:
            clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, ver.file_path)
            if ver.previous_content is None:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(ver.previous_content, encoding="utf-8")
            restored.append(clean_rel)
            db.delete(ver)

        ws.staged_changes_json = None
        hist = list(ws.conversation_history_json or [])
        hist.append(
            {
                "role": "assistant",
                "content": f"Undid last change set and restored {len(restored)} file(s).",
                "changed_files": restored,
                "status": "undone",
                "ts": utcnow_iso(),
            }
        )
        ws.conversation_history_json = hist
        db.commit()
        self._reindex(db, ws)
        return restored

    def export_zip(self, ws: CodeWorkspace) -> tuple[str, bytes]:
        files = self.read_all_files(ws)
        safe_slug = re.sub(r"[^A-Za-z0-9_-]", "-", ws.name).strip("-") or "workspace-project"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, content in sorted(files.items()):
                zf.writestr(f"{safe_slug}/{rel}", content.encode("utf-8"))
        return f"{safe_slug}.zip", buf.getvalue()

    def delete_workspace(self, db: Session, ws: CodeWorkspace) -> None:
        ws_root = self.get_workspace_root(ws.user_id, ws.id)
        db.delete(ws)
        db.commit()
        if ws_root.exists():
            shutil.rmtree(ws_root, ignore_errors=True)

    def serialize_summary(self, ws: CodeWorkspace) -> dict[str, Any]:
        profile = ws.profile_json or {}
        staged = ws.staged_changes_json or {}
        return {
            "id": ws.id,
            "name": ws.name,
            "description": ws.description,
            "project_id": ws.project_id,
            "conversation_id": ws.conversation_id,
            "file_count": len(ws.file_manifest_json or []),
            "excluded_count": len(ws.excluded_files_json or []),
            "has_staged_changes": staged.get("status") == "pending",
            "architecture": profile.get("architecture", "general"),
            "languages": profile.get("languages", []),
            "created_at": ws.created_at,
            "updated_at": ws.updated_at,
        }

    def serialize_detail(self, db: Session, ws: CodeWorkspace) -> dict[str, Any]:
        staged_map = self._staged_edits_map(ws)
        files_out: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for entry in ws.file_manifest_json or []:
            p = entry["path"]
            seen_paths.add(p)
            st = staged_map.get(p)
            files_out.append({**entry, "staged_action": st.get("action") if st else None})
        for p, st in staged_map.items():
            if p not in seen_paths and st.get("action") == "create":
                files_out.append(
                    {
                        "path": p,
                        "size_bytes": len((st.get("updated_content") or "").encode("utf-8")),
                        "language": detect_language(p),
                        "role": classify_file_role(p),
                        "hash": "",
                        "has_redacted_secrets": False,
                        "staged_action": "create",
                    }
                )
        files_out.sort(key=lambda x: x["path"])

        recent_versions = (
            db.query(WorkspaceFileVersion)
            .filter(WorkspaceFileVersion.workspace_id == ws.id, WorkspaceFileVersion.user_id == ws.user_id)
            .order_by(WorkspaceFileVersion.created_at.desc())
            .limit(40)
            .all()
        )
        return {
            "id": ws.id,
            "name": ws.name,
            "description": ws.description,
            "project_id": ws.project_id,
            "conversation_id": ws.conversation_id,
            "profile": ws.profile_json or {},
            "files": files_out,
            "excluded_files": ws.excluded_files_json or [],
            "staged_changes": ws.staged_changes_json,
            "last_verification": ws.last_verification_json,
            "conversation_history": ws.conversation_history_json or [],
            "versions": [
                {
                    "id": v.id,
                    "change_id": v.change_id,
                    "file_path": v.file_path,
                    "action": v.action,
                    "summary": v.summary,
                    "created_at": v.created_at.isoformat(),
                }
                for v in recent_versions
            ],
            "can_undo": len(recent_versions) > 0,
            "diff_stats": compute_staged_diff_summary(ws.staged_changes_json),
            "created_at": ws.created_at,
            "updated_at": ws.updated_at,
        }

    def get_workspace_git_status(self, ws: CodeWorkspace) -> dict[str, Any]:
        """Strictly read-only Git status inspector for a workspace (never commits, adds, or pushes)."""
        files_dir = self.get_files_dir(ws.user_id, ws.id)
        if not (files_dir / ".git").exists():
            return {
                "available": False,
                "branch": None,
                "staged_count": 0,
                "unstaged_count": 0,
                "untracked_count": 0,
                "additions": 0,
                "deletions": 0,
                "files": [],
                "note": "No Git repository in this uploaded workspace. ASCEN AI draft staging is tracked separately.",
            }
        import shutil
        import subprocess
        git_bin = shutil.which("git")
        if not git_bin:
            return {"available": False, "branch": None, "staged_count": 0, "unstaged_count": 0, "untracked_count": 0, "additions": 0, "deletions": 0, "files": [], "note": "Git CLI unavailable."}
        try:
            st = subprocess.run(
                [git_bin, "-C", str(files_dir), "status", "--porcelain=v1", "-b"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if st.returncode != 0:
                return {"available": False, "branch": None, "staged_count": 0, "unstaged_count": 0, "untracked_count": 0, "additions": 0, "deletions": 0, "files": [], "note": "Could not read Git status."}
            branch = None
            staged_count = 0
            unstaged_count = 0
            untracked_count = 0
            git_files: list[dict[str, str]] = []
            for ln in st.stdout.splitlines():
                if ln.startswith("## "):
                    branch = ln[3:].split("...")[0].strip()
                    continue
                if len(ln) < 3:
                    continue
                idx_s, wt_s, path_s = ln[0], ln[1], ln[3:].strip()
                if idx_s == "?" and wt_s == "?":
                    untracked_count += 1
                    git_files.append({"path": path_s, "status": "untracked", "area": "unstaged"})
                else:
                    if idx_s != " ":
                        staged_count += 1
                    if wt_s != " ":
                        unstaged_count += 1
                    git_files.append({"path": path_s, "status": f"{idx_s}{wt_s}".strip(), "area": "staged" if idx_s != " " else "unstaged"})
            ns = subprocess.run(
                [git_bin, "-C", str(files_dir), "diff", "--numstat"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            adds = 0
            dels = 0
            if ns.returncode == 0:
                for ln in ns.stdout.splitlines():
                    parts = ln.split("\t")
                    if len(parts) >= 2:
                        if parts[0].isdigit():
                            adds += int(parts[0])
                        if parts[1].isdigit():
                            dels += int(parts[1])
            return {
                "available": True,
                "branch": branch,
                "staged_count": staged_count,
                "unstaged_count": unstaged_count,
                "untracked_count": untracked_count,
                "additions": adds,
                "deletions": dels,
                "files": git_files[:100],
                "note": "Read-only Git status. AI draft staging is separate; commits require explicit approval.",
            }
        except Exception:
            return {"available": False, "branch": None, "staged_count": 0, "unstaged_count": 0, "untracked_count": 0, "additions": 0, "deletions": 0, "files": [], "note": "Git status check failed."}


workspace_service = WorkspaceService()
