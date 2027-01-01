"""Shared context-aware file reference resolver & PDF export helper.

Reused by both Code Workspace (`WorkspaceToolExecutor` / `CodingAgentLoop`) and
AI Chat (`AscenAgent`). Strictly reuses `file_generation_service` and the
existing pure-Python `build_pdf_bytes` generator (no duplicate PDF engine).

Security guarantees:
- Blocks path traversal, absolute paths, symlinks, `.env`, secrets, and binaries.
- Enforces ZIP entry count and uncompressed byte limits (blocks ZIP bombs / Zip Slip).
- Never fabricates download links or file contents.
- Never executes source code.
"""

from __future__ import annotations

import io
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.exceptions import ValidationError
from app.database.models import FileRecord, Message
from app.security.file_validation import resolve_user_storage_path
from app.services.file_generation_service import (
    MAX_ZIP_ENTRIES,
    MAX_ZIP_UNCOMPRESSED_BYTES,
    FileGenerationService,
    GeneratedFileSpec,
    file_generation_service,
    sanitize_generated_filename,
)

SOURCE_CODE_EXTENSIONS: set[str] = {
    ".py", ".pyi", ".java", ".kt", ".kts", ".js", ".mjs", ".cjs", ".jsx",
    ".ts", ".tsx", ".c", ".h", ".cpp", ".cc", ".hpp", ".cs", ".go", ".rs",
    ".php", ".rb", ".swift", ".dart", ".r", ".sh", ".bash", ".sql", ".html",
    ".htm", ".css", ".scss", ".sass", ".less",
}

DOC_EXTENSIONS: set[str] = {
    ".md", ".markdown", ".txt", ".rst", ".csv", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".xml", ".example",
}

READABLE_TEXT_EXTENSIONS: set[str] = SOURCE_CODE_EXTENSIONS | DOC_EXTENSIONS

_BOILERPLATE_NAMES: set[str] = {
    "readme.md", "readme.txt", "readme.rst", "readme",
    "license", "license.md", "license.txt",
    "changelog.md", "changelog.txt", "contributing.md", "security.md", "code_of_conduct.md",
    "requirements.txt", "requirements-dev.txt", "requirements-prod.txt",
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "tsconfig.json", "jsconfig.json", "pyproject.toml", "setup.py", "setup.cfg",
    "pipfile", "pipfile.lock", "poetry.lock",
    "composer.json", "composer.lock",
    "cargo.toml", "cargo.lock", "go.mod", "go.sum",
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
    "cmakelists.txt", "makefile", "dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "application.properties", "application.yml", "application.yaml",
    ".gitignore", ".dockerignore", ".editorconfig",
    ".eslintrc", ".eslintrc.json", ".eslintrc.js", ".eslintrc.cjs",
    ".prettierrc", ".prettierrc.json", ".prettierrc.js",
    ".env.example", ".env.sample", ".env.template",
}

_CONFIG_FILE_RE = re.compile(
    r"(?:^|/)(?:"
    r"vite|webpack|rollup|babel|eslint|prettier|tailwind|postcss|next|nuxt|jest|vitest|pytest|mypy|ruff|playwright|cypress"
    r")\.config\.[a-z0-9]+$|"
    r"\.(?:lock|ini|cfg|conf|toml|ya?ml|properties)$|"
    r"(?:^|/)requirements[-_a-z0-9]*\.txt$|"
    r"(?:^|/)tsconfig(?:\.[a-z0-9_-]+)?\.json$|"
    r"(?:^|/)docker-compose(?:\.[a-z0-9_-]+)?\.ya?ml$|"
    r"(?:^|/)\.env\.(?:example|sample|template)$",
    re.IGNORECASE,
)

_MAIN_ENTRY_STEMS: set[str] = {
    "main", "app", "index", "server", "program", "application", "run", "cli", "manage", "wsgi", "asgi",
}


def is_irrelevant_for_code_pdf(rel_path: str) -> bool:
    """True for docs, dependency manifests, config files, and lock files."""
    norm = (rel_path or "").replace("\\", "/").strip()
    base = Path(norm).name.lower()
    if base in _BOILERPLATE_NAMES or base.startswith("readme"):
        return True
    if _CONFIG_FILE_RE.search(norm):
        return True
    ext = Path(base).suffix.lower()
    return ext in DOC_EXTENSIONS


def is_source_code_candidate(rel_path: str) -> bool:
    """True for real source-code files excluding configs, manifests, and docs."""
    norm = (rel_path or "").replace("\\", "/").strip()
    ext = Path(norm).suffix.lower()
    return ext in SOURCE_CODE_EXTENSIONS and not is_irrelevant_for_code_pdf(norm)


def is_main_entry_source(rel_path: str) -> bool:
    """True for conventional main/executable entry-point source filenames across languages."""
    if not is_source_code_candidate(rel_path):
        return False
    stem = Path(rel_path).stem.lower()
    return stem in _MAIN_ENTRY_STEMS

_SECRET_PATH_RE = re.compile(
    r"(?i)(^|/)\.env($|\.(?!example$|sample$|template$).+)|"
    r"(^|/)(credentials|secrets?)\.(json|ya?ml|toml|txt|py|ini)$|"
    r"(^|/)id_(rsa|ed25519|ecdsa|dsa)$|"
    r"(^|/)service[-_]?account.*\.json$|"
    r"\.(pem|key|p12|pfx|jks|keystore|kdbx)$"
)

_EXT_TO_FENCE: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "jsx",
    ".ts": "typescript", ".tsx": "tsx",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp",
    ".cs": "csharp", ".go": "go", ".rs": "rust",
    ".php": "php", ".rb": "ruby", ".swift": "swift", ".dart": "dart",
    ".r": "r", ".sh": "bash", ".bash": "bash", ".sql": "sql",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "scss",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
    ".xml": "xml", ".csv": "csv", ".md": "markdown", ".txt": "text",
}

_LANG_EXT_HINTS: list[tuple[re.Pattern[str], set[str]]] = [
    (re.compile(r"\b(?:python|py)\b", re.IGNORECASE), {".py", ".pyi"}),
    (re.compile(r"\b(?:javascript|js|node)\b", re.IGNORECASE), {".js", ".mjs", ".cjs", ".jsx"}),
    (re.compile(r"\b(?:typescript|ts)\b", re.IGNORECASE), {".ts", ".tsx"}),
    (re.compile(r"\bjava\b", re.IGNORECASE), {".java"}),
    (re.compile(r"\bkotlin\b", re.IGNORECASE), {".kt", ".kts"}),
    (re.compile(r"\b(?:c\+\+|cpp)(?!\w)", re.IGNORECASE), {".cpp", ".cc", ".hpp"}),
    (re.compile(r"\b(?:c#|csharp|dotnet)\b", re.IGNORECASE), {".cs"}),
    (re.compile(r"\b(?:go|golang)\b", re.IGNORECASE), {".go"}),
    (re.compile(r"\brust\b", re.IGNORECASE), {".rs"}),
    (re.compile(r"\bphp\b", re.IGNORECASE), {".php"}),
    (re.compile(r"\bruby\b", re.IGNORECASE), {".rb"}),
    (re.compile(r"\bswift\b", re.IGNORECASE), {".swift"}),
    (re.compile(r"\bdart\b", re.IGNORECASE), {".dart"}),
    (re.compile(r"\bsql\b", re.IGNORECASE), {".sql"}),
    (re.compile(r"\b(?:bash|shell)\b", re.IGNORECASE), {".sh", ".bash"}),
    (re.compile(r"\bhtml\b", re.IGNORECASE), {".html", ".htm"}),
    (re.compile(r"\bcss\b", re.IGNORECASE), {".css", ".scss"}),
    (re.compile(r"\b(?:readme|markdown|docs?|documentation)\b", re.IGNORECASE), {".md", ".markdown", ".rst"}),
    (re.compile(r"\b(?:c\s+file|c\s+source|c\s+program)\b", re.IGNORECASE), {".c", ".h"}),
]

_ALL_FILES_RE = re.compile(
    r"\b(?:all\s+(?:the\s+)?(?:source\s+)?files?|every\s+file|entire\s+project|whole\s+project|multiple\s+files?|combined\s+pdf|all\s+code)\b",
    re.IGNORECASE,
)
_CODE_FILE_ROLE_RE = re.compile(
    r"\b(?:code\s+file|source\s+file|source\s+code|the\s+code|program\s+file|script\s+file|main\s+file|implementation\s+file)\b",
    re.IGNORECASE,
)
_DEICTIC_FILE_RE = re.compile(
    r"\b(?:this\s+file|that\s+file|the\s+file|previous\s+(?:generated\s+)?file|last\s+(?:generated\s+)?file|same\s+file|it|this\s+code|that\s+code|this\s+program|that\s+program|this\s+script)\b",
    re.IGNORECASE,
)

_LANG_TO_DEFAULT_FILE: dict[str, str] = {
    "python": "main.py", "py": "main.py",
    "java": "Main.java", "kotlin": "Main.kt",
    "javascript": "main.js", "js": "main.js", "node": "main.js",
    "typescript": "main.ts", "ts": "main.ts",
    "c": "main.c", "cpp": "main.cpp", "c++": "main.cpp",
    "csharp": "Program.cs", "cs": "Program.cs", "c#": "Program.cs",
    "go": "main.go", "golang": "main.go", "rust": "main.rs",
    "php": "main.php", "ruby": "main.rb", "swift": "main.swift",
    "dart": "main.dart", "r": "main.R", "bash": "script.sh", "sh": "script.sh",
    "sql": "query.sql", "html": "index.html", "css": "styles.css",
    "markdown": "README.md", "md": "README.md",
}
_FENCED_CODE_BLOCK_RE = re.compile(r"```([A-Za-z0-9_+#-]*)\s*\r?\n(.*?)\r?\n```", re.DOTALL)


def _normalize_dt_key(dt: Any) -> float:
    if dt is None:
        return 0.0
    try:
        return dt.timestamp()
    except Exception:
        return 0.0


def _extract_code_execution_files(msg: Message) -> dict[str, str]:
    """Extracts safe readable source files from a completed code_execution artifact."""
    out: dict[str, str] = {}
    for art in (msg.artifacts or []):
        if not isinstance(art, dict) or art.get("type") != "code_execution":
            continue
        files = art.get("files")
        lang = str(art.get("language") or "").lower()
        default_name = str(art.get("entry_file") or _LANG_TO_DEFAULT_FILE.get(lang) or "main.txt")
        if isinstance(files, list):
            for entry in files:
                if not isinstance(entry, dict):
                    continue
                rel = str(entry.get("path") or entry.get("name") or default_name).replace("\\", "/").strip()
                content = entry.get("content")
                if isinstance(content, str) and content.strip() and is_safe_readable_path(rel):
                    out[rel] = content
        elif isinstance(files, dict):
            for rel, content in files.items():
                clean_rel = str(rel).replace("\\", "/").strip()
                if isinstance(content, str) and content.strip() and is_safe_readable_path(clean_rel):
                    out[clean_rel] = content
    return out


def _extract_fenced_code_files(text: str) -> list[tuple[str, str]]:
    """Extracts fenced code blocks from assistant markdown as fallback source files."""
    found: list[tuple[str, str]] = []
    for idx, match in enumerate(_FENCED_CODE_BLOCK_RE.finditer(text or ""), start=1):
        lang = (match.group(1) or "").strip().lower()
        body = match.group(2) or ""
        if not body.strip() or lang in ("json", "text", "txt", "output", "console"):
            continue
        fname = _LANG_TO_DEFAULT_FILE.get(lang, f"snippet_{idx}.txt")
        if is_safe_readable_path(fname):
            found.append((fname, body))
    return found
_ZIP_REF_RE = re.compile(
    r"\b(?:zip|archive|bundle|previous\s+zip|this\s+zip|that\s+zip|the\s+zip)\b",
    re.IGNORECASE,
)
_FILENAME_IN_PROMPT_RE = re.compile(
    r"([A-Za-z0-9_./-]+\.(?:py|pyi|java|kt|kts|js|mjs|cjs|jsx|ts|tsx|c|h|cpp|cc|hpp|cs|go|rs|php|rb|swift|dart|r|sh|bash|sql|html|htm|css|scss|md|markdown|txt|rst|json|yaml|yml|toml|ini|cfg|xml|csv))",
    re.IGNORECASE,
)

# Explicit references to an existing source/code/doc/archive file that should be
# exported verbatim to PDF (rather than authored by the LLM from scratch).
_EXPLICIT_EXISTING_FILE_REF_RE = re.compile(
    r"\b(?:this|that|the|previous|last|latest|current|active|same|attached|uploaded|generated|existing|above)\s+"
    r"(?:(?:python|py|java|javascript|js|typescript|ts|kotlin|c\+\+|cpp|c#|csharp|go|golang|rust|php|ruby|swift|dart|r|sql|bash|shell|html|css|source|code|program|script|main|implementation|workspace|project|markdown|readme)\s+)*"
    r"(?:files?|programs?|scripts?|readme)\b|"
    r"\b(?:code|source)\s+(?:file|code)\b|"
    r"\b(?:of|for|from|convert|export)\s+(?:the\s+|this\s+|that\s+)?(?:source\s+)?code\b|"
    r"\b(?:the|this|that|previous|last|current|active|attached|uploaded|existing)\s+(?:source|readme|workspace|markdown)\b|"
    r"\b(?:of|for|from)\s+(?:the\s+)?readme\b|"
    r"\breadme\s+(?:as|to|into)\s+(?:a\s+)?pdf\b|"
    r"\b(?:attached|uploaded|existing)\s+(?:doc|document)\b|"
    r"\b(?:pdf\s+for|pdf\s+of)\s+(?:the\s+)?(?:python|java|javascript|js|typescript|ts|kotlin|c\+\+|cpp|c#|go|rust|php|ruby|swift|dart|sql|bash|shell|html|css)\s+(?:code|source|file|program|script)\b|"
    r"\b(?:export|convert|save|turn|make)\s+(?:the\s+|this\s+|that\s+)?(?:python|java|javascript|js|typescript|ts|kotlin|c\+\+|cpp|c#|go|rust|php|ruby|swift|dart|sql|bash|shell|html|css)\s+(?:code|source|file|program|script)\b",
    re.IGNORECASE,
)

# Short, standalone deictic PDF requests with no authored topic ("make pdf for this", "pdf please").
_TERSE_DEICTIC_PDF_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can\s+you\s+)?(?:make|generate|create|export|convert|save|give\s+me|get\s+me|send\s+me|need|want)\s+)?"
    r"(?:a\s+|the\s+)?pdf(?:\s+version|\s+copy|\s+export)?"
    r"(?:\s+(?:for|of|from)\s+(?:this|that|it|the\s+above|above|previous|last|latest))?"
    r"(?:\s+please)?\s*[.!?]?\s*$|"
    r"^\s*(?:please\s+)?(?:convert|export|save|turn)\s+(?:this|that|it|the\s+above|above)\s+(?:to|into|as)\s+(?:a\s+|the\s+)?pdf(?:\s+please)?\s*[.!?]?\s*$",
    re.IGNORECASE,
)

# Signals that the user wants a newly authored/formatted PDF report or document,
# NOT a verbatim dump of an unrelated earlier file from conversation history.
_AUTHORED_PDF_CONTENT_RE = re.compile(
    r"\b(?:explaining|explain|about|describing|describe|covering|cover|guide\s+(?:on|to|for)|tutorial\s+(?:on|for)|"
    r"overview\s+of|introduction\s+to|comparison\s+(?:of|between)|compare|summary\s+of|study\s+guide|"
    r"detailed\s+pdf\s+report|pdf\s+report\s+(?:on|about|explaining)|"
    r"from\s+the\s+following|include\s+(?:headings|examples|comparison|tables?|bullet|numbered|sections?|conclusion))\b",
    re.IGNORECASE,
)


def _latest_turn_is_code_or_zip(
    db: Optional[Session],
    *,
    user_id: str,
    conversation_id: Optional[str],
) -> bool:
    """True when the most recent assistant output or archive in the chat is code/ZIP (not plain prose)."""
    if db is None or not conversation_id:
        return False
    latest_msg = (
        db.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.role == "assistant",
            Message.is_active.is_(True),
        )
        .order_by(Message.created_at.desc())
        .first()
    )
    latest_zip = (
        db.query(FileRecord)
        .filter(
            FileRecord.user_id == user_id,
            FileRecord.conversation_id == conversation_id,
            FileRecord.mime_type == "application/zip",
            FileRecord.status == "ready",
        )
        .order_by(FileRecord.created_at.desc())
        .first()
    )
    msg_ts = _normalize_dt_key(latest_msg.created_at) if latest_msg is not None else 0.0
    zip_ts = _normalize_dt_key(latest_zip.created_at) if latest_zip is not None else 0.0
    if latest_zip is not None and zip_ts >= msg_ts:
        return True
    if latest_msg is None:
        return False
    for art in (latest_msg.artifacts or []):
        if isinstance(art, dict) and art.get("type") in ("code_execution", "project_bundle"):
            return True
        if isinstance(art, dict) and art.get("type") == "generated_file" and str(art.get("extension") or "").lower() == ".zip":
            return True
    return False


def should_resolve_existing_file_for_pdf(
    prompt: str,
    *,
    db: Optional[Session] = None,
    user_id: str = "",
    conversation_id: Optional[str] = None,
    attached_files: Optional[list[FileRecord]] = None,
    has_active_workspace_file: bool = False,
) -> bool:
    """Decides whether a PDF request asks to export an existing file vs author a new PDF.

    Prevents topical/instructional PDF requests (e.g., "Create a detailed PDF report explaining AI...")
    and compound prompts ("Explain machine learning ... and make pdf for this") from being hijacked
    by unrelated source files or fenced code blocks from earlier in the conversation.
    """
    text = (prompt or "").strip()
    if not text:
        return False

    # 1. Explicit non-.pdf filename mentioned in prompt (e.g. app.py, README.md, Main.java)
    if any(
        not m.group(1).lower().endswith(".pdf")
        for m in _FILENAME_IN_PROMPT_RE.finditer(text)
    ):
        return True

    # 2. Explicit ZIP / archive source or multi-file project export request
    if _ZIP_REF_RE.search(text) or _ALL_FILES_RE.search(text):
        return True

    # 3. Explicit reference to an existing file / code file / source / README
    if _EXPLICIT_EXISTING_FILE_REF_RE.search(text):
        return True

    # 4. User explicitly attached a readable/ZIP file on THIS turn (unless clearly authoring a separate report)
    has_readable_attachment = any(
        (f.original_name or "").lower().endswith(".zip") or is_safe_readable_path(f.original_name or "")
        for f in (attached_files or [])
    )
    if has_readable_attachment and not _AUTHORED_PDF_CONTENT_RE.search(text):
        return True

    # 5. Pure short deictic follow-up ("make pdf for this", "pdf please")
    if _TERSE_DEICTIC_PDF_RE.search(text):
        if has_active_workspace_file:
            return True
        return _latest_turn_is_code_or_zip(db, user_id=user_id, conversation_id=conversation_id)

    return False


def is_safe_readable_path(rel_path: str) -> bool:
    norm = (rel_path or "").replace("\\", "/").strip()
    if not norm or "\x00" in norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p == ".." for p in parts):
        return False
    if _SECRET_PATH_RE.search(norm):
        return False
    fn = parts[-1].lower()
    if fn in ("readme", "license", "makefile", "dockerfile"):
        return True
    ext = Path(fn).suffix.lower()
    return ext in READABLE_TEXT_EXTENSIONS


def inspect_zip_safe(zip_bytes: bytes) -> list[dict[str, Any]]:
    """Safely lists readable text/source files inside a ZIP archive (never extracts to disk)."""
    if not zip_bytes:
        return []
    entries: list[dict[str, Any]] = []
    total_uncompressed = 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES + 20:
            raise ValidationError("ZIP archive exceeds maximum entry limit.")
        for info in infos:
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").strip()
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise ValidationError("ZIP archive exceeds maximum uncompressed size limit.")
            if not is_safe_readable_path(rel):
                continue
            ext = Path(rel).suffix.lower()
            base = Path(rel).name.lower()
            entries.append({
                "path": rel,
                "basename": Path(rel).name,
                "size_bytes": int(info.file_size),
                "ext": ext,
                "is_source": ext in SOURCE_CODE_EXTENSIONS,
                "is_doc": ext in DOC_EXTENSIONS,
                "is_boilerplate": base in _BOILERPLATE_NAMES,
            })
    return entries


def read_zip_entry_text(zip_bytes: bytes, target_path: str, *, max_bytes: int = 500_000) -> str:
    norm_target = (target_path or "").replace("\\", "/").strip()
    if not is_safe_readable_path(norm_target):
        raise ValidationError(f"Refusing to read unsafe or unsupported ZIP entry: {target_path!r}")
    with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").strip()
            if rel == norm_target:
                if info.file_size > max_bytes:
                    raise ValidationError(f"File '{norm_target}' exceeds maximum readable size for PDF export.")
                raw = zf.read(info)
                if b"\x00" in raw[:512]:
                    raise ValidationError(f"File '{norm_target}' appears to be binary and cannot be exported as source PDF.")
                return raw.decode("utf-8", errors="replace")
    raise ValidationError(f"File '{norm_target}' was not found inside the ZIP archive.")


@dataclass
class ResolutionResult:
    status: str  # resolved | ambiguous | not_found
    selected: list[tuple[str, str]] = field(default_factory=list)  # [(path, content), ...]
    candidates: list[str] = field(default_factory=list)
    source_label: str = ""
    note: str = ""


def _match_filenames_in_prompt(prompt: str, paths: list[str]) -> list[str]:
    """Finds explicit source/doc filenames referenced in prompt (ignoring output .pdf name)."""
    mentioned = [
        m.group(1).replace("\\", "/").lstrip("./")
        for m in _FILENAME_IN_PROMPT_RE.finditer(prompt or "")
        if not m.group(1).lower().endswith(".pdf")
    ]
    if not mentioned:
        return []
    matched: list[str] = []
    by_lower = {p.lower(): p for p in paths}
    by_base: dict[str, list[str]] = {}
    for p in paths:
        by_base.setdefault(Path(p).name.lower(), []).append(p)

    for raw in mentioned:
        low = raw.lower()
        if low in by_lower and by_lower[low] not in matched:
            matched.append(by_lower[low])
            continue
        base_low = Path(raw).name.lower()
        hits = by_base.get(base_low) or []
        for h in hits:
            if h not in matched:
                matched.append(h)
    return matched


def select_paths_for_pdf(
    prompt: str,
    available_paths: list[str],
    *,
    recent_paths: Optional[list[str]] = None,
    pinned_paths: Optional[list[str]] = None,
    active_file: Optional[str] = None,
) -> tuple[str, list[str], str]:
    """Selects target file path(s) deterministically without hardcoding specific examples.

    Returns ``(status, selected_paths, note)`` where status is:
    ``"resolved"`` | ``"ambiguous"`` | ``"not_found"``.
    """
    safe_paths = [p for p in available_paths if is_safe_readable_path(p)]
    if not safe_paths:
        return "not_found", [], "No readable source or document files were found."

    text = (prompt or "").strip()

    # 1. Explicit filename(s) mentioned in prompt (e.g. "app.py", "README.md", "Main.java")
    explicit = _match_filenames_in_prompt(text, safe_paths)
    if explicit:
        return "resolved", explicit, "Matched explicitly named file(s)."

    # 2. User explicitly asked for all / multiple source files
    if _ALL_FILES_RE.search(text):
        src_files = [p for p in safe_paths if Path(p).suffix.lower() in SOURCE_CODE_EXTENSIONS]
        chosen = src_files if ("source" in text.lower() or "code" in text.lower()) and src_files else safe_paths
        return "resolved", chosen[:25], "Selected multiple files as requested."

    # 3. Language / document role hint (e.g. "the Python file", "the README")
    for pat, exts in _LANG_EXT_HINTS:
        if pat.search(text):
            is_doc_hint = "readme" in pat.pattern.lower() or "markdown" in pat.pattern.lower()
            if "readme" in pat.pattern.lower() and "readme" in text.lower():
                hits = [p for p in safe_paths if Path(p).name.lower().startswith("readme")]
            elif is_doc_hint:
                hits = [p for p in safe_paths if Path(p).suffix.lower() in exts]
            else:
                # Exclude config/setup/boilerplate files when selecting a programming language file
                raw_hits = [p for p in safe_paths if Path(p).suffix.lower() in exts]
                filtered_hits = [p for p in raw_hits if not is_irrelevant_for_code_pdf(p)]
                hits = filtered_hits or raw_hits
            if len(hits) == 1:
                return "resolved", hits, f"Matched requested file type ({Path(hits[0]).suffix or Path(hits[0]).name})."
            if len(hits) > 1:
                # Priority: active/pinned -> recent conversation -> sole main entry point -> ambiguous
                context_order = [p for p in ([active_file] if active_file else []) + list(pinned_paths or []) + list(recent_paths or []) if p in hits]
                if context_order:
                    return "resolved", [context_order[0]], "Matched requested file type using recent/active context."
                entry_hits = [p for p in hits if is_main_entry_source(p)]
                if len(entry_hits) == 1:
                    return "resolved", entry_hits, "Selected main executable source file for requested language."
                return "ambiguous", hits, f"Multiple matching files found ({', '.join(hits[:6])}). Which one would you like exported to PDF?"

    # 3b. Generic "code file" / "source file" / "source code" request (excludes docs & config/lock files)
    if _CODE_FILE_ROLE_RE.search(text):
        src_hits = [p for p in safe_paths if is_source_code_candidate(p)]
        if len(src_hits) == 1:
            return "resolved", src_hits, "Selected the sole source code file (excluding docs and config files)."
        if len(src_hits) > 1:
            # Priority 2/3: active/pinned source file -> recent conversation source file
            for cand_list, label in [
                ([active_file] if active_file else [], "Selected active source file from editor."),
                (list(pinned_paths or []), "Selected pinned source file."),
                (list(recent_paths or []), "Selected most recently referenced source file from conversation."),
            ]:
                for cp in cand_list:
                    if cp in src_hits:
                        return "resolved", [cp], label
                    base_matches = [s for s in src_hits if Path(s).name.lower() == Path(cp).name.lower()]
                    if len(base_matches) == 1:
                        return "resolved", base_matches, label
            # Priority 4: sole main executable source file
            entry_hits = [p for p in src_hits if is_main_entry_source(p)]
            if len(entry_hits) == 1:
                return "resolved", entry_hits, "Selected main executable source file in workspace/archive."
            return "ambiguous", src_hits, f"Multiple source code files found ({', '.join(src_hits[:6])}). Which one would you like exported to PDF?"

    # 4. Pinned files explicitly attached by user
    valid_pinned = [p for p in (pinned_paths or []) if p in safe_paths]
    if valid_pinned:
        return "resolved", valid_pinned, "Selected pinned/attached file(s)."

    # 5. Active file in Code Workspace editor (for "this file" / "that file")
    if active_file and active_file in safe_paths and _DEICTIC_FILE_RE.search(text):
        return "resolved", [active_file], "Selected active editor file."

    # 6. Recent conversation file references (never let boilerplate/README/configs hijack generic requests!)
    recent_valid: list[str] = []
    by_base_map: dict[str, list[str]] = {}
    for sp in safe_paths:
        by_base_map.setdefault(Path(sp).name.lower(), []).append(sp)
    for rp in (recent_paths or []):
        if rp in safe_paths and rp not in recent_valid:
            recent_valid.append(rp)
        else:
            hits = by_base_map.get(Path(rp).name.lower()) or []
            if len(hits) == 1 and hits[0] not in recent_valid:
                recent_valid.append(hits[0])
    recent_src = [p for p in recent_valid if is_source_code_candidate(p)]
    if recent_src:
        return "resolved", [recent_src[0]], "Selected most recently referenced source file."

    # 7. Deictic fallback: exclude docs/configs/manifests; pick sole source file or sole main entry point
    non_bp_sources = [p for p in safe_paths if is_source_code_candidate(p)]
    if len(non_bp_sources) == 1:
        return "resolved", non_bp_sources, "Selected the sole source file (excluding docs and config files)."
    entry_sources = [p for p in non_bp_sources if is_main_entry_source(p)]
    if len(entry_sources) == 1:
        return "resolved", entry_sources, "Selected the main executable source file (excluding docs and config files)."
    if len(safe_paths) == 1:
        return "resolved", safe_paths, "Selected the sole available file."

    # 8. Multiple plausible files → ask for clarification rather than guessing wrong
    return (
        "ambiguous",
        non_bp_sources if len(non_bp_sources) > 1 else safe_paths,
        "Multiple files exist. Please specify which file you want exported to PDF.",
    )


def format_files_as_pdf_markdown(
    files_to_render: list[tuple[str, str]],
    *,
    title: str = "",
    source_label: str = "",
) -> tuple[str, str, str]:
    """Formats one or more source/document files into clean Markdown for `build_pdf_bytes`.

    Returns ``(pdf_title, pdf_subtitle, markdown_content)``.
    Preserves source indentation and code verbatim inside fenced Courier code blocks.
    """
    if not files_to_render:
        raise ValidationError("No files were provided to render into PDF.")

    if len(files_to_render) == 1:
        rel_path, content = files_to_render[0]
        fname = Path(rel_path).name
        ext = Path(rel_path).suffix.lower()
        pdf_title = (title or "").strip() or fname
        if ext in (".md", ".markdown"):
            # Render Markdown documentation directly with headings/tables/lists
            subtitle = source_label or rel_path
            return pdf_title, subtitle, content
        fence = _EXT_TO_FENCE.get(ext, "")
        subtitle = source_label or f"Source File: {rel_path}"
        # Use a fence longer than any triple backticks contained in the source file
        ticks = "```"
        while ticks in (content or ""):
            ticks += "`"
        md = f"{ticks}{fence}\n{(content or '').rstrip()}\n{ticks}\n"
        return pdf_title, subtitle, md

    # Multi-file combined PDF
    pdf_title = (title or "").strip() or "Project Source Export"
    subtitle = source_label or f"{len(files_to_render)} file(s)"
    sections: list[str] = []
    for rel_path, content in files_to_render:
        ext = Path(rel_path).suffix.lower()
        if ext in (".md", ".markdown"):
            sections.append(f"## {rel_path}\n\n{(content or '').strip()}")
        else:
            fence = _EXT_TO_FENCE.get(ext, "")
            ticks = "```"
            while ticks in (content or ""):
                ticks += "`"
            sections.append(f"## {rel_path}\n\n{ticks}{fence}\n{(content or '').rstrip()}\n{ticks}")
    return pdf_title, subtitle, "\n\n---\n\n".join(sections) + "\n"


def derive_pdf_filename(files_to_render: list[tuple[str, str]], requested_name: Optional[str] = None) -> str:
    if requested_name and requested_name.strip():
        safe, _ = sanitize_generated_filename(requested_name.strip(), ".pdf")
        return safe
    if len(files_to_render) == 1:
        stem = Path(files_to_render[0][0]).stem or "document"
        safe, _ = sanitize_generated_filename(f"{stem}.pdf", ".pdf")
        return safe
    safe, _ = sanitize_generated_filename("project_source_code.pdf", ".pdf")
    return safe


def generate_pdf_from_files(
    db: Session,
    *,
    user_id: str,
    files_to_render: list[tuple[str, str]],
    output_filename: Optional[str] = None,
    title: str = "",
    subtitle: str = "",
    conversation_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    message_id: Optional[str] = None,
    selection_reason: Optional[str] = None,
    fg_service: Optional[FileGenerationService] = None,
) -> tuple[FileRecord, dict[str, Any]]:
    """Generates a real, pypdf-verified downloadable PDF using the existing file generation service."""
    svc = fg_service or file_generation_service
    pdf_name = derive_pdf_filename(files_to_render, output_filename)
    pdf_title, pdf_subtitle, md_content = format_files_as_pdf_markdown(
        files_to_render,
        title=title,
        source_label=subtitle,
    )
    spec = GeneratedFileSpec(
        filename=pdf_name,
        title=pdf_title,
        subtitle=pdf_subtitle,
        content=md_content,
    )
    record, artifact = svc.create_file(
        db,
        user_id=user_id,
        spec=spec,
        conversation_id=conversation_id,
        message_id=message_id,
        workspace_id=workspace_id,
    )
    # Persist workspace association & exported source file list inside metadata
    meta = dict(record.metadata_json or {})
    meta["source_files"] = [p for p, _ in files_to_render]
    if selection_reason:
        meta["selection_reason"] = selection_reason
    if workspace_id:
        meta["workspace_id"] = workspace_id
    record.metadata_json = meta
    db.commit()
    db.refresh(record)

    artifact = dict(artifact)
    art_meta = dict(artifact.get("metadata") or {})
    art_meta["source_files"] = [p for p, _ in files_to_render]
    if selection_reason:
        art_meta["selection_reason"] = selection_reason
    if workspace_id:
        art_meta["workspace_id"] = workspace_id
    artifact["metadata"] = art_meta
    if workspace_id:
        artifact["workspace_id"] = workspace_id
    return record, artifact


def resolve_files_from_conversation_and_attachments(
    db: Session,
    *,
    user_id: str,
    conversation_id: str,
    prompt: str,
    attached_files: Optional[list[FileRecord]] = None,
    workspace_files: Optional[dict[str, str]] = None,
    active_file: Optional[str] = None,
    pinned_paths: Optional[list[str]] = None,
) -> ResolutionResult:
    """Resolves referenced file(s) across attached uploads, previous ZIPs, and workspace files."""
    # Gather recent filenames mentioned in conversation messages (newest first)
    recent_paths: list[str] = []
    if conversation_id:
        msgs = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.is_active.is_(True),
            )
            .order_by(Message.created_at.desc())
            .limit(12)
            .all()
        )
        for msg in msgs:
            # Avoid feedback loops where earlier generated PDF summaries (e.g. README.pdf) or
            # boilerplate docs crowd out actual source code files for "this file" / "code file".
            has_pdf_artifact = any(
                isinstance(a, dict) and a.get("type") == "generated_file" and str(a.get("extension") or "").lower() == ".pdf"
                for a in (msg.artifacts or [])
            )
            if has_pdf_artifact and msg.role == "assistant":
                continue
            for m in _FILENAME_IN_PROMPT_RE.finditer(msg.content or ""):
                cand = m.group(1).replace("\\", "/").lstrip("./")
                if cand.lower().endswith(".pdf") or is_irrelevant_for_code_pdf(cand):
                    continue
                if cand not in recent_paths:
                    recent_paths.append(cand)

    # 1. Check explicitly attached ZIP or source/text files first
    attached_zips = [f for f in (attached_files or []) if (f.original_name or "").lower().endswith(".zip")]
    attached_text = [f for f in (attached_files or []) if is_safe_readable_path(f.original_name or "")]

    if attached_text and not _ZIP_REF_RE.search(prompt or ""):
        contents: dict[str, str] = {}
        for rec in attached_text:
            try:
                p = resolve_user_storage_path(user_id, rec.stored_name)
                if p.exists() and p.is_file():
                    contents[os.path.basename(rec.original_name)] = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
        if contents:
            st, chosen, note = select_paths_for_pdf(prompt, list(contents.keys()), recent_paths=recent_paths)
            if st == "resolved":
                return ResolutionResult(status="resolved", selected=[(p, contents[p]) for p in chosen], source_label="Attached file", note=note)
            if st == "ambiguous":
                return ResolutionResult(status="ambiguous", candidates=chosen, note=note)

    # 2. Check workspace files when a workspace is attached (unless user explicitly says "the previous ZIP")
    if workspace_files and not _ZIP_REF_RE.search(prompt or ""):
        st, chosen, note = select_paths_for_pdf(
            prompt,
            list(workspace_files.keys()),
            recent_paths=recent_paths,
            pinned_paths=pinned_paths,
            active_file=active_file,
        )
        if st == "resolved":
            return ResolutionResult(
                status="resolved",
                selected=[(p, workspace_files[p]) for p in chosen],
                source_label="Code Workspace",
                note=note,
            )
        if st == "ambiguous":
            # Also check if a single explicit filename in prompt matched a recent ZIP before returning ambiguous
            return ResolutionResult(status="ambiguous", candidates=chosen, note=note)

    # 3. Gather conversation messages once for ZIP vs code_execution timestamp-aware resolution
    conv_msgs: list[Message] = []
    if conversation_id:
        conv_msgs = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.is_active.is_(True),
            )
            .order_by(Message.created_at.desc())
            .limit(12)
            .all()
        )

    latest_exec_msg: Optional[Message] = None
    latest_exec_files: dict[str, str] = {}
    for cm in conv_msgs:
        extracted = _extract_code_execution_files(cm)
        if extracted:
            latest_exec_msg = cm
            latest_exec_files = extracted
            break

    # 3a. Check attached or conversation ZIP archives (most recent ZIP first!)
    candidate_zips: list[FileRecord] = list(attached_zips)
    if conversation_id:
        conv_zips = (
            db.query(FileRecord)
            .filter(
                FileRecord.user_id == user_id,
                FileRecord.conversation_id == conversation_id,
                FileRecord.mime_type == "application/zip",
                FileRecord.status == "ready",
            )
            .order_by(FileRecord.created_at.desc())
            .limit(5)
            .all()
        )
        existing_ids = {z.id for z in candidate_zips}
        candidate_zips.extend(z for z in conv_zips if z.id not in existing_ids)

    # If user did NOT attach/mention a ZIP explicitly and a code_execution artifact is NEWER than
    # the newest conversation ZIP, prefer the newer generated code_execution file(s).
    prefer_exec_over_zip = bool(
        latest_exec_msg is not None
        and latest_exec_files
        and not attached_zips
        and not _ZIP_REF_RE.search(prompt or "")
        and (
            not candidate_zips
            or _normalize_dt_key(latest_exec_msg.created_at) > _normalize_dt_key(candidate_zips[0].created_at)
        )
    )
    if prefer_exec_over_zip:
        st, chosen, note = select_paths_for_pdf(prompt, list(latest_exec_files.keys()), recent_paths=recent_paths)
        if st == "resolved":
            return ResolutionResult(
                status="resolved",
                selected=[(p, latest_exec_files[p]) for p in chosen],
                source_label="Generated code in conversation",
                note=note,
            )
        if st == "ambiguous":
            return ResolutionResult(status="ambiguous", candidates=chosen, note=note)

    for zrec in candidate_zips:
        try:
            zpath = resolve_user_storage_path(user_id, zrec.stored_name)
            if not zpath.exists() or not zpath.is_file():
                continue
            zbytes = zpath.read_bytes()
            entries = inspect_zip_safe(zbytes)
            paths = [e["path"] for e in entries]
            if not paths:
                continue
            st, chosen, note = select_paths_for_pdf(prompt, paths, recent_paths=recent_paths)
            if st == "resolved":
                selected = [(p, read_zip_entry_text(zbytes, p)) for p in chosen]
                return ResolutionResult(
                    status="resolved",
                    selected=selected,
                    source_label=f"From archive: {zrec.original_name}",
                    note=note,
                )
            if st == "ambiguous":
                return ResolutionResult(status="ambiguous", candidates=chosen, source_label=zrec.original_name, note=note)
        except ValidationError:
            continue

    # 3b. If a ZIP existed earlier but couldn't resolve, still try the latest code_execution artifact
    if latest_exec_files and not _ZIP_REF_RE.search(prompt or ""):
        st, chosen, note = select_paths_for_pdf(prompt, list(latest_exec_files.keys()), recent_paths=recent_paths)
        if st == "resolved":
            return ResolutionResult(
                status="resolved",
                selected=[(p, latest_exec_files[p]) for p in chosen],
                source_label="Generated code in conversation",
                note=note,
            )

    # 4. Check previously generated non-ZIP text/source/markdown FileRecords in this conversation
    if conversation_id:
        conv_docs = (
            db.query(FileRecord)
            .filter(
                FileRecord.user_id == user_id,
                FileRecord.conversation_id == conversation_id,
                FileRecord.mime_type != "application/zip",
                FileRecord.mime_type != "application/pdf",
                FileRecord.status == "ready",
            )
            .order_by(FileRecord.created_at.desc())
            .limit(10)
            .all()
        )
        doc_map: dict[str, FileRecord] = {}
        for rec in conv_docs:
            if is_safe_readable_path(rec.original_name or "") and rec.original_name not in doc_map:
                doc_map[rec.original_name] = rec
        if doc_map:
            st, chosen, note = select_paths_for_pdf(prompt, list(doc_map.keys()), recent_paths=recent_paths)
            if st == "resolved":
                selected_docs: list[tuple[str, str]] = []
                for name in chosen:
                    r = doc_map[name]
                    p = resolve_user_storage_path(user_id, r.stored_name)
                    if p.exists():
                        selected_docs.append((name, p.read_text(encoding="utf-8", errors="replace")))
                if selected_docs:
                    return ResolutionResult(status="resolved", selected=selected_docs, source_label="Conversation file", note=note)
            if st == "ambiguous":
                return ResolutionResult(status="ambiguous", candidates=chosen, note=note)

    # 5. Last fallback: most recent fenced code block from an assistant reply
    for cm in conv_msgs:
        blocks = _extract_fenced_code_files(cm.content or "")
        if not blocks:
            continue
        bmap = {name: body for name, body in blocks}
        st, chosen, note = select_paths_for_pdf(prompt, list(bmap.keys()), recent_paths=recent_paths)
        if st == "resolved":
            return ResolutionResult(
                status="resolved",
                selected=[(p, bmap[p]) for p in chosen],
                source_label="Generated code in conversation",
                note=note,
            )

    return ResolutionResult(status="not_found", note="No matching source file or ZIP archive found.")
