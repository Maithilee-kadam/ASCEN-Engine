"""Universal Multi-Language Code Execution Service for ASCEN AI Chat.

Single shared pipeline reusing:
- `language_adapter_registry` (per-language adapters, zero hardcoding in core engine)
- `docker_runner` (isolated Docker-only execution with `--network none`, non-root,
  read-only rootfs, dropped caps, no-new-privileges, CPU/RAM/PID/timeout limits)
- `redact_secrets` (zero API key / JWT / secret leakage in output or DB)

Pipeline:
User request
  -> Language detection
  -> Code extraction (single-file / multi-file / attachments / previous message)
  -> Runtime selection (adapter lookup + real Docker image availability check)
  -> Safe source preparation (isolated temp dir inside user storage, traversal-blocked)
  -> Approval validation (rejects network/host/unsafe flags)
  -> Isolated Docker execution (optional compile step + run step + optional test cases)
  -> stdin delivery
  -> stdout/stderr capture (bounded, secret-redacted)
  -> Persisted result delivery to chat (with guaranteed temp dir cleanup)

Never executes code on the host machine. Never simulates or fabricates output.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import logger
from app.database.models import ChatCodeExecution, FileRecord
from app.sandbox.docker_runner import (
    DockerSandboxRunner,
    ExecutionResult,
    SandboxConfig,
    docker_runner,
    redact_secrets,
)
from app.sandbox.execution_interpreter import (
    classify_program_kind,
    collect_output_files,
    interpret_execution_result,
    snapshot_workspace_files,
)
from app.sandbox.language_adapters import (
    LanguageAdapterRegistry,
    LanguageRuntimeAdapter,
    PreparedSource,
    language_adapter_registry,
)

MAX_EXECUTION_FILES = 25
MAX_SINGLE_SOURCE_BYTES = 256 * 1024  # 256 KB
MAX_TOTAL_SOURCE_BYTES = 1024 * 1024  # 1 MB
MAX_STDIN_BYTES = 64 * 1024  # 64 KB
MAX_TEST_CASES = 10

# Safe filename validation: blocks traversal, absolute paths, .env, secrets, null bytes
_SECRET_NAME_RE = re.compile(
    r"(?i)(^\.env($|\.)|credentials\.json$|secrets?\.(json|ya?ml|toml|txt|py)$|id_(rsa|ed25519|ecdsa|dsa)$)"
)
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Code execution intent detection for AI Chat
_EXEC_ACTION_RE = re.compile(
    r"\b("
    r"run|execute|exec|compile(?:\s+and\s+run)?|test\s+(?:this|the|my|it|that)"
    r"|evaluate|eval\s+this|try\s+running"
    r")\b",
    re.IGNORECASE,
)
_EXEC_NEGATIVE_RE = re.compile(
    r"^\s*(?:how\s+(?:do\s+i|can\s+i|to)\s+(?:run|execute|compile)|"
    r"what\s+(?:does|is|happens\s+when)|explain\s+|why\s+(?:does|is|won't)|"
    r"write\s+(?:a|an|me)\s+|create\s+(?:a|an|me)\s+|build\s+(?:a|an|me)\s+|"
    r"generate\s+(?:a|an|me)\s+)",
    re.IGNORECASE,
)
_EXEC_REF_PREV_RE = re.compile(
    r"\b(?:run|execute|compile\s+and\s+run|test)\s+(?:it|that|this|the\s+(?:code|program|script|snippet|above|previous)(?:\s+(?:code|program|script|snippet))?)\b",
    re.IGNORECASE,
)

# Inline fenced code block extraction
_FENCE_RE = re.compile(
    r"(?:(?:^|\n)[ \t]*(?:`{1,2}|filename\s*[:=]\s*|file\s*[:=]\s*|###?\s+)?"
    r"([A-Za-z0-9_./-]+\.[A-Za-z0-9_]+)[`:\s]*\n)?"
    r"```([A-Za-z0-9_+#.-]*)[ \t]*\n(.*?)```",
    re.DOTALL,
)
# First-line filename comment inside a code block (e.g., `// Main.java`, `# helper.py`, `-- query.sql`)
_FIRST_LINE_FILE_RE = re.compile(
    r"^\s*(?://|#|--|/\*)\s*(?:file(?:name)?\s*[:=]\s*)?([A-Za-z0-9_./-]+\.[A-Za-z0-9_]+)\s*(?:\*/)?\s*$"
)

# Natural-language language mentions (ordered specific -> general to prevent C matching C++/C#)
_LANG_MENTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("cpp", re.compile(r"\b(?:c\+\+|cpp|g\+\+)\b", re.IGNORECASE)),
    ("csharp", re.compile(r"(?:\bc#|\bcsharp\b|\.net\b|\bdotnet\b)", re.IGNORECASE)),
    ("typescript", re.compile(r"\b(?:typescript|ts)\b", re.IGNORECASE)),
    ("javascript", re.compile(r"\b(?:javascript|node\.?js|node|js)\b", re.IGNORECASE)),
    ("python", re.compile(r"\b(?:python3?|py)\b", re.IGNORECASE)),
    ("java", re.compile(r"\b(?:java|javac|jdk)\b", re.IGNORECASE)),
    ("kotlin", re.compile(r"\b(?:kotlin|kt|kotlinc)\b", re.IGNORECASE)),
    ("swift", re.compile(r"\bswift\b", re.IGNORECASE)),
    ("dart", re.compile(r"\bdart\b", re.IGNORECASE)),
    ("go", re.compile(r"\b(?:golang|go\s+(?:program|code|script|snippet|file|app))\b", re.IGNORECASE)),
    ("rust", re.compile(r"\b(?:rust|rustc|cargo)\b", re.IGNORECASE)),
    ("php", re.compile(r"\bphp\b", re.IGNORECASE)),
    ("ruby", re.compile(r"\b(?:ruby|rb)\b", re.IGNORECASE)),
    ("bash", re.compile(r"\b(?:bash|shell|sh)\b", re.IGNORECASE)),
    ("sql", re.compile(r"\b(?:sql|sqlite3?)\b", re.IGNORECASE)),
    ("r", re.compile(r"\b(?:rscript|r\s+(?:program|code|script|snippet))\b", re.IGNORECASE)),
    ("c", re.compile(r"(?<!\+)\b(?:c\s+(?:program|code|script|snippet|file)|gcc)\b", re.IGNORECASE)),
]

# Heuristic code fingerprinting when no fence tag or filename is provided
_CODE_FINGERPRINTS: list[tuple[str, re.Pattern[str]]] = [
    ("java", re.compile(r"\bpublic\s+static\s+void\s+main\s*\(\s*String\b|\bSystem\.out\.print", re.MULTILINE)),
    ("cpp", re.compile(r"#include\s*<iostream>|\bstd::cout\b|\busing\s+namespace\s+std\b", re.MULTILINE)),
    ("c", re.compile(r"#include\s*<stdio\.h>|\bprintf\s*\(", re.MULTILINE)),
    ("csharp", re.compile(r"\bConsole\.Write(?:Line)?\s*\(|\bnamespace\s+\w+\s*\{", re.MULTILINE)),
    ("go", re.compile(r"^\s*package\s+main\b|\bfmt\.Print", re.MULTILINE)),
    ("rust", re.compile(r"\bfn\s+main\s*\(\s*\)\s*\{|\bprintln!\s*\(", re.MULTILINE)),
    ("kotlin", re.compile(r"\bfun\s+main\s*\(", re.MULTILINE)),
    ("php", re.compile(r"<\?php\b", re.IGNORECASE)),
    ("sql", re.compile(r"^\s*(?:CREATE\s+TABLE|SELECT\s+.+\s+FROM|INSERT\s+INTO|WITH\s+\w+\s+AS)\b", re.IGNORECASE | re.MULTILINE)),
    ("bash", re.compile(r"^#!/(?:usr/)?bin/(?:env\s+)?(?:ba)?sh\b", re.MULTILINE)),
    ("swift", re.compile(r"\bimport\s+Foundation\b|\breadLine\s*\(\)", re.MULTILINE)),
    ("dart", re.compile(r"\bvoid\s+main\s*\(\s*(?:List<String>\s+\w+)?\s*\)\s*\{", re.MULTILINE)),
    ("typescript", re.compile(r":\s*(?:string|number|boolean|void|any)\b\s*(?:=|;|\)|\{)", re.MULTILINE)),
    ("javascript", re.compile(r"\bconsole\.log\s*\(|\bprocess\.stdin\b|\brequire\s*\(", re.MULTILINE)),
    ("ruby", re.compile(r"^\s*puts\s+|\bgets\.chomp\b", re.MULTILINE)),
    ("r", re.compile(r"<-|\bcat\s*\(|\bprint\s*\(\s*paste", re.MULTILINE)),
    ("python", re.compile(r"^\s*(?:def\s+\w+\s*\(|import\s+\w+|from\s+\w+\s+import|print\s*\()", re.MULTILINE)),
]

# Inline stdin extraction patterns
_STDIN_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?:with\s+)?(?:stdin|input(?:s)?)\s*[:=]\s*```[^\n]*\n(.*?)```", re.IGNORECASE | re.DOTALL),
    re.compile(r"(?:with\s+)?(?:stdin|input(?:s)?)\s*[:=]\s*`([^`]+)`", re.IGNORECASE),
    re.compile(r"(?:with\s+)?(?:stdin|input(?:s)?)\s*[:=]\s*[\"']([^\"']+)[\"']", re.IGNORECASE),
    re.compile(r"(?:with\s+)?(?:stdin|input(?:s)?)\s*[:=]\s*([^\n]+)", re.IGNORECASE),
    re.compile(r"\bwith\s+inputs?\s+([^\n]+?)(?:\s*$|\s*\.\s*$)", re.IGNORECASE),
]

_NETWORK_REQUEST_RE = re.compile(
    r"(?:--network\s+(?:host|bridge)|curl\s+https?://|wget\s+https?://|pip\s+install\s+|npm\s+install\s+)",
    re.IGNORECASE,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def sanitize_source_filename(raw_name: str, default_name: str) -> str:
    """Validates and normalizes a relative source filename for isolated sandbox prep."""
    name = (raw_name or "").replace("\\", "/").strip()
    if not name:
        return default_name
    if "\x00" in name:
        raise ValidationError("Source filename contains invalid null bytes.")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ValidationError("Absolute source file paths are not allowed.")
    parts = [p for p in name.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValidationError("Path traversal in source filename is not allowed.")
    for seg in parts:
        if _SECRET_NAME_RE.search(seg):
            raise ValidationError(f"Forbidden sensitive filename '{seg}'.")
        if not _SAFE_SEGMENT_RE.match(seg) or len(seg) > 100:
            raise ValidationError(f"Invalid source filename segment '{seg}'.")
    return "/".join(parts)


@dataclass
class DetectedExecutionIntent:
    should_execute: bool
    language: Optional[str] = None
    files: dict[str, str] = field(default_factory=dict)
    stdin_data: Optional[str] = None
    refers_to_previous: bool = False
    reason: str = ""


def extract_stdin_from_prompt(prompt: str) -> Optional[str]:
    """Extracts user-supplied stdin from prompts like 'Execute this Java code with input 121'."""
    text = prompt or ""
    # Strip fenced code blocks first (except when a block is explicitly preceded by input:/stdin:)
    code_stripped = re.sub(r"```[A-Za-z0-9_+#.-]*\n.*?```", "", text, flags=re.DOTALL)
    # Check raw text first for explicit fenced stdin block
    m_fenced = _STDIN_PATTERNS[0].search(text)
    if m_fenced:
        return m_fenced.group(1)
    for pat in _STDIN_PATTERNS[1:]:
        m = pat.search(code_stripped)
        if m:
            val = m.group(1).strip()
            # Clean trailing punctuation like "with input 121." -> "121"
            val = re.sub(r"[.;]+$", "", val).strip()
            # Convert comma-separated numbers like "10, 20" or "and" only if obvious? Keep literal lines!
            if val and not re.match(r"^(?:code|program|script|file|below|above|this|that)\b", val, re.IGNORECASE):
                return val
    return None


_NON_EXECUTABLE_FENCE_LANGS = frozenset({
    "text", "txt", "plaintext", "tree", "ascii", "markdown", "md", "csv", "log",
})
_ASCII_TREE_RE = re.compile(r"[├└│┌┐┘┤┬┴┼]{1,}")


def _extract_code_blocks(
    prompt: str,
    registry: LanguageAdapterRegistry,
) -> list[tuple[Optional[str], Optional[str], str]]:
    """Returns list of (filename, fence_lang, code) extracted from markdown fences."""
    blocks: list[tuple[Optional[str], Optional[str], str]] = []
    # Skip fenced blocks that are explicitly labeled as input/stdin data or non-code diagrams/trees
    for m in _FENCE_RE.finditer(prompt or ""):
        prefix_start = max(0, m.start() - 40)
        prefix = (prompt or "")[prefix_start:m.start()]
        if re.search(r"\b(?:stdin|input(?:s)?)\s*[:=]\s*$", prefix, re.IGNORECASE):
            continue
        heading_file = m.group(1)
        fence_lang = (m.group(2) or "").strip().lower() or None
        code = m.group(3) or ""
        if not code.strip():
            continue
        if fence_lang in _NON_EXECUTABLE_FENCE_LANGS:
            continue
        if not fence_lang and len(_ASCII_TREE_RE.findall(code)) >= 2:
            continue
        filename = heading_file
        if filename and not registry.resolve_by_extension(filename):
            filename = None
        if not filename:
            first_line = code.splitlines()[0] if code.splitlines() else ""
            fl_m = _FIRST_LINE_FILE_RE.match(first_line)
            if fl_m and registry.resolve_by_extension(fl_m.group(1)):
                filename = fl_m.group(1)
        blocks.append((filename, fence_lang, code))
    return blocks


def detect_language(
    *,
    explicit_language: Optional[str] = None,
    fence_lang: Optional[str] = None,
    filenames: Optional[list[str]] = None,
    prompt: str = "",
    code: str = "",
    registry: Optional[LanguageAdapterRegistry] = None,
) -> Optional[str]:
    """Deterministically detects programming language across explicit tags, extensions,
    natural-language prompt hints, and code fingerprints.
    """
    reg = registry or language_adapter_registry
    if explicit_language:
        ad = reg.resolve(explicit_language)
        if ad:
            return ad.id
    if fence_lang:
        ad = reg.resolve(fence_lang)
        if ad:
            return ad.id
    for fn in (filenames or []):
        ad = reg.resolve_by_extension(fn)
        if ad:
            return ad.id
    # Check natural-language prompt (outside code blocks)
    prompt_no_code = re.sub(r"```.*?```", "", prompt or "", flags=re.DOTALL)
    for lang_id, pat in _LANG_MENTION_PATTERNS:
        if pat.search(prompt_no_code):
            ad = reg.resolve(lang_id)
            if ad:
                return ad.id
    # Fallback to code syntax fingerprints
    sample = (code or "")[:4000]
    for lang_id, pat in _CODE_FINGERPRINTS:
        if pat.search(sample):
            ad = reg.resolve(lang_id)
            if ad:
                return ad.id
    return None


def _extract_inline_unquoted_code(prompt: str) -> Optional[str]:
    """Extracts code pasted without markdown fences after a run instruction line."""
    lines = (prompt or "").splitlines()
    if len(lines) < 2:
        return None
    header = lines[0].strip()
    if _EXEC_ACTION_RE.search(header) and (":" in header or len(header) < 90):
        body = "\n".join(lines[1:]).strip()
        # Require at least one clear code signal so normal prose isn't treated as code
        if any(tok in body for tok in ("print(", "System.out", "#include", "console.log", "SELECT ", "package main", "fn main", "echo ", "puts ", "<?php", "Console.Write", "def ", "class ")):
            return body
    return None


def detect_code_execution_request(
    prompt: str,
    *,
    attached_code_files: Optional[dict[str, str]] = None,
    previous_assistant_content: str = "",
    registry: Optional[LanguageAdapterRegistry] = None,
) -> DetectedExecutionIntent:
    """Determines whether an AI Chat message requests live code execution."""
    reg = registry or language_adapter_registry
    text = (prompt or "").strip()
    if not text:
        return DetectedExecutionIntent(should_execute=False)

    prompt_no_code = re.sub(r"```.*?```", "", text, flags=re.DOTALL).strip()
    if _EXEC_NEGATIVE_RE.search(prompt_no_code):
        return DetectedExecutionIntent(should_execute=False)

    has_exec_verb = bool(_EXEC_ACTION_RE.search(prompt_no_code))
    if not has_exec_verb:
        return DetectedExecutionIntent(should_execute=False)

    stdin_val = extract_stdin_from_prompt(text)
    blocks = _extract_code_blocks(text, reg)

    # 1. Code blocks directly inside the user prompt
    if blocks:
        first_file, first_lang, first_code = blocks[0]
        detected_lang = detect_language(
            fence_lang=first_lang,
            filenames=[b[0] for b in blocks if b[0]],
            prompt=text,
            code="\n".join(b[2] for b in blocks),
            registry=reg,
        )
        files: dict[str, str] = {}
        adapter = reg.resolve(detected_lang) if detected_lang else None
        for idx, (fn, fl, code) in enumerate(blocks):
            if fn:
                name = fn
            elif adapter:
                if idx == 0:
                    name = adapter.default_filename
                else:
                    ext = adapter.extensions[0] if adapter.extensions else ".txt"
                    sub_ad = reg.resolve(fl) if fl else adapter
                    sub_ext = sub_ad.extensions[0] if (sub_ad and sub_ad.extensions) else ext
                    name = f"file_{idx + 1}{sub_ext}"
            else:
                name = f"main_{idx + 1}.txt"
            files[name] = code
        return DetectedExecutionIntent(
            should_execute=True,
            language=detected_lang,
            files=files,
            stdin_data=stdin_val,
            reason="prompt_code_block",
        )

    # 2. Attached source code files uploaded to the message
    if attached_code_files:
        detected_lang = detect_language(
            filenames=list(attached_code_files.keys()),
            prompt=text,
            code="\n".join(attached_code_files.values()),
            registry=reg,
        )
        if detected_lang:
            return DetectedExecutionIntent(
                should_execute=True,
                language=detected_lang,
                files=dict(attached_code_files),
                stdin_data=stdin_val,
                reason="attached_code_file",
            )

    # 3. Unfenced code pasted right after "Run this Python program:"
    inline_code = _extract_inline_unquoted_code(text)
    if inline_code:
        detected_lang = detect_language(prompt=text, code=inline_code, registry=reg)
        if detected_lang:
            ad = reg.resolve(detected_lang)
            fname = ad.default_filename if ad else "main.txt"
            return DetectedExecutionIntent(
                should_execute=True,
                language=detected_lang,
                files={fname: inline_code},
                stdin_data=stdin_val,
                reason="inline_code",
            )

    # 4. Reference to the code block in the previous assistant message ("run that", "execute it with input 5")
    if previous_assistant_content and _EXEC_REF_PREV_RE.search(prompt_no_code):
        prev_blocks = _extract_code_blocks(previous_assistant_content, reg)
        if prev_blocks:
            first_file, first_lang, first_code = prev_blocks[0]
            detected_lang = detect_language(
                fence_lang=first_lang,
                filenames=[b[0] for b in prev_blocks if b[0]],
                prompt=text,
                code=first_code,
                registry=reg,
            )
            if detected_lang:
                ad = reg.resolve(detected_lang)
                fname = first_file or (ad.default_filename if ad else "main.txt")
                return DetectedExecutionIntent(
                    should_execute=True,
                    language=detected_lang,
                    files={fname: first_code},
                    stdin_data=stdin_val,
                    refers_to_previous=True,
                    reason="previous_message_code",
                )

    return DetectedExecutionIntent(should_execute=False)


def extract_code_files_from_attachments(user_id: str, doc_files: list[FileRecord]) -> dict[str, str]:
    """Reads text content of uploaded source code files strictly inside the user's storage root."""
    from app.security.file_validation import resolve_user_storage_path

    out: dict[str, str] = {}
    for rec in (doc_files or []):
        if not language_adapter_registry.resolve_by_extension(rec.original_name):
            continue
        if rec.size_bytes and rec.size_bytes > MAX_SINGLE_SOURCE_BYTES:
            continue
        try:
            safe_path = resolve_user_storage_path(user_id, rec.stored_name)
            if safe_path.exists() and safe_path.is_file():
                out[os.path.basename(rec.original_name)] = safe_path.read_text(
                    encoding="utf-8", errors="replace"
                )
        except Exception:
            continue
    return out


class CodeExecutionService:
    """Orchestrates safe, Docker-only multi-language execution across AI Chat."""

    def __init__(
        self,
        registry: Optional[LanguageAdapterRegistry] = None,
        runner: Optional[DockerSandboxRunner] = None,
    ) -> None:
        self.registry = registry or language_adapter_registry
        self.runner = runner or docker_runner
        self._version_cache: dict[str, str] = {}

    def _prepare_temp_dir(self, user_id: str, exec_id: str, files: dict[str, str]) -> Path:
        """Creates an isolated execution directory strictly inside `<storage>/<user_id>/.chat_exec/`."""
        settings = get_settings()
        safe_user = os.path.basename(user_id or "")
        if not safe_user or safe_user != user_id or ".." in user_id:
            raise ValidationError("Invalid user scope for code execution.")
        base_dir = (settings.storage_path / safe_user / ".chat_exec").resolve()
        exec_dir = (base_dir / exec_id).resolve()
        try:
            exec_dir.relative_to(base_dir)
        except ValueError:
            raise ValidationError("Execution directory escapes user storage scope.")
        exec_dir.mkdir(parents=True, exist_ok=True)
        # Ensure container non-root user (65534:65534) can read/write for compilation when needed
        try:
            os.chmod(exec_dir, 0o777)
        except OSError:
            pass

        total_bytes = 0
        for rel_path, content in files.items():
            encoded = (content or "").encode("utf-8", errors="replace")
            if len(encoded) > MAX_SINGLE_SOURCE_BYTES:
                raise ValidationError(f"Source file '{rel_path}' exceeds 256 KB limit.")
            total_bytes += len(encoded)
            if total_bytes > MAX_TOTAL_SOURCE_BYTES:
                raise ValidationError("Total source code size exceeds 1 MB limit.")
            target = (exec_dir / rel_path).resolve()
            try:
                target.relative_to(exec_dir)
            except ValueError:
                raise ValidationError(f"File path '{rel_path}' escapes execution directory.")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)
            try:
                os.chmod(target, 0o644)
            except OSError:
                pass
        return exec_dir

    def _cleanup_temp_dir(self, exec_dir: Optional[Path]) -> None:
        if exec_dir is None:
            return
        try:
            shutil.rmtree(exec_dir, ignore_errors=True)
        except Exception:
            pass

    async def probe_runtime_version(
        self,
        adapter: LanguageRuntimeAdapter,
        *,
        user_id: str,
        exec_dir: Path,
    ) -> Optional[str]:
        """Caches the real compiler/runtime version reported by the pinned Docker image."""
        if adapter.id in self._version_cache:
            return self._version_cache[adapter.id]
        if not adapter.image or not adapter.version_command:
            return None
        try:
            res = await self.runner.execute_in_sandbox(
                user_id=user_id,
                workspace_dir=exec_dir,
                config=SandboxConfig(
                    image=adapter.image,
                    command=list(adapter.version_command),
                    cpu_limit="0.5",
                    memory_limit="256m",
                    pids_limit=32,
                    timeout_seconds=10,
                    allow_network=False,
                    read_only_root=True,
                    writable_mount=False,
                    extra_env=adapter.cache_env,
                    tmpfs_size="64m",
                    entrypoint=adapter.entrypoint,
                ),
            )
            raw = (res.stdout or res.stderr or "").strip()
            if raw:
                first_line = raw.splitlines()[0].strip()[:100]
                self._version_cache[adapter.id] = first_line
                return first_line
        except Exception:
            return None
        return None

    async def list_languages(self) -> dict[str, Any]:
        avail = await self.runner.detect_availability_async()
        docker_ok = bool(avail.get("available"))
        local_images = await self.runner.list_local_images_async() if docker_ok else None
        return {
            "docker": avail,
            "languages": self.registry.list_languages(
                local_images,
                docker_available=docker_ok,
                cached_versions=dict(self._version_cache),
            ),
        }

    def _append_cli_args(
        self,
        run_cmd: list[str],
        cli_args: list[str],
    ) -> list[str]:
        """Safely appends validated CLI arguments without shell injection."""
        if not cli_args:
            return list(run_cmd)
        # When adapter uses `["-c", "..."]` (e.g., Java with `--entrypoint sh`), quote safely
        if len(run_cmd) == 2 and run_cmd[0] == "-c":
            quoted = " ".join(shlex.quote(a) for a in cli_args)
            return ["-c", f"{run_cmd[1]} {quoted}"]
        if len(run_cmd) == 3 and run_cmd[0] == "sh" and run_cmd[1] == "-c":
            quoted = " ".join(shlex.quote(a) for a in cli_args)
            return ["sh", "-c", f"{run_cmd[2]} {quoted}"]
        return [*run_cmd, *cli_args]

    def serialize_record(self, row: ChatCodeExecution) -> dict[str, Any]:
        interp = dict(row.interpretation_json or {})
        return {
            "type": "code_execution",
            "execution_id": row.id,
            "conversation_id": row.conversation_id,
            "message_id": row.message_id,
            "language": row.language,
            "language_label": row.language_label or row.language,
            "runtime_id": row.runtime_id,
            "runtime_version": row.runtime_version,
            "image": row.image,
            "files": row.files_json or [],
            "entry_file": row.entry_file,
            "stdin_data": row.stdin_data,
            "cli_args": interp.get("cli_args", []),
            "expected_output": interp.get("expected_output"),
            "status": row.status,
            "compile_status": row.compile_status,
            "compile_stdout": row.compile_stdout,
            "compile_stderr": row.compile_stderr,
            "stdout": row.stdout,
            "stderr": row.stderr,
            "stdout_truncated": bool(row.stdout_truncated),
            "stderr_truncated": bool(row.stderr_truncated),
            "timed_out": bool(row.timed_out),
            "exit_code": row.exit_code,
            "duration_ms": row.duration_ms,
            "isolated": bool(row.isolated),
            "network_enabled": bool(row.network_enabled),
            "needs_input": bool(row.needs_input),
            "test_results": row.test_results_json or [],
            "outcome_kind": interp.get("outcome_kind"),
            "badge_label": interp.get("badge_label"),
            "tone": interp.get("tone"),
            "program_kind": interp.get("program_kind"),
            "interpretation_summary": interp.get("summary"),
            "warnings": interp.get("warnings", []),
            "suggestions": interp.get("suggestions", []),
            "expected_match": interp.get("expected_match"),
            "output_files": interp.get("output_files", []),
            "service_info": interp.get("service_info"),
            "error_message": row.error_message,
            "limitation": row.limitation,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        }

    def _validate_policy(self, *, files: dict[str, str], allow_network: bool) -> Optional[str]:
        """Approval policy gate: isolated non-network code runs directly; network requires approval."""
        if allow_network:
            return "Outbound network access is disabled by default for code execution and requires explicit approval."
        combined = "\n".join(files.values())
        if "docker.sock" in combined.lower() or "/var/run/docker" in combined.lower():
            return "Code referencing the Docker socket is blocked by sandbox security policy."
        return None

    def _finalize_interpretation(
        self,
        row: ChatCodeExecution,
        *,
        files: dict[str, str],
        cli_args: list[str],
        expected_output: Optional[str],
        output_files: list[dict[str, Any]],
        program_info: dict[str, Any],
    ) -> dict[str, Any]:
        interp = interpret_execution_result(
            language_id=row.language,
            language_label=row.language_label or row.language,
            status=row.status,
            compile_status=row.compile_status,
            stdout=row.stdout,
            stderr=row.stderr,
            compile_stderr=row.compile_stderr,
            exit_code=row.exit_code,
            duration_ms=row.duration_ms,
            stdout_truncated=bool(row.stdout_truncated),
            stderr_truncated=bool(row.stderr_truncated),
            timed_out=bool(row.timed_out),
            needs_stdin=bool(row.needs_input),
            stdin_data=row.stdin_data,
            cli_args=cli_args,
            expected_output=expected_output,
            files=files,
            output_files=output_files,
            program_info=program_info,
            runtime_version=row.runtime_version,
            error_message=row.error_message,
        )
        interp["cli_args"] = cli_args
        interp["expected_output"] = expected_output
        row.interpretation_json = interp
        return interp

    async def execute(
        self,
        db: Session,
        *,
        user_id: str,
        language: Optional[str] = None,
        code: Optional[str] = None,
        files: Optional[list[dict[str, str]] | dict[str, str]] = None,
        entry_file: Optional[str] = None,
        stdin_data: Optional[str] = None,
        cli_args: Optional[list[str]] = None,
        expected_output: Optional[str] = None,
        test_cases: Optional[list[dict[str, Any]]] = None,
        timeout_seconds: Optional[int] = None,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
        allow_network: bool = False,
        prompt_text: str = "",
        defer_if_stdin_required: bool = True,
    ) -> dict[str, Any]:
        """Executes code through the single universal Docker pipeline and persists the result."""
        exec_id = str(uuid.uuid4())
        clean_cli_args = [str(a)[:256] for a in (cli_args or []) if a is not None and "\x00" not in str(a)][:20]

        # Normalize incoming files
        raw_files: dict[str, str] = {}
        if isinstance(files, dict):
            raw_files = {str(k): str(v) for k, v in files.items() if str(v) is not None}
        elif isinstance(files, list):
            for item in files:
                if isinstance(item, dict) and item.get("content") is not None:
                    raw_files[str(item.get("name") or item.get("path") or "")] = str(item.get("content"))

        # Language detection
        detected_id = detect_language(
            explicit_language=language,
            filenames=list(raw_files.keys()) if raw_files else None,
            prompt=prompt_text,
            code=code or "\n".join(raw_files.values()),
            registry=self.registry,
        )
        if not detected_id:
            row = ChatCodeExecution(
                id=exec_id,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                language="unknown",
                language_label="Unknown",
                runtime_id="unknown",
                status="blocked",
                compile_status="not_applicable",
                error_message="Could not detect programming language. Specify a language tag (e.g. ```python, ```java, ```c, ```javascript).",
                completed_at=_utcnow(),
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        adapter = self.registry.get(detected_id)

        if not raw_files:
            if not code or not code.strip():
                raise ValidationError("No source code provided for execution.")
            raw_files = {adapter.default_filename: code}

        if len(raw_files) > MAX_EXECUTION_FILES:
            raise ValidationError(f"Maximum {MAX_EXECUTION_FILES} source files allowed per execution.")

        # Sanitize filenames strictly
        sanitized_files: dict[str, str] = {}
        for idx, (raw_name, content) in enumerate(raw_files.items()):
            fallback = adapter.default_filename if idx == 0 else f"file_{idx + 1}{adapter.extensions[0]}"
            clean_name = sanitize_source_filename(raw_name, fallback)
            sanitized_files[clean_name] = content

        if stdin_data is not None and len(stdin_data.encode("utf-8", errors="replace")) > MAX_STDIN_BYTES:
            raise ValidationError("Input (stdin) exceeds 64 KB limit.")

        # Policy / approval check
        policy_err = self._validate_policy(files=sanitized_files, allow_network=allow_network)
        if policy_err:
            row = ChatCodeExecution(
                id=exec_id,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                language=adapter.id,
                language_label=adapter.label,
                runtime_id=adapter.runtime_id,
                image=adapter.image,
                files_json=[{"name": k, "content": v} for k, v in sanitized_files.items()],
                entry_file=entry_file or next(iter(sanitized_files.keys())),
                stdin_data=stdin_data,
                status="blocked",
                compile_status="skipped" if adapter.requires_compile else "not_applicable",
                error_message=policy_err,
                completed_at=_utcnow(),
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        # Prepare language-specific sources (e.g., Java public class filename matching, SQL harness)
        prepared: PreparedSource = adapter.prepare_sources(sanitized_files, entry_file)
        file_list_for_db = [{"name": k, "content": v} for k, v in sanitized_files.items()]
        needs_input = adapter.detects_stdin_usage(sanitized_files)
        program_info = classify_program_kind(adapter.id, sanitized_files, needs_stdin=needs_input)

        # Detect long-running web servers/services before hanging a single-shot container
        if program_info.get("service"):
            port = program_info["service"].get("port")
            row = ChatCodeExecution(
                id=exec_id,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                language=adapter.id,
                language_label=adapter.label,
                runtime_id=adapter.runtime_id,
                image=adapter.image,
                files_json=file_list_for_db,
                entry_file=prepared.entry_file,
                stdin_data=stdin_data,
                status="service_detected",
                compile_status="skipped" if adapter.requires_compile else "not_applicable",
                needs_input=False,
                isolated=False,
                network_enabled=False,
                error_message=None,
                limitation=(
                    f"Detected long-running {adapter.label} server/service"
                    + (f" (port {port})" if port else "")
                    + ". Open as a Code Workspace to start it as an approved managed service with a verified loopback preview."
                ),
                completed_at=_utcnow(),
            )
            self._finalize_interpretation(
                row,
                files=sanitized_files,
                cli_args=clean_cli_args,
                expected_output=expected_output,
                output_files=[],
                program_info=program_info,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        # Check Docker daemon & pinned runtime image availability BEFORE running
        avail = await self.runner.detect_availability_async()
        if not avail.get("available"):
            row = ChatCodeExecution(
                id=exec_id,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                language=adapter.id,
                language_label=adapter.label,
                runtime_id=adapter.runtime_id,
                image=adapter.image,
                files_json=file_list_for_db,
                entry_file=prepared.entry_file,
                stdin_data=stdin_data,
                status="sandbox_unavailable",
                compile_status="skipped" if adapter.requires_compile else "not_applicable",
                needs_input=needs_input,
                error_message="Isolated Docker runtime is unavailable on this host.",
                limitation=f"{avail.get('reason', 'Docker unavailable.')} Code was NOT executed on the host for security.",
                completed_at=_utcnow(),
            )
            self._finalize_interpretation(
                row,
                files=sanitized_files,
                cli_args=clean_cli_args,
                expected_output=expected_output,
                output_files=[],
                program_info=program_info,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        if not adapter.image:
            row = ChatCodeExecution(
                id=exec_id,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                language=adapter.id,
                language_label=adapter.label,
                runtime_id=adapter.runtime_id,
                image=None,
                files_json=file_list_for_db,
                entry_file=prepared.entry_file,
                stdin_data=stdin_data,
                status="blocked",
                compile_status="skipped" if adapter.requires_compile else "not_applicable",
                needs_input=needs_input,
                error_message=f"No pinned Docker image is configured for {adapter.label}.",
                limitation=adapter.notes or "Runtime image unavailable.",
                completed_at=_utcnow(),
            )
            self._finalize_interpretation(
                row,
                files=sanitized_files,
                cli_args=clean_cli_args,
                expected_output=expected_output,
                output_files=[],
                program_info=program_info,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        local_images = await self.runner.list_local_images_async()
        if local_images is not None and adapter.image not in local_images:
            row = ChatCodeExecution(
                id=exec_id,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                language=adapter.id,
                language_label=adapter.label,
                runtime_id=adapter.runtime_id,
                image=adapter.image,
                files_json=file_list_for_db,
                entry_file=prepared.entry_file,
                stdin_data=stdin_data,
                status="blocked",
                compile_status="skipped" if adapter.requires_compile else "not_applicable",
                needs_input=needs_input,
                error_message=f"Runtime image '{adapter.image}' for {adapter.label} is not present locally.",
                limitation=(
                    f"BLOCKED: Pull '{adapter.image}' using the approved runtime image policy before executing {adapter.label} code. "
                    "Code was NOT executed on the host or with silent network access."
                ),
                completed_at=_utcnow(),
            )
            self._finalize_interpretation(
                row,
                files=sanitized_files,
                cli_args=clean_cli_args,
                expected_output=expected_output,
                output_files=[],
                program_info=program_info,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        # Interactive stdin check: prompt user inline before running when input is required & none supplied
        clean_cases = [tc for tc in (test_cases or []) if isinstance(tc, dict)][:MAX_TEST_CASES]
        if defer_if_stdin_required and needs_input and stdin_data is None and not clean_cases:
            cached_ver = self._version_cache.get(adapter.id)
            row = ChatCodeExecution(
                id=exec_id,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                language=adapter.id,
                language_label=adapter.label,
                runtime_id=adapter.runtime_id,
                runtime_version=cached_ver,
                image=adapter.image,
                files_json=file_list_for_db,
                entry_file=prepared.entry_file,
                stdin_data=None,
                status="awaiting_input",
                compile_status="not_applicable" if not adapter.requires_compile else "skipped",
                isolated=False,
                network_enabled=False,
                needs_input=True,
                error_message=None,
                limitation=f"This {adapter.label} program reads interactive input (stdin). Provide input below and click Run.",
                completed_at=None,
            )
            self._finalize_interpretation(
                row,
                files=sanitized_files,
                cli_args=clean_cli_args,
                expected_output=expected_output,
                output_files=[],
                program_info=program_info,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        # Execute strictly inside isolated Docker container with guaranteed cleanup
        exec_dir: Optional[Path] = None
        total_start = time.perf_counter()
        profile = adapter.resource_profile
        run_timeout = max(1, min(int(timeout_seconds or profile.run_timeout_seconds), 60))
        compile_timeout = max(5, min(int(profile.compile_timeout_seconds), 60))

        row = ChatCodeExecution(
            id=exec_id,
            user_id=user_id,
            conversation_id=conversation_id,
            message_id=message_id,
            language=adapter.id,
            language_label=adapter.label,
            runtime_id=adapter.runtime_id,
            image=adapter.image,
            files_json=file_list_for_db,
            entry_file=prepared.entry_file,
            stdin_data=stdin_data,
            status="running",
            compile_status="skipped" if adapter.requires_compile else "not_applicable",
            needs_input=needs_input,
        )
        db.add(row)
        db.commit()

        try:
            exec_dir = self._prepare_temp_dir(user_id, exec_id, prepared.files)
            runtime_version = await self.probe_runtime_version(adapter, user_id=user_id, exec_dir=exec_dir)
            row.runtime_version = runtime_version

            compile_status = "not_applicable"
            compile_stdout = ""
            compile_stderr = ""

            # Step A: Compile (when required) inside isolated container
            if adapter.requires_compile:
                compile_cmd = adapter.build_compile_command(prepared)
                if compile_cmd:
                    comp_res: ExecutionResult = await self.runner.execute_in_sandbox(
                        user_id=user_id,
                        workspace_dir=exec_dir,
                        config=SandboxConfig(
                            image=adapter.image,
                            command=compile_cmd,
                            cpu_limit=profile.cpu_limit,
                            memory_limit=profile.memory_limit,
                            pids_limit=profile.pids_limit,
                            timeout_seconds=compile_timeout,
                            allow_network=False,
                            read_only_root=True,
                            writable_mount=True,
                            extra_env=adapter.cache_env,
                            tmpfs_size=profile.tmpfs_size,
                            entrypoint=adapter.entrypoint,
                            max_output_bytes=profile.max_output_bytes,
                        ),
                        execution_id=f"{exec_id}-c",
                    )
                    compile_stdout = redact_secrets(comp_res.stdout)
                    compile_stderr = redact_secrets(comp_res.stderr)
                    if comp_res.status == "timeout":
                        compile_status = "timeout"
                    elif comp_res.status == "passed":
                        compile_status = "passed"
                    else:
                        compile_status = "failed"

                    if compile_status != "passed":
                        row.status = "timeout" if compile_status == "timeout" else "compile_error"
                        row.compile_status = compile_status
                        row.compile_stdout = compile_stdout
                        row.compile_stderr = compile_stderr
                        row.exit_code = comp_res.exit_code
                        row.isolated = bool(comp_res.isolated)
                        row.network_enabled = False
                        row.timed_out = bool(comp_res.timed_out)
                        row.duration_ms = int((time.perf_counter() - total_start) * 1000)
                        row.error_message = comp_res.error_message or "Compilation failed."
                        row.completed_at = _utcnow()
                        self._finalize_interpretation(
                            row,
                            files=sanitized_files,
                            cli_args=clean_cli_args,
                            expected_output=expected_output,
                            output_files=[],
                            program_info=program_info,
                        )
                        db.commit()
                        db.refresh(row)
                        return self.serialize_record(row)

            run_cmd = self._append_cli_args(adapter.build_run_command(prepared), clean_cli_args)

            # Step B: Multiple test cases (compile once, run each test case cleanly!)
            if clean_cases:
                test_results: list[dict[str, Any]] = []
                all_ok = True
                any_timeout = False
                last_exit = 0
                for idx, tc in enumerate(clean_cases):
                    tc_in = str(tc.get("input") or "")
                    tc_expected = tc.get("expected_output")
                    tc_res = await self.runner.execute_in_sandbox(
                        user_id=user_id,
                        workspace_dir=exec_dir,
                        config=SandboxConfig(
                            image=adapter.image,
                            command=run_cmd,
                            cpu_limit=profile.cpu_limit,
                            memory_limit=profile.memory_limit,
                            pids_limit=profile.pids_limit,
                            timeout_seconds=run_timeout,
                            allow_network=False,
                            read_only_root=True,
                            writable_mount=False,
                            extra_env=adapter.cache_env,
                            tmpfs_size=profile.tmpfs_size,
                            stdin_data=tc_in,
                            entrypoint=adapter.entrypoint,
                            max_output_bytes=profile.max_output_bytes,
                        ),
                        execution_id=f"{exec_id}-t{idx}",
                    )
                    actual_out = redact_secrets(tc_res.stdout)
                    actual_err = redact_secrets(tc_res.stderr)
                    passed = tc_res.status == "passed"
                    if passed and tc_expected is not None:
                        passed = actual_out.strip() == str(tc_expected).strip()
                    if not passed:
                        all_ok = False
                    if tc_res.timed_out:
                        any_timeout = True
                    last_exit = tc_res.exit_code if tc_res.exit_code is not None else last_exit
                    test_results.append({
                        "index": idx + 1,
                        "input": tc_in,
                        "expected_output": str(tc_expected) if tc_expected is not None else None,
                        "stdout": actual_out,
                        "stderr": actual_err,
                        "exit_code": tc_res.exit_code,
                        "duration_ms": tc_res.duration_ms,
                        "status": "passed" if passed else ("timeout" if tc_res.timed_out else "failed"),
                        "stdout_truncated": tc_res.stdout_truncated,
                        "stderr_truncated": tc_res.stderr_truncated,
                    })

                row.status = "passed" if all_ok else ("timeout" if any_timeout else "failed")
                row.compile_status = compile_status
                row.compile_stdout = compile_stdout
                row.compile_stderr = compile_stderr
                row.test_results_json = test_results
                row.stdout = test_results[0]["stdout"] if test_results else ""
                row.stderr = test_results[0]["stderr"] if test_results else ""
                row.exit_code = last_exit
                row.isolated = True
                row.network_enabled = False
                row.timed_out = any_timeout
                row.duration_ms = int((time.perf_counter() - total_start) * 1000)
                row.completed_at = _utcnow()
                self._finalize_interpretation(
                    row,
                    files=sanitized_files,
                    cli_args=clean_cli_args,
                    expected_output=expected_output,
                    output_files=[],
                    program_info=program_info,
                )
                db.commit()
                db.refresh(row)
                return self.serialize_record(row)

            # Step C: Single isolated execution (writable per-run temp /workspace for legitimate file I/O;
            # container rootfs remains strictly --read-only, and temp dir is wiped in finally).
            pre_run_snapshot = snapshot_workspace_files(exec_dir)
            run_stdin = stdin_data
            if run_stdin is not None and not run_stdin.endswith("\n") and run_stdin != "":
                # Most console scanners (scanf, input(), Scanner, cin, readline) expect a trailing newline
                run_stdin = run_stdin + "\n"

            run_res = await self.runner.execute_in_sandbox(
                user_id=user_id,
                workspace_dir=exec_dir,
                config=SandboxConfig(
                    image=adapter.image,
                    command=run_cmd,
                    cpu_limit=profile.cpu_limit,
                    memory_limit=profile.memory_limit,
                    pids_limit=profile.pids_limit,
                    timeout_seconds=run_timeout,
                    allow_network=False,
                    read_only_root=True,
                    writable_mount=True,
                    extra_env=adapter.cache_env,
                    tmpfs_size=profile.tmpfs_size,
                    stdin_data=run_stdin,
                    entrypoint=adapter.entrypoint,
                    max_output_bytes=profile.max_output_bytes,
                ),
                execution_id=exec_id,
            )

            output_files = collect_output_files(exec_dir, pre_run_snapshot)

            row.status = run_res.status
            row.compile_status = compile_status
            row.compile_stdout = compile_stdout
            row.compile_stderr = compile_stderr
            row.stdout = redact_secrets(run_res.stdout)
            row.stderr = redact_secrets(run_res.stderr)
            row.stdout_truncated = bool(run_res.stdout_truncated)
            row.stderr_truncated = bool(run_res.stderr_truncated)
            row.timed_out = bool(run_res.timed_out)
            row.exit_code = run_res.exit_code
            row.isolated = bool(run_res.isolated)
            row.network_enabled = bool(run_res.network_enabled)
            row.duration_ms = int((time.perf_counter() - total_start) * 1000)
            row.error_message = run_res.error_message
            row.limitation = run_res.limitation
            row.completed_at = _utcnow()
            self._finalize_interpretation(
                row,
                files=sanitized_files,
                cli_args=clean_cli_args,
                expected_output=expected_output,
                output_files=output_files,
                program_info=program_info,
            )
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)

        except ValidationError as exc:
            row.status = "blocked"
            row.error_message = exc.message
            row.duration_ms = int((time.perf_counter() - total_start) * 1000)
            row.completed_at = _utcnow()
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)
        except Exception as exc:
            logger.warning(f"Code execution error [{exec_id[:8]}]: {type(exc).__name__}")
            row.status = "error"
            row.error_message = "Isolated code execution encountered an unexpected error."
            row.duration_ms = int((time.perf_counter() - total_start) * 1000)
            row.completed_at = _utcnow()
            db.commit()
            db.refresh(row)
            return self.serialize_record(row)
        finally:
            self._cleanup_temp_dir(exec_dir)

    def list_history(
        self,
        db: Session,
        *,
        user_id: str,
        conversation_id: Optional[str] = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        q = db.query(ChatCodeExecution).filter(ChatCodeExecution.user_id == user_id)
        if conversation_id:
            q = q.filter(ChatCodeExecution.conversation_id == conversation_id)
        rows = q.order_by(ChatCodeExecution.created_at.desc()).limit(max(1, min(int(limit), 100))).all()
        return [self.serialize_record(r) for r in rows]

    def get_execution(
        self,
        db: Session,
        *,
        user_id: str,
        execution_id: str,
    ) -> ChatCodeExecution:
        row = (
            db.query(ChatCodeExecution)
            .filter(ChatCodeExecution.id == execution_id, ChatCodeExecution.user_id == user_id)
            .first()
        )
        if not row:
            raise NotFoundError("Code execution record not found.")
        return row

    async def cancel(self, db: Session, *, user_id: str, execution_id: str) -> dict[str, Any]:
        row = self.get_execution(db, user_id=user_id, execution_id=execution_id)
        if row.status in ("passed", "failed", "compile_error", "timeout", "cancelled", "blocked", "sandbox_unavailable", "error"):
            return self.serialize_record(row)
        await self.runner.cancel_execution(execution_id, user_id=user_id)
        row.status = "cancelled"
        row.error_message = "Execution cancelled by user."
        row.completed_at = _utcnow()
        db.commit()
        db.refresh(row)
        return self.serialize_record(row)


def format_execution_summary(artifact: dict[str, Any]) -> str:
    """Builds concise honest chat summary accompanying a `code_execution` artifact."""
    if artifact.get("interpretation_summary"):
        return str(artifact["interpretation_summary"])
    lang = artifact.get("language_label") or artifact.get("language") or "Code"
    status = artifact.get("status")
    ver = f" ({artifact['runtime_version']})" if artifact.get("runtime_version") else ""
    if status == "awaiting_input":
        return f"Detected **{lang}**{ver} program requiring interactive input (`stdin`). Enter input in the card below and click **Run** to execute it inside the isolated Docker sandbox."
    if status == "service_detected":
        return f"Detected a long-running **{lang}** server/service. Open it as a Code Workspace to manage its lifecycle and preview URL."
    if status == "blocked":
        return f"**{lang}** execution is currently **blocked**: {artifact.get('error_message') or 'Runtime unavailable.'}"
    if status == "sandbox_unavailable":
        return f"**{lang}** code was **not executed**: Docker sandbox is unavailable on this host."
    if status == "compile_error":
        return f"**{lang}**{ver} compilation **failed** in isolated Docker sandbox."
    if status == "timeout":
        return f"**{lang}**{ver} execution **timed out** in isolated Docker sandbox and was terminated."
    if status == "passed":
        dur = artifact.get("duration_ms", 0)
        return f"Executed **{lang}**{ver} in isolated Docker sandbox (`exit 0`, {dur} ms)."
    if status == "failed":
        code = artifact.get("exit_code")
        return f"**{lang}**{ver} finished with errors (`exit {code}`)."
    return f"**{lang}** execution finished with status: `{status}`."


code_execution_service = CodeExecutionService()
