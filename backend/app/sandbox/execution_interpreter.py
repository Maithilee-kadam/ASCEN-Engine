"""Universal execution result interpreter for ASCEN AI Chat.

Pure Python helper (zero extra LLM calls, zero external dependencies).
Never assumes `exit_code == 0` alone proves the user's task succeeded.
Distinguishes:
- output_produced: clean run with stdout output
- files_created: program generated output file(s) inside isolated /workspace
- no_output_intentional: function/class/library/DDL/silent script with exit 0
- warning_missing_output: exit 0 with empty stdout when output was likely expected
- expected_mismatch: exit 0 but stdout did not match caller-supplied expected_output
- output_truncated: output exceeded bounded byte cap
- service_detected: code starts a web server / long-running service
- awaiting_input: code reads stdin and none was supplied yet
- input_failure: run failed with likely missing/invalid stdin error
- compile_error / runtime_error / timeout / blocked / sandbox_unavailable / cancelled / error
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

from app.sandbox.docker_runner import redact_secrets

MAX_OUTPUT_FILES = 8
MAX_OUTPUT_FILE_PREVIEW_BYTES = 8192

# Internal build/temp files to exclude when reporting user-program output artifacts
_INTERNAL_ARTIFACT_NAMES = {
    "ascen_bin",
    "ascen_app.jar",
    "AscenApp.dll",
    "AscenApp.runtimeconfig.json",
    "__ascen_sql_runner__.py",
    "__ascen_usings.cs",
}
_INTERNAL_ARTIFACT_PREFIXES = (".ascen_", "__ascen_")
_BINARY_BUILD_EXTS = {".class", ".o", ".obj", ".so", ".dylib", ".dll", ".pdb", ".jar", ".exe"}

# Long-running web server / service fingerprints across ecosystems
_SERVICE_PATTERNS: list[tuple[str, re.Pattern[str], Optional[int]]] = [
    ("python_http", re.compile(r"\b(?:HTTPServer|ThreadingHTTPServer|http\.server|socketserver\.TCPServer)\b"), 8000),
    ("fastapi_uvicorn", re.compile(r"\buvicorn\.run\s*\(|\bFastAPI\s*\("), 8000),
    ("flask", re.compile(r"\bFlask\s*\(.*\)\.run\s*\(|\bapp\.run\s*\("), 5000),
    ("node_http", re.compile(r"\b(?:http|https)\.createServer\s*\(|\.listen\s*\(\s*\d{2,5}"), 3000),
    ("go_http", re.compile(r"\bhttp\.ListenAndServe\s*\("), 8080),
    ("java_server", re.compile(r"\bHttpServer\.create\s*\(|\bServerSocket\s*\(|\bSpringApplication\.run\s*\("), 8080),
    ("php_server", re.compile(r"\bphp\s+-S\b"), 8000),
    ("csharp_web", re.compile(r"\bWebApplication\.CreateBuilder\b|\bHttpListener\b"), 5000),
    ("rust_web", re.compile(r"\bTcpListener::bind\b|\bHttpServer::new\b|\baxum::serve\b"), 8080),
    ("ruby_server", re.compile(r"\bWEBrick::HTTPServer\b|\bTCPServer\.new\b|\bSinatra\b"), 4567),
    ("dart_server", re.compile(r"\bHttpServer\.bind\s*\("), 8080),
]

_PORT_EXTRACT_RE = re.compile(
    r"(?:listen|bind|port|ListenAndServe|HTTPServer|ServerSocket)[^\n0-9]{0,24}(?:0\.0\.0\.0:|127\.0\.0\.1:|localhost:|:)?(\d{2,5})\b",
    re.IGNORECASE,
)

# Output-emitting statements across supported languages
_OUTPUT_STMT_RE = re.compile(
    r"(?:"
    r"\bprint\s*\(|\bsys\.stdout\.write\s*\("
    r"|\bSystem\.out\.print|\bSystem\.err\.print"
    r"|\b(?:f?printf|puts|putchar)\s*\("
    r"|\b(?:std::)?cout\s*<<|\b(?:std::)?cerr\s*<<"
    r"|\bconsole\.(?:log|info|warn|error|table)\s*\("
    r"|\bConsole\.Write(?:Line)?\s*\("
    r"|\bfmt\.Print(?:f|ln)?\s*\("
    r"|\bprintln!\s*\(|\bprint!\s*\(|\beprintln!\s*\("
    r"|\becho\b|\bvar_dump\s*\(|\bprint_r\s*\("
    r"|\b(?:puts|pp)\s+|\bp\s+"
    r"|\bcat\s*\("
    r"|\bSELECT\b"
    r")",
    re.IGNORECASE,
)

# File-writing patterns across supported languages
_FILE_WRITE_RE = re.compile(
    r"(?:"
    r"open\s*\([^)]*[\"'][wa\+]"
    r"|\bwrite_text\s*\(|\bwrite_bytes\s*\("
    r"|\bfs\.writeFile(?:Sync)?\s*\(|\bfs\.appendFile"
    r"|\bfopen\s*\([^)]*[\"'][wa]"
    r"|\bofstream\b"
    r"|\bFileWriter\b|\bFiles\.write"
    r"|\bFile\.WriteAll|\bStreamWriter\b"
    r"|\bos\.WriteFile\s*\(|\bos\.Create\s*\("
    r"|\bFile::write\s*\(|\bfs::write\s*\("
    r"|\bfile_put_contents\s*\("
    r"|\bFile\.write\s*\("
    r"|\bFile\s*\([^)]*\)\.writeAsString"
    r"|\bwriteLines\s*\(|\bwrite\.csv\s*\("
    r")"
)
_SHELL_REDIRECT_RE = re.compile(r"(?:^|\s)>>?\s*[A-Za-z0-9_./-]+")

# CLI argument usage patterns across supported languages
_CLI_ARGS_RE = re.compile(
    r"(?:"
    r"\bsys\.argv\b|\bargparse\b"
    r"|\bprocess\.argv\b"
    r"|\bEnvironment\.GetCommandLineArgs\b"
    r"|\bos\.Args\b|\bflag\.Parse\b"
    r"|\bstd::env::args\b"
    r"|\b\$argv\b"
    r"|\bARGV\b"
    r"|\bcommandArgs\s*\("
    r"|\bint\s+main\s*\(\s*int\s+\w+\s*,\s*char\s*\*"
    r"|\bargs\.length\b|\bargs\["
    r"|\bCommandLine\.arguments\b"
    r"|\b\$[1-9@*]\b"
    r")"
)

# Pure function/class/library definition detection (no obvious top-level entry point)
_FUNC_CLASS_DEF_RE = re.compile(
    r"^\s*(?:def\s+\w+|class\s+\w+|function\s+\w+|export\s+(?:default\s+)?(?:function|class|const)|"
    r"public\s+(?:class|interface|record)|fn\s+\w+|func\s+\w+|struct\s+\w+)",
    re.MULTILINE,
)
_MAIN_GUARD_OR_CALL_RE = re.compile(
    r"(?:if\s+__name__\s*==\s*[\"']__main__[\"']|\bpublic\s+static\s+void\s+main\b|"
    r"\bstatic\s+void\s+Main\b|\bint\s+main\s*\(|\bfunc\s+main\s*\(|\bfn\s+main\s*\(|"
    r"\bvoid\s+main\s*\(|\bfun\s+main\s*\()"
)

# Errors commonly caused by empty or missing stdin
_INPUT_FAILURE_RE = re.compile(
    r"(?i)(?:EOFError|EOF when reading a line|NoSuchElementException|InputMismatchException|"
    r"invalid literal for int\(\) with base 10: ''|could not convert string to float: ''|"
    r"unexpected EOF|ParseIntError.*Empty|FormatException.*input string|"
    r"Value was either too large|IndexOutOfRangeException|TypeError:.*reading 'trim')"
)

_DB_RE = re.compile(r"(?i)\b(?:sqlite3|CREATE\s+TABLE|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|psycopg|pymysql|mongoose|sequelize)\b")


def detect_service_info(files: dict[str, str]) -> Optional[dict[str, Any]]:
    """Detects whether source code appears to start a long-running web server/service."""
    combined = "\n".join(files.values())
    for kind, pat, default_port in _SERVICE_PATTERNS:
        if pat.search(combined):
            port = default_port
            pm = _PORT_EXTRACT_RE.search(combined)
            if pm:
                p_num = int(pm.group(1))
                if 1 <= p_num <= 65535:
                    port = p_num
            return {
                "service_kind": kind,
                "port": port,
                "preview_supported": True,
            }
    return None


def _strip_comments_and_strings(code: str, style: str = "c") -> str:
    """Fast O(n) stripper for line/block comments and string literals."""
    out: list[str] = []
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if style in ("c", "php") and ch == "/" and nxt == "/":
            while i < n and code[i] != "\n":
                i += 1
            continue
        if style in ("hash", "php") and ch == "#":
            while i < n and code[i] != "\n":
                i += 1
            continue
        if style in ("c", "php") and ch == "/" and nxt == "*":
            i += 2
            while i < n and not (code[i] == "*" and (i + 1 < n and code[i + 1] == "/")):
                if code[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        if ch in ('"', "'") or (style == "c" and ch == "`"):
            q = ch
            out.append('""')
            i += 1
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == q:
                    i += 1
                    break
                if code[i] == "\n":
                    out.append("\n")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def is_non_runnable_snippet(language_id: str, files: dict[str, str]) -> bool:
    """Universally detects function-only, class-only, or library-only snippets across all languages."""
    if not files or language_id == "sql":
        return False
    # Multi-file submissions may have definitions in helper files and entry point in another
    combined = "\n".join(files.values()).strip()
    if not combined:
        return False

    if language_id == "python":
        cleaned = re.sub(r'("""|\'\'\')[\s\S]*?\1', '""', combined)
        has_def = False
        has_exec = False
        for raw in cleaned.splitlines():
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            if raw[0] in (" ", "\t"):
                continue
            if re.match(r"^(?:import|from)\s+", s) or s.startswith("@"):
                continue
            if re.match(r"^(?:async\s+)?def\s+\w+\s*\(|^class\s+\w+\b", s):
                has_def = True
                continue
            has_exec = True
            break
        return has_def and not has_exec

    if language_id in ("javascript", "typescript"):
        cleaned = _strip_comments_and_strings(combined, "c")
        depth = 0
        has_def = False
        has_exec = False
        for raw in cleaned.splitlines():
            line = raw.strip()
            if depth == 0 and line:
                no_exp = re.sub(r"^export\s+(?:default\s+)?", "", line)
                if re.match(r"^(?:import\b|type\s+\w+\s*=|interface\s+\w+|declare\s+|use\s+strict)", no_exp):
                    pass
                elif re.match(
                    r"^(?:async\s+)?function\b|^(?:abstract\s+)?class\b|"
                    r"^(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>|"
                    r"^(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*(?::[^=]+)?=\s*(?:async\s+)?function\b|"
                    r"^module\.exports\s*=",
                    no_exp,
                ):
                    has_def = True
                elif line.startswith("export ") and re.search(r"\{\s*[\w,\s]*\}\s*;?$", line):
                    has_def = True
                elif not re.fullmatch(r"[}\]);,]+", line):
                    has_exec = True
                    break
            for ch in line:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
        return has_def and not has_exec

    if language_id == "ruby":
        depth = 0
        has_def = False
        has_exec = False
        for raw in combined.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if depth == 0:
                if re.match(r"^(?:require|require_relative|include|extend)\b", line):
                    continue
                if re.match(r"^(?:def|class|module)\s+", line):
                    has_def = True
                    depth += 1
                    continue
                if line.startswith("end"):
                    continue
                has_exec = True
                break
            else:
                if re.match(r"^(?:def|class|module|if|unless|case|while|until|for|begin|do)\b", line) or re.search(r"\bdo(?:\s*\|[^|]*\|)?\s*$", line):
                    depth += 1
                elif re.match(r"^end\b", line):
                    depth = max(0, depth - 1)
        return has_def and not has_exec

    if language_id == "php":
        cleaned = _strip_comments_and_strings(re.sub(r"<\?(?:php)?|\?>", "", combined, flags=re.IGNORECASE), "php")
        depth = 0
        has_def = False
        has_exec = False
        for raw in cleaned.splitlines():
            line = raw.strip()
            if not line:
                continue
            if depth == 0:
                if re.match(r"^(?:namespace|use|declare)\b", line):
                    continue
                if re.match(r"^(?:(?:abstract|final)\s+)?(?:class|interface|trait|enum|function)\s+", line):
                    has_def = True
                elif not re.fullmatch(r"[}\];]+", line):
                    has_exec = True
                    break
            for ch in line:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
        return has_def and not has_exec

    if language_id == "bash":
        depth = 0
        has_def = False
        has_exec = False
        for raw in combined.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if depth == 0:
                if re.match(r"^(?:function\s+\w+|[A-Za-z_]\w*\s*\(\s*\)\s*\{)", line):
                    has_def = True
                elif not re.fullmatch(r"[{}]+", line):
                    has_exec = True
                    break
            for ch in line:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
        return has_def and not has_exec

    if language_id == "r":
        depth = 0
        has_def = False
        has_exec = False
        for raw in combined.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if depth == 0:
                if re.match(r"^[A-Za-z_][\w.]*\s*<-\s*function\s*\(", line):
                    has_def = True
                elif not re.fullmatch(r"[{}]+", line):
                    has_exec = True
                    break
            for ch in line:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
        return has_def and not has_exec

    # Compiled / entry-point languages
    c_clean = _strip_comments_and_strings(combined, "c")
    if language_id == "java":
        return not bool(re.search(r"\bstatic\s+void\s+main\s*\(", c_clean))
    if language_id in ("c", "cpp"):
        return not bool(re.search(r"\b(?:int|void)\s+main\s*\(", c_clean))
    if language_id == "go":
        return not bool(re.search(r"\bfunc\s+main\s*\(", c_clean))
    if language_id == "rust":
        return not bool(re.search(r"\bfn\s+main\s*\(", c_clean))
    if language_id == "kotlin":
        return not bool(re.search(r"\bfun\s+main\s*\(", c_clean))
    if language_id == "dart":
        return not bool(re.search(r"\bmain\s*\(", c_clean))
    if language_id == "csharp":
        has_main = bool(re.search(r"\bstatic\s+(?:async\s+)?(?:void|int|Task(?:<int>)?)\s+Main\s*\(", c_clean))
        has_type = bool(re.search(r"\b(?:class|struct|interface|record|namespace)\s+\w+", c_clean))
        return has_type and not has_main

    return False


def classify_program_kind(
    language_id: str,
    files: dict[str, str],
    *,
    needs_stdin: bool = False,
) -> dict[str, Any]:
    """Classifies the structural kind of code submitted for execution."""
    combined = "\n".join(files.values())
    if language_id == "sql":
        return {"kind": "database", "has_output_stmt": bool(_OUTPUT_STMT_RE.search(combined)), "writes_files": False, "uses_cli_args": False, "service": None}

    is_snippet = is_non_runnable_snippet(language_id, files)
    service = detect_service_info(files) if not is_snippet else None
    writes_files = (not is_snippet) and (
        bool(_FILE_WRITE_RE.search(combined))
        or (language_id in ("bash", "sh", "shell") and bool(_SHELL_REDIRECT_RE.search(combined)))
    )
    uses_cli_args = (not is_snippet) and bool(_CLI_ARGS_RE.search(combined))
    has_out = bool(_OUTPUT_STMT_RE.search(combined))
    is_db = bool(_DB_RE.search(combined))

    if is_snippet:
        kind = "function_or_library"
    elif service:
        kind = "service"
    elif writes_files:
        kind = "file_writer"
    elif is_db and not has_out:
        kind = "database"
    elif needs_stdin:
        kind = "interactive_stdin"
    elif uses_cli_args:
        kind = "cli_args"
    else:
        kind = "standard_program"

    return {
        "kind": kind,
        "has_output_stmt": has_out,
        "writes_files": writes_files,
        "uses_cli_args": uses_cli_args,
        "service": service,
    }


def _is_link_or_reparse(path: Path) -> bool:
    import stat

    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(file_attrs & reparse_flag)


def snapshot_workspace_files(exec_dir: Path) -> dict[str, tuple[int, int]]:
    """Returns `{rel_path: (size_bytes, mtime_ns)}` for pre-execution baseline."""
    snap: dict[str, tuple[int, int]] = {}
    if not exec_dir.exists():
        return snap
    for root, dirs, filenames in os.walk(exec_dir, topdown=True, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(_INTERNAL_ARTIFACT_PREFIXES)]
        for fn in filenames:
            p = Path(root) / fn
            try:
                if _is_link_or_reparse(p):
                    continue
                rel = p.relative_to(exec_dir).as_posix()
                st = p.stat()
                snap[rel] = (int(st.st_size), int(st.st_mtime_ns))
            except OSError:
                continue
    return snap


def collect_output_files(
    exec_dir: Optional[Path],
    initial_snapshot: dict[str, tuple[int, int]],
) -> list[dict[str, Any]]:
    """Collects newly created or modified regular files inside `exec_dir` safely."""
    if exec_dir is None or not exec_dir.exists():
        return []
    artifacts: list[dict[str, Any]] = []
    root_resolved = exec_dir.resolve()
    for root, dirs, filenames in os.walk(exec_dir, topdown=True, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(_INTERNAL_ARTIFACT_PREFIXES)]
        for fn in sorted(filenames):
            if fn in _INTERNAL_ARTIFACT_NAMES or fn.startswith(_INTERNAL_ARTIFACT_PREFIXES):
                continue
            if Path(fn).suffix.lower() in _BINARY_BUILD_EXTS:
                continue
            p = Path(root) / fn
            try:
                if _is_link_or_reparse(p):
                    continue
                resolved = p.resolve()
                resolved.relative_to(root_resolved)
                rel = resolved.relative_to(root_resolved).as_posix()
                st = resolved.stat()
            except (ValueError, OSError):
                continue
            prev = initial_snapshot.get(rel)
            if prev is not None and prev[0] == int(st.st_size) and prev[1] == int(st.st_mtime_ns):
                continue
            is_text = True
            preview = ""
            truncated = False
            try:
                raw = resolved.read_bytes()
                if b"\x00" in raw[:512]:
                    is_text = False
                else:
                    if len(raw) > MAX_OUTPUT_FILE_PREVIEW_BYTES:
                        truncated = True
                    preview = redact_secrets(
                        raw[:MAX_OUTPUT_FILE_PREVIEW_BYTES].decode("utf-8", errors="replace")
                    )
            except OSError:
                is_text = False
            artifacts.append({
                "name": rel,
                "size_bytes": int(st.st_size),
                "is_text": is_text,
                "preview": preview if is_text else "",
                "preview_truncated": truncated,
            })
            if len(artifacts) >= MAX_OUTPUT_FILES:
                return artifacts
    return artifacts


def interpret_execution_result(
    *,
    language_id: str,
    language_label: str,
    status: str,
    compile_status: str,
    stdout: str,
    stderr: str,
    compile_stderr: str,
    exit_code: Optional[int],
    duration_ms: int,
    stdout_truncated: bool,
    stderr_truncated: bool,
    timed_out: bool,
    needs_stdin: bool,
    stdin_data: Optional[str],
    cli_args: list[str],
    expected_output: Optional[str],
    files: dict[str, str],
    output_files: list[dict[str, Any]],
    program_info: Optional[dict[str, Any]] = None,
    runtime_version: Optional[str] = None,
    error_message: Optional[str] = None,
) -> dict[str, Any]:
    """Produces an accurate, honest execution interpretation beyond raw exit codes."""
    info = program_info or classify_program_kind(language_id, files, needs_stdin=needs_stdin)
    kind = info["kind"]
    has_out_stmt = bool(info["has_output_stmt"])
    service_info = info.get("service")
    clean_out = (stdout or "").strip()
    clean_err = (stderr or "").strip()
    ver_sfx = f" ({runtime_version})" if runtime_version else ""

    warnings: list[str] = []
    suggestions: list[str] = []
    expected_match: Optional[bool] = None

    if stdout_truncated or stderr_truncated:
        warnings.append("Output exceeded the bounded sandbox limit and was truncated.")

    # Non-executed / deferred / blocked states
    if status == "awaiting_input":
        return {
            "outcome_kind": "awaiting_input",
            "badge_label": "Input Required",
            "tone": "info",
            "program_kind": kind,
            "summary": f"Detected **{language_label}**{ver_sfx} program requiring interactive input (`stdin`). Enter input below and click **Run**.",
            "warnings": warnings,
            "suggestions": ["Provide one value per line if the program reads multiple inputs."],
            "expected_match": None,
            "output_files": [],
            "service_info": service_info,
        }

    if status == "service_detected" or (service_info and timed_out):
        port = (service_info or {}).get("port")
        port_note = f" on port `{port}`" if port else ""
        return {
            "outcome_kind": "service_detected",
            "badge_label": "Service Detected",
            "tone": "info",
            "program_kind": "service",
            "summary": (
                f"Detected a long-running **{language_label}** server/service{port_note}. "
                "Single-shot chat execution does not keep background services alive; open this project in a Code Workspace to start it as an approved managed service with a verified loopback preview."
            ),
            "warnings": ["Not kept running in single-shot chat sandbox to prevent hung containers."],
            "suggestions": ["Upload/open as a Code Workspace to use Managed Services & Preview lifecycle controls."],
            "expected_match": None,
            "output_files": output_files,
            "service_info": service_info,
        }

    if status == "blocked":
        return {
            "outcome_kind": "blocked",
            "badge_label": "Blocked",
            "tone": "warning",
            "program_kind": kind,
            "summary": f"**{language_label}** execution is currently **blocked**: {error_message or 'Runtime unavailable.'}",
            "warnings": warnings,
            "suggestions": ["No host execution fallback or simulated output was used."],
            "expected_match": None,
            "output_files": [],
            "service_info": service_info,
        }

    if status == "sandbox_unavailable":
        return {
            "outcome_kind": "sandbox_unavailable",
            "badge_label": "Docker Unavailable",
            "tone": "warning",
            "program_kind": kind,
            "summary": f"**{language_label}** code was **not executed**: Docker sandbox is unavailable on this host.",
            "warnings": warnings,
            "suggestions": ["Start Docker Desktop to execute code in an isolated sandbox."],
            "expected_match": None,
            "output_files": [],
            "service_info": service_info,
        }

    if status == "compile_error":
        return {
            "outcome_kind": "compile_error",
            "badge_label": "Compile Error",
            "tone": "error",
            "program_kind": kind,
            "summary": f"**{language_label}**{ver_sfx} compilation **failed** in isolated Docker sandbox.",
            "warnings": warnings,
            "suggestions": ["Review the compiler diagnostics below and fix the reported line(s)."],
            "expected_match": False if expected_output is not None else None,
            "output_files": [],
            "service_info": service_info,
        }

    if status == "timeout" or timed_out:
        return {
            "outcome_kind": "timeout",
            "badge_label": "Timed Out",
            "tone": "warning",
            "program_kind": kind,
            "summary": f"**{language_label}**{ver_sfx} execution **timed out** in isolated Docker sandbox and was terminated.",
            "warnings": warnings + ["Check for infinite loops or blocking waits (e.g., waiting for input or network)."],
            "suggestions": ["Provide required input if the program blocks on stdin, or reduce loop work."],
            "expected_match": False if expected_output is not None else None,
            "output_files": output_files,
            "service_info": service_info,
        }

    if status == "cancelled":
        return {
            "outcome_kind": "cancelled",
            "badge_label": "Cancelled",
            "tone": "warning",
            "program_kind": kind,
            "summary": f"**{language_label}** execution was **cancelled**.",
            "warnings": warnings,
            "suggestions": [],
            "expected_match": None,
            "output_files": output_files,
            "service_info": service_info,
        }

    if status == "failed":
        if needs_stdin and not (stdin_data or "").strip() and _INPUT_FAILURE_RE.search(clean_err):
            return {
                "outcome_kind": "input_failure",
                "badge_label": "Input Required",
                "tone": "warning",
                "program_kind": kind,
                "summary": f"**{language_label}**{ver_sfx} failed while reading input (`stdin` was empty or incomplete).",
                "warnings": warnings + ["Program expected input before exiting cleanly."],
                "suggestions": ["Use **Edit input & rerun** to supply the required input value(s)."],
                "expected_match": False if expected_output is not None else None,
                "output_files": output_files,
                "service_info": service_info,
            }
        return {
            "outcome_kind": "runtime_error",
            "badge_label": "Runtime Error",
            "tone": "error",
            "program_kind": kind,
            "summary": f"**{language_label}**{ver_sfx} exited with a runtime error (`exit {exit_code}`, {duration_ms} ms).",
            "warnings": warnings,
            "suggestions": ["Inspect `stderr` and `exit code` below to locate the failure."],
            "expected_match": False if expected_output is not None else None,
            "output_files": output_files,
            "service_info": service_info,
        }

    if status == "passed":
        # Check expected output match explicitly when supplied
        if expected_output is not None:
            expected_match = clean_out == expected_output.strip()
            if not expected_match:
                warnings.append("Actual output did not match the expected output.")
                return {
                    "outcome_kind": "expected_mismatch",
                    "badge_label": "Output Mismatch",
                    "tone": "warning",
                    "program_kind": kind,
                    "summary": f"**{language_label}**{ver_sfx} exited cleanly (`exit 0`, {duration_ms} ms), **but output did not match expected output**.",
                    "warnings": warnings,
                    "suggestions": ["Compare stdout with expected output below."],
                    "expected_match": False,
                    "output_files": output_files,
                    "service_info": service_info,
                }

        # Files created inside isolated workspace
        if output_files and not clean_out:
            names = ", ".join(f"`{f['name']}`" for f in output_files[:4])
            return {
                "outcome_kind": "files_created",
                "badge_label": "Files Created",
                "tone": "success",
                "program_kind": kind,
                "summary": f"Executed **{language_label}**{ver_sfx} (`exit 0`, {duration_ms} ms) — created {len(output_files)} output file(s): {names}.",
                "warnings": warnings,
                "suggestions": [],
                "expected_match": expected_match,
                "output_files": output_files,
                "service_info": service_info,
            }

        # Standard output produced
        if clean_out:
            trunc_note = " (output truncated)" if stdout_truncated else ""
            file_note = f" and created {len(output_files)} file(s)" if output_files else ""
            return {
                "outcome_kind": "output_truncated" if stdout_truncated else "output_produced",
                "badge_label": "Truncated" if stdout_truncated else "Passed",
                "tone": "warning" if stdout_truncated else "success",
                "program_kind": kind,
                "summary": f"Executed **{language_label}**{ver_sfx} in isolated Docker sandbox (`exit 0`, {duration_ms} ms){file_note}{trunc_note}.",
                "warnings": warnings,
                "suggestions": [],
                "expected_match": expected_match,
                "output_files": output_files,
                "service_info": service_info,
            }

        # Exit 0 with EMPTY stdout: distinguish snippet-only vs intentional no-output vs likely missing output!
        if kind == "function_or_library":
            return {
                "outcome_kind": "snippet_not_standalone",
                "badge_label": "Snippet Only",
                "tone": "info",
                "program_kind": kind,
                "summary": (
                    f"This **{language_label}** block is a reusable function/class snippet without a caller or entry point, "
                    "so it produces no standalone output."
                ),
                "warnings": warnings,
                "suggestions": [
                    "Add an entry point (`main()`) or call the function with sample input to execute and see output."
                ],
                "expected_match": expected_match,
                "output_files": output_files,
                "service_info": service_info,
            }

        if kind in ("file_writer", "database"):
            reason = {
                "file_writer": "Program finished without printing to stdout (no new output files were detected).",
                "database": "SQL statements completed with no SELECT result rows.",
            }[kind]
            return {
                "outcome_kind": "no_output_intentional",
                "badge_label": "No Output",
                "tone": "success",
                "program_kind": kind,
                "summary": f"Executed **{language_label}**{ver_sfx} (`exit 0`, {duration_ms} ms) with no stdout. {reason}",
                "warnings": warnings,
                "suggestions": [],
                "expected_match": expected_match,
                "output_files": output_files,
                "service_info": service_info,
            }

        if has_out_stmt or info.get("uses_cli_args") and not cli_args:
            missing_reason = (
                "Code appears to expect command-line arguments (`cli_args`) and none were provided."
                if info.get("uses_cli_args") and not cli_args
                else "Code contains output statement(s) that were not executed (check branches/entry point)."
            )
            warnings.append(missing_reason)
            return {
                "outcome_kind": "warning_missing_output",
                "badge_label": "No Output (Check)",
                "tone": "warning",
                "program_kind": kind,
                "summary": f"**{language_label}**{ver_sfx} exited with `0` ({duration_ms} ms), **but produced no output**. {missing_reason}",
                "warnings": warnings,
                "suggestions": (
                    ["Use **Edit input & rerun** to pass CLI arguments."]
                    if info.get("uses_cli_args") and not cli_args
                    else ["Ensure your entry point calls the output statement and reaches the expected branch."]
                ),
                "expected_match": expected_match,
                "output_files": output_files,
                "service_info": service_info,
            }

        return {
            "outcome_kind": "no_output_intentional",
            "badge_label": "No Output",
            "tone": "success",
            "program_kind": kind,
            "summary": f"Executed **{language_label}**{ver_sfx} (`exit 0`, {duration_ms} ms) — completed cleanly with no stdout output.",
            "warnings": warnings,
            "suggestions": [],
            "expected_match": expected_match,
            "output_files": output_files,
            "service_info": service_info,
        }

    return {
        "outcome_kind": "error",
        "badge_label": "Error",
        "tone": "error",
        "program_kind": kind,
        "summary": f"**{language_label}** execution finished with status: `{status}`.",
        "warnings": warnings,
        "suggestions": [],
        "expected_match": None,
        "output_files": output_files,
        "service_info": service_info,
    }
