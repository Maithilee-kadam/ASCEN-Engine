import ast
import asyncio
import difflib
import importlib
import json
import pkgutil
import re
import shlex
import sys
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig, docker_runner
from app.sandbox.runtime_registry import get_runtime_spec

# Strictly standardized verification statuses
STATUS_PASSED = "PASSED"
STATUS_FAILED = "FAILED"
STATUS_NOT_EXECUTED = "NOT EXECUTED"
STATUS_NOT_APPLICABLE = "NOT APPLICABLE"
STATUS_NOT_VERIFIABLE = "NOT VERIFIABLE"

_CDN_REACT_PATTERNS = [
    re.compile(r"unpkg\.com/(?:react|react-dom|@babel|babel)", re.IGNORECASE),
    re.compile(r"cdn\.jsdelivr\.net/npm/(?:react|react-dom|@babel|babel)", re.IGNORECASE),
    re.compile(r"cdnjs\.cloudflare\.com/ajax/libs/(?:react|babel)", re.IGNORECASE),
    re.compile(r"esm\.sh/react", re.IGNORECASE),
    re.compile(r"text/babel", re.IGNORECASE),
]

_PLACEHOLDER_PATTERNS = [
    re.compile(r"\bTODO\b"),
    re.compile(r"\bFIXME\b"),
    re.compile(r"YOUR_CODE_HERE", re.IGNORECASE),
    re.compile(r"//\s*\.\.\.\s*(?:existing|rest|other|implement|add more)", re.IGNORECASE),
    re.compile(r"#\s*\.\.\.\s*(?:existing|rest|other|implement|add more)", re.IGNORECASE),
    re.compile(r"""['"](?:dummy[-_]?token|mock[-_]?token|fake[-_]?token|test[-_]?token|static[-_]?token|placeholder[-_]?token)['"]""", re.IGNORECASE),
    re.compile(r"""\b(?:onSubmit|onClick)\s*=\s*\{\s*\([^)]*\)\s*=>\s*\{\s*\}\s*\}"""),
    re.compile(r"""\b(?:const|let)\s+logout\s*=\s*\([^)]*\)\s*=>\s*\{\s*\}"""),
]

_RETURN_NULL_STUB_RE = re.compile(
    r"""\b(?:public|private|protected)\s+[A-Za-z0-9_<>,\s\[\]?]+\s+update\s*\([^)]*\)\s*\{[^}]*\breturn\s+null\s*;""",
    re.DOTALL,
)

# Canonical strict P0-5 / Stage 4.1 verification statuses
VERIFICATION_FULLY_VERIFIED = "FULLY_VERIFIED"
VERIFICATION_BUILD_VERIFIED = "BUILD_VERIFIED"
VERIFICATION_PARTIALLY_VERIFIED = "PARTIALLY_VERIFIED"
VERIFICATION_UNCOMPILED = "UNCOMPILED"
VERIFICATION_NEEDS_REVIEW = "NEEDS_REVIEW"
VERIFICATION_FAILED = "FAILED"

_REL_JS_IMPORT_RE = re.compile(
    r"""(?:import\s*\(\s*|import\s+(?:[\s\S]*?\s+from\s+)?|export\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*)["'](\.[^"']+)["']"""
)
_BARE_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|import\s+|require\s*\(\s*)["']([^"'.@/][^"']*)["']"""
)
_NODE_BUILTINS = frozenset({
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants",
    "crypto", "dgram", "diagnostics_channel", "dns", "domain", "events", "fs", "http",
    "http2", "https", "inspector", "module", "net", "os", "path", "perf_hooks", "process",
    "punycode", "querystring", "readline", "repl", "stream", "string_decoder", "sys",
    "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi",
    "worker_threads", "zlib",
})
_PY_IMPORT_TO_PYPI: dict[str, tuple[str, ...]] = {
    "pydantic_settings": ("pydantic-settings",),
    "sklearn": ("scikit-learn",),
    "cv2": ("opencv-python", "opencv-python-headless", "opencv-contrib-python"),
    "pil": ("pillow",),
    "yaml": ("pyyaml",),
    "dotenv": ("python-dotenv",),
    "jose": ("python-jose",),
    "bs4": ("beautifulsoup4",),
    "jwt": ("pyjwt",),
    "dateutil": ("python-dateutil",),
    "multipart": ("python-multipart",),
    "psycopg2": ("psycopg2", "psycopg2-binary"),
    "mysqldb": ("mysqlclient",),
    "magic": ("python-magic", "python-magic-bin"),
    "fitz": ("pymupdf",),
    "docx": ("python-docx",),
    "pptx": ("python-pptx",),
    "openpyxl": ("openpyxl",),
    "google": ("google-genai", "google-api-python-client", "google-auth"),
    "fastapi": ("fastapi",),
    "uvicorn": ("uvicorn",),
    "sqlalchemy": ("sqlalchemy",),
    "passlib": ("passlib",),
    "bcrypt": ("bcrypt",),
    "flask": ("flask",),
    "django": ("django",),
    "starlette": ("starlette", "fastapi"),
    "httpx": ("httpx",),
}
_STDLIB_NAMES: frozenset[str] = frozenset(
    getattr(sys, "stdlib_module_names", ())
) | frozenset({"__future__", "builtins", "typing_extensions"})


def _normalize_pkg_name(raw: str) -> str:
    clean = re.split(r"[<>=!~;\[\s]", (raw or "").strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", clean.lower()).strip("-")


def _parse_python_declared_deps(files: dict[str, str]) -> tuple[bool, set[str]]:
    """Returns (has_manifest, normalized_declared_package_names)."""
    declared: set[str] = set()
    has_manifest = False
    for p, content in files.items():
        fn = Path(p).name.lower()
        if fn == "requirements.txt":
            has_manifest = True
            for line in (content or "").splitlines():
                s = line.split("#", 1)[0].strip()
                if not s or s.startswith(("-", "--")):
                    continue
                norm = _normalize_pkg_name(s)
                if norm:
                    declared.add(norm)
        elif fn == "pyproject.toml":
            has_manifest = True
            for m in re.findall(r"""["']([A-Za-z0-9_.\-\[\]]+(?:\s*[=<>!~][^"']*)?)["']""", content or ""):
                norm = _normalize_pkg_name(m)
                if norm:
                    declared.add(norm)
    return has_manifest, declared


def _collect_local_py_modules(files: dict[str, str]) -> set[str]:
    locals_set: set[str] = set()
    for p in files:
        if not p.endswith(".py"):
            continue
        parts = Path(p).parts
        for idx, part in enumerate(parts):
            if idx == len(parts) - 1:
                stem = Path(part).stem
                if stem and stem != "__init__":
                    locals_set.add(stem.lower())
            else:
                locals_set.add(part.lower())
    return locals_set


_AI_ML_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"scikit-learn|sklearn|pytorch|torch|tensorflow|keras|transformers|langchain|"
    r"chromadb|faiss|pinecone|qdrant|sentence-transformers|embeddings?|pypdf|"
    r"jupyter|pandas|numpy|xgboost|lightgbm|rag"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_REACT_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*)["']react(?:-dom)?["']""",
    re.IGNORECASE,
)
_EXPRESS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*)["']express["']""",
    re.IGNORECASE,
)


_PYDANTIC_EMAIL_EXTRA_RE = re.compile(r"pydantic\s*\[[^\]]*\bemail\b[^\]]*\]", re.IGNORECASE)


def _py_files_use_email_str(py_files: dict[str, str]) -> bool:
    """Return True if any non-test Python file imports or references pydantic EmailStr."""
    for p, content in sorted(py_files.items()):
        if not p.endswith(".py"):
            continue
        low_p = p.lower().replace("\\", "/")
        if "/tests/" in f"/{low_p}" or Path(low_p).name.startswith("test_") or Path(low_p).name.endswith("_test.py") or Path(low_p).name == "conftest.py":
            continue
        try:
            tree = ast.parse(content, filename=p)
        except SyntaxError:
            if re.search(r"\bEmailStr\b", content or ""):
                return True
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.alias) and node.name == "EmailStr":
                return True
            if isinstance(node, ast.Name) and node.id == "EmailStr":
                return True
            if isinstance(node, ast.Attribute) and node.attr == "EmailStr":
                return True
    return False


def _has_email_validator_declared(manifest_texts: list[str], declared: set[str]) -> bool:
    """Return True if email-validator or pydantic[email] is declared."""
    if "email-validator" in declared:
        return True
    return any(_PYDANTIC_EMAIL_EXTRA_RE.search(text or "") for text in manifest_texts)


def _py_files_use_multipart(py_files: dict[str, str]) -> bool:
    """Return True if any non-test FastAPI Python file uses form/file parsing that requires python-multipart."""
    _mp_symbols = {"OAuth2PasswordRequestForm", "UploadFile"}
    for p, content in sorted(py_files.items()):
        if not p.endswith(".py"):
            continue
        low_p = p.lower().replace("\\", "/")
        if "/tests/" in f"/{low_p}" or Path(low_p).name.startswith("test_") or Path(low_p).name.endswith("_test.py") or Path(low_p).name == "conftest.py":
            continue
        try:
            tree = ast.parse(content, filename=p)
        except SyntaxError:
            if re.search(r"\b(?:OAuth2PasswordRequestForm|UploadFile|Form\(|File\()\b", content or ""):
                return True
            continue
        fastapi_imported_form = False
        for node in ast.walk(tree):
            if isinstance(node, ast.alias) and node.name in _mp_symbols:
                return True
            if isinstance(node, ast.Name) and node.id in _mp_symbols:
                return True
            if isinstance(node, ast.Attribute) and node.attr in _mp_symbols:
                return True
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("fastapi"):
                for alias in node.names:
                    if alias.name in ("Form", "File", "UploadFile", "OAuth2PasswordRequestForm"):
                        fastapi_imported_form = True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ("Form", "File") and isinstance(node.func.value, ast.Name) and node.func.value.id == "fastapi":
                    return True
        if fastapi_imported_form:
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("Form", "File"):
                    return True
    return False


def _has_python_multipart_declared(declared: set[str]) -> bool:
    """Return True if python-multipart is declared."""
    return "python-multipart" in declared


def _append_requirement_line(content: str, package_spec: str) -> str:
    eol = "\r\n" if "\r\n" in content else "\n"
    if content and not content.endswith(("\n", "\r\n")):
        return f"{content}{eol}{package_spec}{eol}"
    if content:
        return f"{content}{package_spec}{eol}"
    return f"{package_spec}{eol}"


def _pin_bcrypt_for_passlib(req_content: str) -> tuple[str, bool]:
    """Pins bcrypt==4.0.1 when passlib is declared without a compatible bcrypt<4.1 pin."""
    if not req_content or not re.search(r"^\s*passlib(?:\[[^\]]*\])?(?:[=<>!~].*)?$", req_content, re.MULTILINE | re.IGNORECASE):
        return req_content, False
    bcrypt_line_re = re.compile(r"^(\s*)bcrypt(\s*(?:[=<>!~][^\s#]*)?)(.*)$", re.MULTILINE | re.IGNORECASE)
    m = bcrypt_line_re.search(req_content)
    if m:
        spec = (m.group(2) or "").strip()
        # Already pinned to a passlib-compatible 3.x / 4.0.x version
        if re.match(r"^==\s*(?:3\.|4\.0\.)", spec) or re.match(r"^<\s*4\.1\b", spec):
            return req_content, False
        # Leave explicit comments untouched, replace incompatible or unpinned spec
        replacement = f"{m.group(1)}bcrypt==4.0.1{m.group(3)}"
        return req_content[:m.start()] + replacement + req_content[m.end():], True
    return _append_requirement_line(req_content, "bcrypt==4.0.1"), True


def ensure_python_declared_extras(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Deterministically ensure required optional Python extras (e.g. email-validator for EmailStr,
    python-multipart for FastAPI OAuth2PasswordRequestForm/Form/File/UploadFile) and compatible
    bcrypt pinning for passlib are declared in the matching requirements.txt file.

    Returns (updated_files, added_notes) without mutating the input dict.
    """
    updated = dict(files)
    added: list[str] = []
    req_paths = [p for p in sorted(updated) if Path(p).name.lower() == "requirements.txt"]
    if not req_paths:
        return updated, added

    for req_path in req_paths:
        norm_req = req_path.replace("\\", "/")
        req_dir = norm_req.rsplit("/", 1)[0] + "/" if "/" in norm_req else ""
        scoped_py = {
            p: c for p, c in updated.items()
            if p.endswith(".py") and (
                (req_dir and p.replace("\\", "/").startswith(req_dir))
                or (not req_dir and not any(
                    other_dir and p.replace("\\", "/").startswith(other_dir)
                    for other_dir in (
                        r.replace("\\", "/").rsplit("/", 1)[0] + "/"
                        for r in req_paths if "/" in r.replace("\\", "/")
                    )
                ))
            )
        }
        if not scoped_py:
            continue

        sibling_manifests = {
            p: c for p, c in updated.items()
            if Path(p).name.lower() in ("requirements.txt", "pyproject.toml", "pipfile")
            and (
                (req_dir and p.replace("\\", "/").startswith(req_dir))
                or (not req_dir and "/" not in p.replace("\\", "/"))
            )
        }
        _, declared = _parse_python_declared_deps(sibling_manifests)

        if _py_files_use_email_str(scoped_py) and not _has_email_validator_declared(list(sibling_manifests.values()), declared):
            updated[req_path] = _append_requirement_line(updated[req_path] or "", "email-validator")
            declared.add("email-validator")
            added.append(f"{req_path}:email-validator")

        if _py_files_use_multipart(scoped_py) and not _has_python_multipart_declared(declared):
            updated[req_path] = _append_requirement_line(updated[req_path] or "", "python-multipart")
            declared.add("python-multipart")
            added.append(f"{req_path}:python-multipart")

        pinned_req, did_pin = _pin_bcrypt_for_passlib(updated[req_path] or "")
        if did_pin:
            updated[req_path] = pinned_req
            added.append(f"{req_path}:bcrypt==4.0.1")

    return updated, added


_VITE_PROXY_TARGET_RE = re.compile(
    r"""(\btarget\s*:\s*)(['"])(https?://(?:localhost|127\.0\.0\.1):\d+(?:/[^'"]*)?)\2""",
    re.IGNORECASE,
)


def ensure_vite_proxy_env_target(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Deterministically ensures Vite fullstack frontends forward `/api` to the live backend.

    1. Rewrites hardcoded localhost/127.0.0.1 Vite proxy targets to use
       ``process.env.VITE_API_PROXY_TARGET`` with the original URL as fallback.
    2. Adds a ``/api`` proxy block inside ``server: { ... }`` when a fullstack
       ``vite.config.*`` omits ``proxy``.
    3. Rewrites hardcoded ``baseURL: '/api'`` in ``services/api.*`` to honor
       ``import.meta.env.VITE_API_URL`` (falling back to ``'/api'``).

    Returns (updated_files, changed_paths) without mutating the input dict.
    """
    updated = dict(files)
    changed: list[str] = []
    has_backend = any(str(p).replace("\\", "/").lower().startswith("backend/") for p in updated)
    default_port = "8000"
    if any(Path(p).name.lower() in ("pom.xml", "build.gradle", "go.mod") for p in updated):
        default_port = "8080"

    for path in sorted(updated):
        norm = str(path).replace("\\", "/")
        name = Path(norm).name.lower()
        if name in ("vite.config.js", "vite.config.ts", "vite.config.mjs", "vite.config.cjs"):
            content = updated[path] or ""
            if "proxy" in content:
                if "VITE_API_PROXY_TARGET" not in content:
                    new_content, count = _VITE_PROXY_TARGET_RE.subn(
                        lambda m: f"{m.group(1)}process.env.VITE_API_PROXY_TARGET || {m.group(2)}{m.group(3)}{m.group(2)}",
                        content,
                    )
                    if count > 0 and new_content != content:
                        updated[path] = new_content
                        changed.append(path)
            elif has_backend:
                m_srv = re.search(r"(\bserver\s*:\s*\{)([^}]*)(\})", content)
                if m_srv:
                    inner = m_srv.group(2)
                    inner_stripped = inner.rstrip()
                    if inner_stripped and not inner_stripped.endswith(","):
                        inner_with_comma = inner_stripped + ","
                    else:
                        inner_with_comma = inner_stripped
                    proxy_snippet = (
                        f"{inner_with_comma}\n"
                        "    proxy: {\n"
                        "      '/api': {\n"
                        f"        target: process.env.VITE_API_PROXY_TARGET || 'http://localhost:{default_port}',\n"
                        "        changeOrigin: true,\n"
                        "      },\n"
                        "    },\n  "
                    )
                    new_content = content[: m_srv.start(2)] + proxy_snippet + content[m_srv.end(2) :]
                    if new_content != content:
                        updated[path] = new_content
                        changed.append(path)
            continue

        # Ensure Axios services/api.* respects VITE_API_URL when baseURL is hardcoded to '/api', '/', or ''
        low_norm = norm.lower()
        if (
            has_backend
            and "/services/" in f"/{low_norm}"
            and Path(low_norm).suffix in (".js", ".jsx", ".ts", ".tsx")
        ):
            content = updated[path] or ""
            if "VITE_API_URL" not in content:
                new_content, c_api = re.subn(
                    r"""(\bbaseURL\s*:\s*)(['"])/api/?\2""",
                    r"""\1import.meta.env.VITE_API_URL ? `${import.meta.env.VITE_API_URL.replace(/\/$/, '')}/api` : '/api'""",
                    content,
                )
                new_content, c_empty = re.subn(
                    r"""(\bbaseURL\s*:\s*)(['"])/?\2""",
                    r"""\1import.meta.env.VITE_API_URL || ''""",
                    new_content,
                )
                if (c_api > 0 or c_empty > 0) and new_content != content:
                    updated[path] = new_content
                    changed.append(path)

    return updated, changed


_RRD_IMPORT_RE = re.compile(
    r"""^([ \t]*import\s*\{)([^}]+)(\}\s*from\s*['"]react-router-dom['"]\s*;?[ \t]*\r?\n?)""",
    re.MULTILINE,
)


_ROUTER_PROVIDER_NAMES = ("BrowserRouter", "HashRouter", "MemoryRouter")


def _extract_router_local_names(src: str) -> set[str]:
    """Return local JSX tag names imported for BrowserRouter/HashRouter/MemoryRouter (including aliases like `BrowserRouter as Router`)."""
    names: set[str] = set()
    for match in _RRD_IMPORT_RE.finditer(src or ""):
        for raw in match.group(2).split(","):
            item = raw.strip()
            if not item:
                continue
            m_alias = re.match(r"^(BrowserRouter|HashRouter|MemoryRouter)\s+as\s+([A-Za-z_$][\w$]*)$", item)
            if m_alias:
                names.add(m_alias.group(2))
            elif item in _ROUTER_PROVIDER_NAMES:
                names.add(item)
    return names


def _strip_browser_router_import(src: str, router_names: set[str] | None = None) -> str:
    """Remove `BrowserRouter`/`HashRouter`/`MemoryRouter` (plain or aliased) from `react-router-dom` named imports."""
    target_names = set(router_names or ()) | {"BrowserRouter"}

    def _repl(match: re.Match[str]) -> str:
        raw_items = [part.strip() for part in match.group(2).split(",") if part.strip()]
        kept = []
        for item in raw_items:
            m_alias = re.match(r"^(BrowserRouter|HashRouter|MemoryRouter)\s+as\s+([A-Za-z_$][\w$]*)$", item)
            if m_alias and m_alias.group(2) in target_names:
                continue
            if item in target_names:
                continue
            kept.append(item)
        if len(kept) == len(raw_items):
            return match.group(0)
        if not kept:
            return ""
        return f"{match.group(1)} {', '.join(kept)} {match.group(3)}"

    return _RRD_IMPORT_RE.sub(_repl, src)


def ensure_single_react_router(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Deterministically unwrap duplicate `<BrowserRouter>` (including aliased imports such as
    `import { BrowserRouter as Router } from 'react-router-dom'` -> `<Router>`) inside `App.*`
    when the sibling `main.*` entry file already mounts a router provider.

    Returns (updated_files, changed_paths) without mutating the input dict.
    """
    updated = dict(files)
    changed: list[str] = []
    exts = (".jsx", ".tsx", ".js", ".ts")

    by_dir: dict[str, dict[str, str]] = {}
    for path in sorted(updated):
        norm = path.replace("\\", "/")
        p = Path(norm)
        if p.suffix.lower() not in exts:
            continue
        stem = p.stem
        if stem in ("main", "App"):
            parent = norm.rsplit("/", 1)[0] if "/" in norm else ""
            by_dir.setdefault(parent, {})[stem] = path

    for _parent, pair in sorted(by_dir.items()):
        main_path = pair.get("main")
        app_path = pair.get("App")
        if not main_path or not app_path:
            continue
        main_src = updated[main_path] or ""
        app_src = updated[app_path] or ""
        main_routers = _extract_router_local_names(main_src) | {"BrowserRouter"}
        main_has_router = any(
            re.search(rf"<\s*{re.escape(name)}\b", main_src) for name in main_routers
        )
        if not main_has_router:
            continue
        if "createBrowserRouter" in app_src or "RouterProvider" in app_src:
            continue

        app_routers = _extract_router_local_names(app_src)
        # Only match tags explicitly imported from react-router-dom (or literal BrowserRouter)
        candidate_tags = sorted(app_routers | {"BrowserRouter"})
        matched_tag = None
        for tag in candidate_tags:
            open_tags = re.findall(rf"<\s*{re.escape(tag)}\s*>", app_src)
            all_open_tags = re.findall(rf"<\s*{re.escape(tag)}\b", app_src)
            close_tags = re.findall(rf"</\s*{re.escape(tag)}\s*>", app_src)
            if len(open_tags) == 1 and len(all_open_tags) == 1 and len(close_tags) == 1:
                matched_tag = tag
                break
        if not matched_tag:
            continue

        new_app = re.sub(rf"<\s*{re.escape(matched_tag)}\s*>", "<>", app_src, count=1)
        new_app = re.sub(rf"</\s*{re.escape(matched_tag)}\s*>", "</>", new_app, count=1)
        new_app = _strip_browser_router_import(new_app, {matched_tag})
        if new_app != app_src:
            updated[app_path] = new_app
            changed.append(app_path)

    return updated, changed


def ensure_preview_router_basename(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Deterministically adds a dynamic preview-proxy ``basename`` to ``<BrowserRouter>``
    so React Router apps do not strip ``/api/v1/workspaces/<id>/live/<port>`` or
    ``/api/v1/workspaces/<id>/preview/<svc_id>`` on client-side redirects.

    Safe and zero-impact when run standalone (``basename`` evaluates to ``undefined``).
    """
    updated = dict(files)
    changed: list[str] = []
    basename_expr = (
        "(typeof window !== 'undefined' ? "
        "(window.location.pathname.match(/^(\\/api\\/v1\\/workspaces\\/[^/]+\\/(?:live\\/\\d+|previews?\\/[^/]+))/) || [])[1] "
        ": undefined)"
    )
    for path in sorted(updated):
        low = path.replace("\\", "/").lower()
        if not low.endswith((".jsx", ".tsx", ".js", ".ts")):
            continue
        if low.startswith("backend/") or "node_modules/" in low:
            continue
        src = updated[path] or ""
        if "BrowserRouter" not in src or "basename=" in src:
            continue
        new_src, count = re.subn(
            r"<\s*BrowserRouter\s*>",
            lambda _m: f"<BrowserRouter basename={{{basename_expr}}}>",
            src,
            count=1,
        )
        if count > 0 and new_src != src:
            updated[path] = new_src
            changed.append(path)
    return updated, changed


_NEXT_USE_CLIENT_DIRECTIVE_RE = re.compile(
    r"""^\s*(?:/\*[\s\S]*?\*/\s*|//[^\n]*\n\s*)*['"]use client['"]\s*;?"""
)
_NEXT_CLIENT_HOOK_RE = re.compile(
    r"\b(?:useState|useEffect|useReducer|useRef|useContext|useCallback|useMemo|useLayoutEffect|useRouter|usePathname|useSearchParams|useParams)\s*\("
)
_NEXT_INLINE_HANDLER_RE = re.compile(
    r"\bon(?:Click|Change|Submit|KeyDown|KeyUp|KeyPress|Blur|Focus|Input|MouseEnter|MouseLeave|DoubleClick|TouchStart|TouchEnd)\s*=\s*\{\s*(?:\(|function\b|async\b)"
)
_NEXT_SERVER_ONLY_EXPORT_RE = re.compile(
    r"\bexport\s+(?:const\s+metadata\b|async\s+function\s+generateMetadata\b|function\s+generateMetadata\b|default\s+async\s+function\b)"
)


def is_nextjs_app_router_project(files: dict[str, str]) -> bool:
    """Returns True when files represent a Next.js App Router workspace."""
    norm_paths = [str(p).replace("\\", "/").lstrip("./").lower() for p in (files or {})]
    for np in norm_paths:
        if re.search(r"(?:^|/)(?:src/)?app/layout\.(?:tsx|jsx|ts|js)$", np):
            return True
    has_app_dir = any(re.search(r"(?:^|/)(?:src/)?app/page\.(?:tsx|jsx|ts|js)$", np) for np in norm_paths)
    if not has_app_dir:
        return False
    for p, content in (files or {}).items():
        if Path(p).name.lower() == "package.json":
            try:
                pkg = json.loads(content or "{}")
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                if any(str(k).lower() == "next" for k in deps):
                    return True
            except Exception:
                continue
    return False


def ensure_nextjs_use_client(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Prepends 'use client'; to Next.js App Router components using client hooks or inline handlers.

    Skips layout files, API routes, files already marked 'use client', and files with
    server-only exports (metadata / generateMetadata / default async function) so those
    are surfaced to repair rather than silently broken.
    """
    if not is_nextjs_app_router_project(files):
        return files, []
    updated = dict(files)
    changed: list[str] = []
    for path, content in list(updated.items()):
        np = str(path).replace("\\", "/").lstrip("./").lower()
        if Path(np).suffix not in (".tsx", ".jsx"):
            continue
        if "/api/" in f"/{np}" or re.search(r"(?:^|/)(?:src/)?app/layout\.(?:tsx|jsx)$", np):
            continue
        if not re.search(r"(?:^|/)(?:src/)?(?:app|components)/", np):
            continue
        src = content or ""
        if _NEXT_USE_CLIENT_DIRECTIVE_RE.match(src):
            continue
        if _NEXT_SERVER_ONLY_EXPORT_RE.search(src):
            continue
        if not (_NEXT_CLIENT_HOOK_RE.search(src) or _NEXT_INLINE_HANDLER_RE.search(src)):
            continue
        updated[path] = f"'use client';\n\n{src}"
        changed.append(path)
    return updated, changed


def _find_missing_python_deps(files: dict[str, str], *, allow_without_manifest: bool = False) -> list[str]:
    has_manifest, declared = _parse_python_declared_deps(files)
    if not has_manifest and not allow_without_manifest:
        return []
    local_mods = _collect_local_py_modules(files)
    missing: list[str] = []
    seen: set[str] = set()

    for p, content in sorted(files.items()):
        if not p.endswith(".py"):
            continue
        low_p = p.lower().replace("\\", "/")
        if "/tests/" in f"/{low_p}" or Path(low_p).name.startswith("test_") or Path(low_p).name.endswith("_test.py") or Path(low_p).name == "conftest.py":
            continue
        try:
            tree = ast.parse(content, filename=p)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            tops: list[str] = []
            if isinstance(node, ast.Import):
                tops = [alias.name.split(".", 1)[0] for alias in node.names if alias.name]
            elif isinstance(node, ast.ImportFrom) and (node.level or 0) == 0 and node.module:
                tops = [node.module.split(".", 1)[0]]
            for top in tops:
                top_low = top.lower()
                if not top_low or top_low in _STDLIB_NAMES or top_low in local_mods:
                    continue
                if top_low in seen:
                    continue
                norm = _normalize_pkg_name(top)
                candidates = (norm,) + _PY_IMPORT_TO_PYPI.get(top_low, ())
                if any(c in declared for c in candidates):
                    continue
                # FastAPI implicitly installs pydantic & starlette
                if top_low in ("pydantic", "starlette") and "fastapi" in declared:
                    continue
                seen.add(top_low)
                hint = _PY_IMPORT_TO_PYPI.get(top_low, (norm,))[0]
                if hint != top_low:
                    missing.append(f"{top} (add '{hint}' to requirements.txt)")
                else:
                    missing.append(top)
    # Catch Pydantic EmailStr usage when neither email-validator nor pydantic[email] is declared
    if "email_validator" not in seen and "email-validator" not in declared:
        req_texts = [
            c for p, c in files.items()
            if Path(p).name.lower() in ("requirements.txt", "pyproject.toml", "pipfile")
        ]
        if _py_files_use_email_str(files) and not _has_email_validator_declared(req_texts, declared):
            missing.append("email-validator (required by pydantic.EmailStr — add 'email-validator' to requirements.txt)")
    # Catch FastAPI form/file parsing (OAuth2PasswordRequestForm, UploadFile, Form, File) without python-multipart
    if "multipart" not in seen and "python-multipart" not in declared:
        if _py_files_use_multipart(files) and not _has_python_multipart_declared(declared):
            missing.append("python-multipart (required by FastAPI Form/File/OAuth2PasswordRequestForm — add 'python-multipart' to requirements.txt)")
    return missing


def _find_missing_js_deps(files: dict[str, str], pkg_paths: list[str]) -> list[str]:
    missing: list[str] = []
    seen: set[tuple[str, str]] = set()
    for pkg_p in pkg_paths:
        try:
            pkg = json.loads(files[pkg_p])
        except Exception:
            continue
        deps = {
            k.lower()
            for k in {
                **(pkg.get("dependencies") or {}),
                **(pkg.get("devDependencies") or {}),
                **(pkg.get("peerDependencies") or {}),
            }.keys()
        }
        pkg_dir = str(Path(pkg_p).parent).replace("\\", "/")
        prefix = "" if pkg_dir in ("", ".") else f"{pkg_dir}/"
        for p, content in sorted(files.items()):
            if prefix and not p.startswith(prefix):
                continue
            if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
                continue
            low_p = p.lower()
            fn = Path(low_p).name
            if (
                "/tests/" in f"/{low_p}"
                or "/__tests__/" in f"/{low_p}"
                or ".test." in fn
                or ".spec." in fn
                or fn.endswith(".config.js")
                or fn.endswith(".config.ts")
                or fn.endswith(".config.mjs")
                or fn.endswith(".d.ts")
            ):
                continue
            for spec in _BARE_JS_IMPORT_RE.findall(content or ""):
                s = spec.strip()
                if (
                    not s
                    or s.startswith(("node:", "http:", "https:", "data:", "virtual:", "bun:"))
                    or re.search(r"\.(?:css|scss|less|svg|png|jpe?g|webp|json)$", s, re.IGNORECASE)
                ):
                    continue
                if s.startswith("@"):
                    parts = s.split("/")
                    pkg_name = "/".join(parts[:2]) if len(parts) >= 2 else s
                else:
                    pkg_name = s.split("/", 1)[0]
                pkg_low = pkg_name.lower()
                if not pkg_low or pkg_low in _NODE_BUILTINS or pkg_low in deps:
                    continue
                # Allow subpath/internal tsconfig aliases (e.g., ~/ or src/)
                if pkg_low in ("src", "app", "components", "pages", "utils", "services", "hooks", "context"):
                    continue
                if (pkg_p, pkg_name) not in seen:
                    seen.add((pkg_p, pkg_name))
                    missing.append(f"{pkg_name} (missing in {pkg_p})")
    return missing


def _find_missing_js_deps_without_manifest(files: dict[str, str]) -> list[str]:
    """Detects bare third-party JS/TS imports when no package.json exists."""
    missing: list[str] = []
    seen: set[str] = set()
    for p, content in sorted(files.items()):
        if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            continue
        low_p = p.lower()
        fn = Path(low_p).name
        if (
            "/tests/" in f"/{low_p}"
            or "/__tests__/" in f"/{low_p}"
            or ".test." in fn
            or ".spec." in fn
            or fn.endswith((".config.js", ".config.ts", ".config.mjs", ".d.ts"))
        ):
            continue
        for spec in _BARE_JS_IMPORT_RE.findall(content or ""):
            s = spec.strip()
            if (
                not s
                or s.startswith(("node:", "http:", "https:", "data:", "virtual:", "bun:"))
                or re.search(r"\.(?:css|scss|less|svg|png|jpe?g|webp|json)$", s, re.IGNORECASE)
            ):
                continue
            pkg_name = "/".join(s.split("/")[:2]) if s.startswith("@") and "/" in s else s.split("/", 1)[0]
            pkg_low = pkg_name.lower()
            if not pkg_low or pkg_low in _NODE_BUILTINS or pkg_low in ("src", "app", "components", "pages", "utils", "services", "hooks", "context", "contexts"):
                continue
            if pkg_name not in seen:
                seen.add(pkg_name)
                missing.append(f"{pkg_name} (no package.json)")
    return missing


def _find_unresolved_python_local_imports(files: dict[str, str]) -> list[str]:
    """Checks relative imports and local-package absolute imports in Python files.

    Avoids false positives for stdlib and third-party packages by checking absolute
    imports ONLY when their top-level package matches a local file or package root.
    """
    py_paths = sorted(p.replace("\\", "/").lstrip("/") for p in files if p.endswith(".py"))
    if not py_paths:
        return []
    py_set = set(py_paths)

    # Identify source roots (repo root plus common subdirs like backend/, src/)
    roots: set[str] = {""}
    for p in py_paths:
        parts = p.split("/")
        if len(parts) >= 2 and parts[0].lower() in ("backend", "src", "api", "server"):
            roots.add(parts[0] + "/")
            if len(parts) >= 3 and parts[1].lower() == "src":
                roots.add(f"{parts[0]}/src/")

    # Detect dedicated Python service roots (subdirs containing a Python manifest).
    # At runtime the container runs with `-w /workspace/<svc_root>`, so importing
    # `from <svc_root>.app...` inside `<svc_root>/...` fails with ModuleNotFoundError.
    all_paths_norm = {p.replace("\\", "/").lstrip("/") for p in files}
    _py_manifests = {"requirements.txt", "pyproject.toml", "setup.py", "pipfile"}
    service_roots: set[str] = set()
    for p in all_paths_norm:
        parts = p.split("/")
        if (
            len(parts) == 2
            and parts[0].lower() in ("backend", "api", "server")
            and parts[1].lower() in _py_manifests
        ):
            service_roots.add(parts[0])

    def _file_service_root(file_path: str) -> Optional[str]:
        parts = file_path.split("/")
        if len(parts) >= 2 and parts[0] in service_roots:
            return parts[0]
        return None

    local_dirs: set[str] = set()
    local_roots: set[str] = set()
    for p in py_paths:
        parts = p.split("/")
        for i in range(1, len(parts)):
            local_dirs.add("/".join(parts[:i]))
        for root in roots:
            if not p.startswith(root):
                continue
            rel = p[len(root):]
            if not rel:
                continue
            top = rel.split("/", 1)[0]
            stem = Path(top).stem if top.endswith(".py") else top
            if stem and stem != "__init__" and stem.lower() not in _STDLIB_NAMES:
                local_roots.add(stem)

    def _module_exists(base_rel: str, *, preferred_root: Optional[str] = None) -> tuple[bool, bool]:
        """Returns (exists, is_explicit_module_or_init)."""
        norm = base_rel.strip("/")
        if not norm:
            return True, False
        search_roots = (preferred_root,) if preferred_root is not None else tuple(roots)
        for root in search_roots:
            cand = f"{root}{norm}"
            if f"{cand}.py" in py_set or f"{cand}/__init__.py" in py_set:
                return True, True
            if cand in local_dirs:
                return True, False
        return False, False

    def _rel_module_exists(cand_no_root: str) -> tuple[bool, bool]:
        norm = cand_no_root.strip("/")
        if not norm:
            return True, False
        if f"{norm}.py" in py_set or f"{norm}/__init__.py" in py_set:
            return True, True
        if norm in local_dirs:
            return True, False
        return False, False

    def _resolve_relative_dir(file_path: str, level: int) -> Optional[str]:
        parts = file_path.split("/")[:-1]  # directory of importing file
        up = max(level - 1, 0)
        if up > len(parts):
            return None
        return "/".join(parts[: len(parts) - up]) if up else "/".join(parts)

    unresolved: list[str] = []
    seen: set[str] = set()

    for p in py_paths:
        low_p = p.lower()
        if "/tests/" in f"/{low_p}" or Path(low_p).name.startswith("test_") or Path(low_p).name.endswith("_test.py") or Path(low_p).name == "conftest.py":
            continue
        try:
            tree = ast.parse(files[p], filename=p)
        except SyntaxError:
            continue

        svc_root = _file_service_root(p)
        pref_root = f"{svc_root}/" if svc_root else None

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if (node.level or 0) > 0:
                    base_dir = _resolve_relative_dir(p, node.level)
                    if base_dir is None:
                        key = f"{p} -> {'.' * node.level}{node.module or ''}"
                        if key not in seen:
                            seen.add(key)
                            unresolved.append(key)
                        continue
                    mod_parts = node.module.replace(".", "/") if node.module else ""
                    target = f"{base_dir}/{mod_parts}".strip("/") if mod_parts else base_dir
                    exists, is_mod = _rel_module_exists(target)
                    if not exists:
                        key = f"{p} -> {'.' * node.level}{node.module or ''}"
                        if key not in seen:
                            seen.add(key)
                            unresolved.append(key)
                    elif not is_mod:
                        # Namespace/dir import without __init__.py -> verify each alias submodule
                        for alias in node.names:
                            if alias.name == "*":
                                continue
                            sub = f"{target}/{alias.name}".strip("/")
                            sub_ok, _ = _rel_module_exists(sub)
                            if not sub_ok:
                                key = f"{p} -> {'.' * node.level}{(node.module + '.') if node.module else ''}{alias.name}"
                                if key not in seen:
                                    seen.add(key)
                                    unresolved.append(key)
                elif node.module:
                    top = node.module.split(".", 1)[0]
                    if svc_root and top == svc_root:
                        stripped = node.module[len(svc_root) + 1:] if "." in node.module else ""
                        hint = f" (import relative to '{svc_root}/', e.g. '{stripped}')" if stripped else f" (import relative to '{svc_root}/')"
                        key = f"{p} -> {node.module}{hint}"
                        if key not in seen:
                            seen.add(key)
                            unresolved.append(key)
                        continue
                    if top not in local_roots:
                        continue
                    mod_path = node.module.replace(".", "/")
                    exists, is_mod = _module_exists(mod_path, preferred_root=pref_root)
                    if not exists:
                        key = f"{p} -> {node.module}"
                        if key not in seen:
                            seen.add(key)
                            unresolved.append(key)
                    elif not is_mod:
                        # Implicit namespace dir (e.g. `from app.routers import auth, orders`)
                        for alias in node.names:
                            if alias.name == "*":
                                continue
                            sub_ok, _ = _module_exists(f"{mod_path}/{alias.name}", preferred_root=pref_root)
                            if not sub_ok:
                                key = f"{p} -> {node.module}.{alias.name}"
                                if key not in seen:
                                    seen.add(key)
                                    unresolved.append(key)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if not alias.name:
                        continue
                    top = alias.name.split(".", 1)[0]
                    if svc_root and top == svc_root:
                        stripped = alias.name[len(svc_root) + 1:] if "." in alias.name else ""
                        hint = f" (import relative to '{svc_root}/', e.g. '{stripped}')" if stripped else f" (import relative to '{svc_root}/')"
                        key = f"{p} -> {alias.name}{hint}"
                        if key not in seen:
                            seen.add(key)
                            unresolved.append(key)
                        continue
                    if top not in local_roots:
                        continue
                    mod_path = alias.name.replace(".", "/")
                    exists, _ = _module_exists(mod_path, preferred_root=pref_root)
                    if not exists:
                        key = f"{p} -> {alias.name}"
                        if key not in seen:
                            seen.add(key)
                            unresolved.append(key)
    return unresolved


@dataclass
class ProjectProfile:
    project_name: str
    architecture: str  # fullstack | frontend | backend | ai_ml | library_or_script | multi_service
    languages: list[str] = field(default_factory=list)
    frontend_frameworks: list[str] = field(default_factory=list)
    backend_frameworks: list[str] = field(default_factory=list)
    build_systems: list[str] = field(default_factory=list)
    package_managers: list[str] = field(default_factory=list)
    databases: list[str] = field(default_factory=list)
    test_frameworks: list[str] = field(default_factory=list)
    runtimes_required: list[str] = field(default_factory=list)
    config_files: list[str] = field(default_factory=list)
    has_dockerfile: bool = False
    is_ai_ml: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "architecture": self.architecture,
            "languages": self.languages,
            "frontend_frameworks": self.frontend_frameworks,
            "backend_frameworks": self.backend_frameworks,
            "build_systems": self.build_systems,
            "package_managers": self.package_managers,
            "databases": self.databases,
            "test_frameworks": self.test_frameworks,
            "runtimes_required": self.runtimes_required,
            "config_files": self.config_files,
            "has_dockerfile": self.has_dockerfile,
            "is_ai_ml": self.is_ai_ml,
        }


@dataclass
class SandboxStage:
    stage: str  # dependencies | build | tests | runtime
    adapter: str
    label: str
    config: SandboxConfig
    stack: Optional[str] = None
    startup_category: Optional[str] = None
    relevant_files: tuple[str, ...] = ()
    probe_paths: tuple[str, ...] = ()


def detect_project_profile(files: dict[str, str], project_name: str = "generated-project") -> ProjectProfile:
    """Dynamically inspects project files & configs to detect stack without hardcoded project names."""
    paths = list(files.keys())
    low_paths = [p.lower() for p in paths]
    names = {Path(p).name.lower(): p for p in paths}
    all_text = "\n".join(files.values()).lower()

    languages: set[str] = set()
    fe_fw: set[str] = set()
    be_fw: set[str] = set()
    build_sys: set[str] = set()
    pkg_mgrs: set[str] = set()
    dbs: set[str] = set()
    tests: set[str] = set()
    runtimes: set[str] = set()
    configs: list[str] = []

    config_names = {
        "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock",
        "requirements.txt", "pyproject.toml", "setup.py", "pipfile",
        "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
        "composer.json", "artisan", "cargo.toml", "go.mod", "gemfile", "pubspec.yaml",
        "angular.json", "vue.config.js", "vite.config.js", "vite.config.ts",
        "dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
        "cmakelists.txt", "makefile", "tsconfig.json",
    }
    for p in paths:
        fn = Path(p).name.lower()
        if fn in config_names or fn.endswith((".csproj", ".sln")):
            configs.append(p)

    # Languages by file extension
    ext_lang = {
        ".py": "python", ".ipynb": "python", ".js": "javascript", ".mjs": "javascript", ".jsx": "javascript",
        ".ts": "typescript", ".tsx": "typescript", ".java": "java", ".kt": "kotlin",
        ".go": "go", ".rs": "rust", ".php": "php", ".rb": "ruby", ".dart": "dart",
        ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cs": "csharp", ".sql": "sql",
    }
    for lp in low_paths:
        ext = Path(lp).suffix
        if ext in ext_lang:
            languages.add(ext_lang[ext])

    # Python ecosystems
    if any(n in names for n in ("requirements.txt", "pyproject.toml", "setup.py", "pipfile")) or "python" in languages:
        runtimes.add("python3")
        build_sys.add("python")
        if "uv.lock" in names or "tool.uv" in all_text:
            pkg_mgrs.add("uv")
        elif "pyproject.toml" in names and "poetry" in all_text:
            pkg_mgrs.add("poetry")
        else:
            pkg_mgrs.add("pip")
        if "fastapi" in all_text:
            be_fw.add("fastapi")
        if "flask" in all_text:
            be_fw.add("flask")
        if "django" in all_text:
            be_fw.add("django")
        if "pytest" in all_text:
            tests.add("pytest")
        elif "unittest" in all_text:
            tests.add("unittest")

    # JavaScript / TypeScript ecosystems
    for p in paths:
        if Path(p).name.lower() == "package.json":
            runtimes.add("node")
            if any(Path(x).name.lower() == "pnpm-lock.yaml" for x in paths):
                pkg_mgrs.add("pnpm")
                build_sys.add("pnpm")
            elif any(Path(x).name.lower() == "yarn.lock" for x in paths):
                pkg_mgrs.add("yarn")
                build_sys.add("yarn")
            elif any(Path(x).name.lower() in ("bun.lockb", "bun.lock") for x in paths):
                pkg_mgrs.add("bun")
                build_sys.add("bun")
            else:
                pkg_mgrs.add("npm")
                build_sys.add("npm")
            try:
                pkg = json.loads(files[p])
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                dep_low = {k.lower() for k in deps.keys()}
                if "react" in dep_low:
                    fe_fw.add("react")
                if "vite" in dep_low:
                    fe_fw.add("vite")
                if "next" in dep_low:
                    fe_fw.add("nextjs")
                if "vue" in dep_low:
                    fe_fw.add("vue")
                if "@angular/core" in dep_low:
                    fe_fw.add("angular")
                if "svelte" in dep_low:
                    fe_fw.add("svelte")
                if "express" in dep_low:
                    be_fw.add("express")
                if "@nestjs/core" in dep_low:
                    be_fw.add("nestjs")
                if "jest" in dep_low:
                    tests.add("jest")
                if "vitest" in dep_low:
                    tests.add("vitest")
                if "mocha" in dep_low:
                    tests.add("mocha")
            except Exception:
                pass
    if "angular.json" in names:
        fe_fw.add("angular")
    if "vue.config.js" in names:
        fe_fw.add("vue")
    if "tsconfig.json" in names:
        languages.add("typescript")

    # Infer React / Vite / Express even when package.json is missing
    if any(Path(lp).suffix in (".jsx", ".tsx") for lp in low_paths):
        fe_fw.add("react")
        runtimes.add("node")
    for p, content in files.items():
        if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            continue
        if _REACT_IMPORT_RE.search(content or ""):
            fe_fw.add("react")
            runtimes.add("node")
        if "import.meta.env" in (content or ""):
            fe_fw.add("vite")
            runtimes.add("node")
        if _EXPRESS_IMPORT_RE.search(content or ""):
            be_fw.add("express")
            runtimes.add("node")
    if "vite.config.js" in names or "vite.config.ts" in names:
        fe_fw.add("vite")
        runtimes.add("node")

    # Java / Android ecosystems
    if "pom.xml" in names:
        languages.add("java")
        runtimes.add("java17")
        build_sys.add("maven")
        pkg_mgrs.add("maven")
        if "spring-boot" in all_text or "springframework.boot" in all_text:
            be_fw.add("spring-boot")
        if "junit" in all_text or "spring-boot-starter-test" in all_text:
            tests.add("junit")
    if "build.gradle" in names or "build.gradle.kts" in names:
        if "com.android.application" in all_text or "android {" in all_text:
            runtimes.add("android")
            be_fw.add("android")
        else:
            languages.add("java")
            runtimes.add("java17")
        build_sys.add("gradle")
        pkg_mgrs.add("gradle")
        if "spring-boot" in all_text or "springframework.boot" in all_text:
            be_fw.add("spring-boot")
        if "junit" in all_text:
            tests.add("junit")

    # Go, Rust, PHP, Ruby, .NET, Flutter, C/C++
    if "go.mod" in names or "go" in languages:
        languages.add("go")
        runtimes.add("go")
        build_sys.add("go-modules")
        pkg_mgrs.add("go")
        if "gin-gonic/gin" in all_text:
            be_fw.add("gin")
        if any(lp.endswith("_test.go") for lp in low_paths):
            tests.add("go-test")
    if "cargo.toml" in names or "rust" in languages:
        languages.add("rust")
        runtimes.add("rust")
        build_sys.add("cargo")
        pkg_mgrs.add("cargo")
        tests.add("cargo-test")
    if "composer.json" in names or "php" in languages:
        languages.add("php")
        runtimes.add("php")
        build_sys.add("composer")
        pkg_mgrs.add("composer")
        if "laravel" in all_text or "artisan" in names:
            be_fw.add("laravel")
        if "phpunit" in all_text:
            tests.add("phpunit")
    if "gemfile" in names or "ruby" in languages:
        languages.add("ruby")
        runtimes.add("ruby")
        build_sys.add("bundler")
        pkg_mgrs.add("bundler")
        if "rails" in all_text:
            be_fw.add("rails")
        if "rspec" in all_text:
            tests.add("rspec")
    if any(n.endswith((".csproj", ".sln")) for n in names) or "csharp" in languages:
        languages.add("csharp")
        runtimes.add("dotnet")
        build_sys.add("dotnet")
        pkg_mgrs.add("nuget")
        if "xunit" in all_text:
            tests.add("xunit")
        elif "nunit" in all_text:
            tests.add("nunit")
    if "pubspec.yaml" in names or "dart" in languages:
        languages.add("dart")
        runtimes.add("flutter")
        build_sys.add("flutter")
        pkg_mgrs.add("pub")
        if "flutter" in all_text:
            fe_fw.add("flutter")
    if "cmakelists.txt" in names:
        build_sys.add("cmake")
    if "makefile" in names:
        build_sys.add("make")
    if "c" in languages or "cpp" in languages:
        runtimes.add("gcc")

    # Databases
    for db_name, marker in [
        ("postgresql", r"\bpostgres(?:ql)?\b|psycopg"),
        ("mysql", r"\bmysql\b|pymysql"),
        ("sqlite", r"\bsqlite3?\b"),
        ("mongodb", r"\bmongo(?:db)?\b|mongoose|pymongo"),
        ("redis", r"\bredis\b"),
        ("h2", r"\bh2database\b|jdbc:h2"),
    ]:
        if re.search(marker, all_text, re.IGNORECASE):
            dbs.add(db_name)

    is_ai_ml = bool(_AI_ML_PATTERN.search(all_text)) or any(lp.endswith(".ipynb") for lp in low_paths)
    has_dockerfile = any(Path(p).name.lower() == "dockerfile" for p in paths)

    if fe_fw and be_fw:
        arch = "fullstack"
    elif is_ai_ml and "python" in languages and not fe_fw:
        arch = "ai_ml"
    elif be_fw:
        arch = "backend"
    elif fe_fw:
        arch = "frontend"
    elif has_dockerfile and len(configs) >= 2:
        arch = "multi_service"
    else:
        arch = "library_or_script"

    return ProjectProfile(
        project_name=project_name,
        architecture=arch,
        languages=sorted(languages),
        frontend_frameworks=sorted(fe_fw),
        backend_frameworks=sorted(be_fw),
        build_systems=sorted(build_sys),
        package_managers=sorted(pkg_mgrs),
        databases=sorted(dbs),
        test_frameworks=sorted(tests),
        runtimes_required=sorted(runtimes),
        config_files=sorted(configs),
        has_dockerfile=has_dockerfile,
        is_ai_ml=is_ai_ml,
    )


_REACT_NS_USAGE_RE = re.compile(
    r"\bReact\.(?:lazy|memo|Fragment|createContext|forwardRef|useState|useEffect|useRef|useMemo|useCallback|StrictMode|Suspense|cloneElement|createElement)\b"
)
_REACT_NS_IMPORT_RE = re.compile(
    r"""\bimport\s+(?:React\b|\*\s+as\s+React\b)""",
)
_JS_NAMED_IMPORT_RE = re.compile(
    r"""\bimport\s+(?:[A-Za-z_$][\w$]*\s*,\s*)?\{([^}]+)\}\s+from\s+["'](\.[^"']+)["']"""
)
_JAVA_STD_METHODS = frozenset({
    "toString", "equals", "hashCode", "getClass", "notify", "notifyAll", "wait", "clone",
})
_JPA_REPO_METHODS = frozenset({
    "findAll", "findById", "getById", "getReferenceById", "getOne", "save", "saveAll",
    "saveAndFlush", "saveAllAndFlush", "delete", "deleteById", "deleteAll", "deleteAllById",
    "deleteAllInBatch", "deleteInBatch", "existsById", "count", "flush", "findOne",
})


def _resolve_relative_js_path(source_path: str, imp: str, all_files: set[str]) -> Optional[str]:
    from app.agent.project_builder import resolve_relative_js_module

    return resolve_relative_js_module(source_path, imp, all_files)


def _extract_js_named_exports(content: str) -> tuple[set[str], bool]:
    """Returns (named_exports, has_star_reexport)."""
    text = content or ""
    has_star = bool(re.search(r"\bexport\s+\*\s+from\b", text))
    exports: set[str] = set()
    for m in re.findall(r"\bexport\s+(?:async\s+)?(?:function\*?|class|const|let|var)\s+([A-Za-z_$][\w$]*)", text):
        exports.add(m)
    for blk in re.findall(r"\bexport\s*\{([^}]+)\}", text):
        for part in blk.split(","):
            item = part.strip()
            if not item:
                continue
            if re.search(r"\bas\s+", item):
                alias = re.split(r"\s+as\s+", item, maxsplit=1)[1].strip()
                if alias:
                    exports.add(alias)
            else:
                exports.add(item)
    return exports, has_star


_JS_DEFAULT_IMPORT_RE = re.compile(
    r"""\bimport\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\})?\s+from\s+["'](\.[^"']+)["']"""
)
_JS_OBJECT_PROTO_METHODS = frozenset({
    "toString", "valueOf", "hasOwnProperty", "isPrototypeOf",
    "propertyIsEnumerable", "toLocaleString", "constructor",
    "call", "apply", "bind",
})
_ASSET_IMPORT_RE = re.compile(r"\.(?:css|scss|less|json|svg|png|jpe?g|webp)$", re.IGNORECASE)


def _extract_js_default_export_name(content: str) -> Optional[str]:
    text = content or ""
    m = re.search(
        r"\bexport\s+default\s+(?:async\s+)?(?:function\*?|class)\s+([A-Za-z_$][\w$]*)",
        text,
    ) or re.search(
        r"\bexport\s+default\s+([A-Za-z_$][\w$]*)\s*(?:;|$)",
        text,
        re.MULTILINE,
    )
    if not m:
        return None
    name = m.group(1)
    return None if name in ("function", "class", "async", "new") else name


def _parse_js_object_literal_keys(body_text: str) -> tuple[set[str], bool]:
    """Extracts top-level keys of a JS object literal and detects top-level spread syntax."""
    keys: set[str] = set()
    has_spread = False
    depth = 0
    in_str: Optional[str] = None
    i = 0
    n = len(body_text)
    at_entry_start = True
    while i < n:
        ch = body_text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and i + 1 < n and body_text[i + 1] == "/":
            nl = body_text.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and body_text[i + 1] == "*":
            end_c = body_text.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            at_entry_start = False
            i += 1
            continue
        if ch in ("{", "(", "["):
            depth += 1
            at_entry_start = False
            i += 1
            continue
        if ch in ("}", ")", "]"):
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            if ch == ",":
                at_entry_start = True
                i += 1
                continue
            if ch.isspace():
                i += 1
                continue
            if at_entry_start:
                if body_text.startswith("...", i):
                    has_spread = True
                    at_entry_start = False
                    i += 3
                    continue
                m_key = re.match(
                    r"(?:async\s+)?([A-Za-z_$][\w$]*)\s*(?::|\(|,|$)",
                    body_text[i:],
                )
                if m_key:
                    keys.add(m_key.group(1))
                    at_entry_start = False
                    i += m_key.end() - (1 if body_text[i + m_key.end() - 1 : i + m_key.end()] == "," else 0)
                    continue
                at_entry_start = False
        i += 1
    return keys, has_spread


def _extract_js_exported_object_methods(content: str) -> dict[str, tuple[set[str], bool]]:
    """Returns {export_name: (keys, has_spread)} for exported object literals ('__default__' for default)."""
    text = content or ""
    result: dict[str, tuple[set[str], bool]] = {}

    def _slice_braced(open_end: int) -> str:
        depth = 1
        idx = open_end
        limit = min(len(text), open_end + 8000)
        in_s: Optional[str] = None
        while idx < limit and depth > 0:
            ch = text[idx]
            if in_s:
                if ch == "\\":
                    idx += 2
                    continue
                if ch == in_s:
                    in_s = None
                idx += 1
                continue
            if ch in ("'", '"', "`"):
                in_s = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            idx += 1
        return text[open_end : idx - 1] if depth == 0 else ""

    for om in re.finditer(r"\bexport\s+const\s+([A-Za-z_$][\w$]*)\s*=\s*\{", text):
        body = _slice_braced(om.end())
        if body:
            result[om.group(1)] = _parse_js_object_literal_keys(body)
    def_m = re.search(r"\bexport\s+default\s*\{", text)
    if def_m:
        body = _slice_braced(def_m.end())
        if body:
            result["__default__"] = _parse_js_object_literal_keys(body)
    return result


def _find_js_service_contract_issues(files: dict[str, str]) -> list[str]:
    """Detects default-vs-named export collisions and missing methods on imported JS service objects."""
    file_set = set(files.keys())
    issues: list[str] = []
    seen: set[str] = set()
    export_cache: dict[str, tuple[set[str], bool, Optional[str], dict[str, tuple[set[str], bool]]]] = {}

    def _meta(target: str) -> tuple[set[str], bool, Optional[str], dict[str, tuple[set[str], bool]]]:
        if target not in export_cache:
            txt = files.get(target, "")
            named, has_star = _extract_js_named_exports(txt)
            def_name = _extract_js_default_export_name(txt)
            obj_map = _extract_js_exported_object_methods(txt)
            export_cache[target] = (named, has_star, def_name, obj_map)
        return export_cache[target]

    def _add(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            issues.append(msg)

    for path, content in sorted(files.items()):
        if Path(path).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
            continue
        src = content or ""
        bindings: list[tuple[str, str, str, str]] = []  # (local, orig_or_default, rel_spec, target)

        for local_name, rel_spec in _JS_DEFAULT_IMPORT_RE.findall(src):
            if _ASSET_IMPORT_RE.search(rel_spec):
                continue
            target = _resolve_relative_js_path(path, rel_spec, file_set)
            if not target or Path(target).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
                continue
            named, has_star, def_name, obj_map = _meta(target)
            if (
                not has_star
                and def_name
                and local_name != def_name
                and local_name in named
            ):
                _add(
                    f"{path}: default import '{local_name}' gets '{def_name}', "
                    f"not named export '{local_name}' from {target} "
                    f"(use `import {{ {local_name} }} from '{rel_spec}'`)"
                )
                if local_name in obj_map:
                    bindings.append((local_name, local_name, rel_spec, target))
            elif "__default__" in obj_map:
                bindings.append((local_name, "__default__", rel_spec, target))

        for raw_names, rel_spec in _JS_NAMED_IMPORT_RE.findall(src):
            if _ASSET_IMPORT_RE.search(rel_spec):
                continue
            target = _resolve_relative_js_path(path, rel_spec, file_set)
            if not target or Path(target).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
                continue
            _, _, _, obj_map = _meta(target)
            for raw_item in raw_names.split(","):
                item = re.sub(r"^\s*type\s+", "", raw_item.strip())
                if not item or item == "default":
                    continue
                parts = re.split(r"\s+as\s+", item, maxsplit=1)
                orig = parts[0].strip()
                local = (parts[1] if len(parts) == 2 else orig).strip()
                if orig in obj_map and local:
                    bindings.append((local, orig, rel_spec, target))

        for local_name, orig_name, _rel_spec, target in bindings:
            _, _, _, obj_map = _meta(target)
            methods, has_spread = obj_map.get(orig_name, (set(), True))
            if has_spread or not methods:
                continue
            for m_call in re.findall(rf"(?<!\.)\b{re.escape(local_name)}\.([A-Za-z_$][\w$]*)\s*\(", src):
                if m_call in methods or m_call in _JS_OBJECT_PROTO_METHODS:
                    continue
                display_orig = "default export" if orig_name == "__default__" else f"'{orig_name}'"
                _add(
                    f"{path}: '{local_name}.{m_call}()' is not defined on {display_orig} exported by {target}"
                )
    return issues


def _find_missing_js_named_exports(files: dict[str, str]) -> list[str]:
    file_set = set(files.keys())
    issues: list[str] = []
    seen: set[str] = set()
    for path, content in sorted(files.items()):
        if Path(path).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
            continue
        for raw_names, rel_spec in _JS_NAMED_IMPORT_RE.findall(content or ""):
            if re.search(r"\.(?:css|scss|less|json|svg|png|jpe?g|webp)$", rel_spec, re.IGNORECASE):
                continue
            target = _resolve_relative_js_path(path, rel_spec, file_set)
            if not target or Path(target).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
                continue
            exports, has_star = _extract_js_named_exports(files.get(target, ""))
            if has_star:
                continue
            for raw_item in raw_names.split(","):
                item = re.sub(r"^\s*type\s+", "", raw_item.strip())
                if not item or item == "default":
                    continue
                orig_name = re.split(r"\s+as\s+", item, maxsplit=1)[0].strip()
                if not orig_name or orig_name in exports:
                    continue
                key = f"{path}: '{orig_name}' is not exported by {target}"
                if key not in seen:
                    seen.add(key)
                    issues.append(key)
    return issues


_JAVA_EXTERNAL_PREFIXES = (
    "java.", "javax.", "jakarta.", "org.springframework.", "org.hibernate.",
    "org.junit.", "org.mockito.", "org.slf4j.", "org.apache.", "org.sqlite.",
    "lombok.", "com.fasterxml.", "com.google.", "io.jsonwebtoken.", "io.swagger.",
    "org.springdoc.", "ch.qos.", "com.mysql.", "org.postgresql.", "org.h2.",
)
_OPTIONAL_METHODS = frozenset({
    "map", "flatMap", "orElse", "orElseThrow", "orElseGet",
    "isPresent", "isEmpty", "ifPresent", "ifPresentOrElse", "filter", "get",
})


def _find_missing_java_local_imports(files: dict[str, str]) -> list[str]:
    """Detects imports referencing local project packages whose target class file is missing."""
    java_files = {p: c for p, c in files.items() if p.endswith(".java")}
    if not java_files:
        return []

    declared_fqns: set[str] = set()
    local_roots: set[str] = set()

    for p, content in java_files.items():
        text = content or ""
        pkg_m = re.search(r"^\s*package\s+([A-Za-z_][\w.]*)\s*;", text, re.MULTILINE)
        pkg = pkg_m.group(1) if pkg_m else ""
        if pkg:
            segs = pkg.split(".")
            if len(segs) >= 2:
                root = f"{segs[0]}.{segs[1]}."
                if not root.startswith(_JAVA_EXTERNAL_PREFIXES):
                    local_roots.add(root)
            else:
                local_roots.add(f"{pkg}.")
        for cls_name in re.findall(
            r"\b(?:public\s+|final\s+|abstract\s+)*(?:class|interface|enum|record)\s+([A-Za-z_]\w*)",
            text,
        ):
            if pkg:
                declared_fqns.add(f"{pkg}.{cls_name}")
            else:
                declared_fqns.add(cls_name)

    if not local_roots:
        return []

    missing: list[str] = []
    seen: set[str] = set()
    for p, content in sorted(java_files.items()):
        text = content or ""
        for imp in re.findall(r"^\s*import\s+(?!static\s+)([A-Za-z_][\w.*]*)\s*;", text, re.MULTILINE):
            if imp.endswith(".*") or imp.startswith(_JAVA_EXTERNAL_PREFIXES):
                continue
            if not any(imp.startswith(root) for root in local_roots):
                continue
            if imp not in declared_fqns:
                key = f"{p}: missing local import {imp}"
                if key not in seen:
                    seen.add(key)
                    missing.append(key)
    return missing


def _find_java_optional_mismatches(files: dict[str, str]) -> list[str]:
    """Detects calling Optional methods (e.g. .map/.orElse) on local methods returning non-Optional types."""
    java_files = {p: c for p, c in files.items() if p.endswith(".java") and "/test/" not in f"/{p.lower()}"}
    if not java_files:
        return []

    method_returns: dict[str, dict[str, set[str]]] = {}
    for p, content in java_files.items():
        text = content or ""
        type_m = re.search(r"\b(?:public\s+)?(?:class|interface|record)\s+([A-Za-z_]\w*)", text)
        if not type_m:
            continue
        cls_name = type_m.group(1)
        ret_map: dict[str, set[str]] = {}
        for ret_type, m_name in re.findall(
            r"(?:^|\n)\s*(?:(?:public|protected|private|static|default|abstract|final)\s+)+"
            r"([A-Za-z0-9_<>,\[\]\.?]+)\s+([a-zA-Z_]\w*)\s*\([^;{]*\)\s*(?:throws\s+[^{;]+)?(?:\{|;)",
            text,
        ):
            if m_name in ("if", "for", "while", "switch", "catch", "return", "new", cls_name):
                continue
            ret_map.setdefault(m_name, set()).add(ret_type.strip())
        if ret_map:
            method_returns[cls_name] = ret_map

    if not method_returns:
        return []

    mismatches: list[str] = []
    seen: set[str] = set()
    opt_names = "|".join(sorted(_OPTIONAL_METHODS))
    call_re = re.compile(rf"\b([a-z_]\w*)\.([a-z_]\w*)\s*\(")

    for p, content in sorted(java_files.items()):
        text = content or ""
        var_types: dict[str, str] = {}
        for tname in method_returns:
            for vname in re.findall(rf"\b{re.escape(tname)}\s+([a-z_]\w*)\s*(?:[=;,)\]])", text):
                var_types.setdefault(vname, tname)

        for m in call_re.finditer(text):
            vname, m_name = m.group(1), m.group(2)
            tname = var_types.get(vname)
            if not tname:
                continue
            rets = method_returns.get(tname, {}).get(m_name)
            if not rets:
                continue
            # Only flag when ALL known overloads clearly return a non-Optional type
            if any("Optional" in r for r in rets):
                continue
            # Walk balanced parentheses to locate any immediately chained method call
            idx = m.end() - 1  # position of '('
            depth = 0
            while idx < len(text):
                ch = text[idx]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        idx += 1
                        break
                idx += 1
            after = text[idx : idx + 64]
            chain_m = re.match(rf"\s*\.\s*({opt_names})\s*\(", after)
            if not chain_m:
                continue
            chained = chain_m.group(1)
            ret_desc = "/".join(sorted(rets))
            # Avoid false positives for Stream/List `.get(0)` or `.filter(` on collections
            if chained in ("get", "filter") and any(c in ret_desc for c in ("List", "Set", "Map", "Collection", "Stream")):
                continue
            key = f"{p}: {tname}.{m_name}(...) returns '{ret_desc}' (not Optional), cannot call .{chained}(...)"
            if key not in seen:
                seen.add(key)
                mismatches.append(key)
    return mismatches


def _find_spring_cors_issues(files: dict[str, str]) -> list[str]:
    """Checks for a valid global Spring CORS config, or @CrossOrigin on every @RestController."""
    java_files = {p: c for p, c in files.items() if p.endswith(".java") and "/test/" not in f"/{p.lower()}"}
    if not java_files:
        return []
    # Valid global CORS configuration patterns
    has_global = any(
        re.search(
            r"\baddCorsMappings\s*\(|\bCorsConfigurationSource\b|\bCorsFilter\b|\bregisterCorsConfiguration\s*\(",
            c or "",
        )
        for c in java_files.values()
    )
    if has_global:
        return []
    missing_ctrl: list[str] = []
    for p, content in sorted(java_files.items()):
        if "@RestController" in (content or "") and "@CrossOrigin" not in (content or ""):
            missing_ctrl.append(f"{p} missing @CrossOrigin (no global CORS config found)")
    return missing_ctrl


def _find_java_cross_file_mismatches(files: dict[str, str]) -> list[str]:
    """Statically detects missing methods/getters/setters called on local project Java classes."""
    java_files = {p: c for p, c in files.items() if p.endswith(".java") and "/test/" not in f"/{p.lower()}"}
    if not java_files:
        return []

    class_methods: dict[str, set[str]] = {}
    is_jpa_repo: dict[str, bool] = {}

    for p, content in java_files.items():
        text = content or ""
        type_m = re.search(r"\b(?:public\s+)?(?:class|interface|record)\s+([A-Za-z_]\w*)", text)
        if not type_m:
            continue
        cls_name = type_m.group(1)
        methods = set(
            m for m in re.findall(
                r"(?:^|\n)\s*(?:(?:public|protected|private|static|default|abstract|final)\s+)*"
                r"(?:<[^>]+>\s+)?[A-Za-z0-9_<>,\[\]\.?]+\s+([a-zA-Z_]\w*)\s*\([^;{]*\)\s*(?:throws\s+[^{;]+)?(?:\{|;)",
                text,
            )
            if m not in ("if", "for", "while", "switch", "catch", "return", "new", cls_name)
        )
        # Skip Lombok-generated classes where getters/setters are synthesized at compile time
        if re.search(r"@(?:Data|Getter|Setter|Builder|Value)\b", text):
            class_methods[cls_name] = set()
            is_jpa_repo[cls_name] = False
            continue
        # Record components implicitly expose accessor methods
        if re.search(rf"\brecord\s+{re.escape(cls_name)}\s*\(([^)]*)\)", text):
            rm = re.search(rf"\brecord\s+{re.escape(cls_name)}\s*\(([^)]*)\)", text)
            for part in (rm.group(1) if rm else "").split(","):
                toks = part.strip().split()
                if toks:
                    methods.add(toks[-1])
        class_methods[cls_name] = methods
        is_jpa_repo[cls_name] = bool(re.search(r"\bextends\s+(?:JpaRepository|CrudRepository|PagingAndSortingRepository)\b", text))

    # Only validate types where we have concrete class bodies (exclude Lombok-skipped empty sets)
    checked_types = {k for k, v in class_methods.items() if v or is_jpa_repo.get(k)}
    if not checked_types:
        return []

    mismatches: list[str] = []
    seen: set[str] = set()
    for p, content in sorted(java_files.items()):
        text = content or ""
        # Collect variable -> local project type mappings (fields, params, local declarations)
        var_types: dict[str, str] = {}
        for tname in checked_types:
            for vname in re.findall(
                rf"\b{re.escape(tname)}\s+([a-z_]\w*)\s*(?:[=;,)\]])",
                text,
            ):
                var_types.setdefault(vname, tname)

        for vname, tname in var_types.items():
            for called in re.findall(rf"\b{re.escape(vname)}\.([a-z_]\w*)\s*\(", text):
                if called in _JAVA_STD_METHODS:
                    continue
                if called in class_methods[tname]:
                    continue
                if is_jpa_repo.get(tname):
                    if called in _JPA_REPO_METHODS or re.match(r"^(?:find|get|read|count|exists|delete)By[A-Z]", called):
                        continue
                key = f"{p}: {tname}.{called}(...) does not exist"
                if key not in seen:
                    seen.add(key)
                    mismatches.append(key)
    return mismatches


def _resolve_relative_js_import(source_path: str, imp: str, all_files: set[str]) -> bool:
    return _resolve_relative_js_path(source_path, imp, all_files) is not None


_JS_DEFAULT_IMPORT_LINE_RE = re.compile(
    r"""^\s*import\s+(?!type\s+)([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\})?\s+from\s+["'](\.[^"']+)["']""",
    re.MULTILINE,
)
_REACT_ALLOWED_HTML_PROPS = frozenset({
    "key", "ref", "children", "className", "style", "id",
    "onClick", "onChange", "onSubmit", "onBlur", "onFocus",
    "onKeyDown", "onKeyUp", "onMouseEnter", "onMouseLeave",
    "role", "tabIndex", "title", "disabled", "hidden", "autoFocus", "slot",
})


def _find_missing_js_default_exports(files: dict[str, str]) -> list[str]:
    """Detects `import Foo from './rel'` when the target module has named exports but no default export."""
    file_set = set(files.keys())
    issues: list[str] = []
    seen: set[str] = set()
    meta_cache: dict[str, tuple[bool, set[str]]] = {}

    def _has_default_and_named(target: str) -> tuple[bool, set[str]]:
        if target not in meta_cache:
            txt = files.get(target, "")
            named, has_star = _extract_js_named_exports(txt)
            has_default = bool(
                has_star
                or re.search(r"\bexport\s+default\b", txt)
                or re.search(r"\bexport\s*\{[^}]*\bas\s+default\b", txt)
                or re.search(r"\bmodule\.exports\b|\bexports\.", txt)
            )
            meta_cache[target] = (has_default, named)
        return meta_cache[target]

    for path, content in sorted(files.items()):
        if Path(path).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
            continue
        for local_name, rel_spec in _JS_DEFAULT_IMPORT_LINE_RE.findall(content or ""):
            if _ASSET_IMPORT_RE.search(rel_spec):
                continue
            target = _resolve_relative_js_path(path, rel_spec, file_set)
            if not target or Path(target).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
                continue
            has_default, named = _has_default_and_named(target)
            if has_default or not named:
                continue
            hint = f" (available named exports: {', '.join(sorted(named)[:5])})"
            msg = f"{path}: default import '{local_name}' from {target} has no default export{hint}"
            if msg not in seen:
                seen.add(msg)
                issues.append(msg)
    return issues


def _extract_destructured_react_props(param_body: str) -> Optional[set[str]]:
    """Parses `{ a, b = 1, c: localC }` from a React component param list; returns None if `...rest` is present."""
    if "..." in param_body:
        return None
    props: set[str] = set()
    depth = 0
    buf: list[str] = []
    parts: list[str] = []
    for ch in param_body:
        if ch in ("{", "(", "["):
            depth += 1
            buf.append(ch)
        elif ch in ("}", ")", "]"):
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    for raw in parts:
        token = raw.strip()
        if not token:
            continue
        m = re.match(r"^([A-Za-z_$][\w$]*)\s*(?:=|:|$)", token)
        if not m:
            return None
        props.add(m.group(1))
    return props if props else None


def _extract_react_component_prop_map(files: dict[str, str]) -> dict[str, dict[str, set[str]]]:
    """Returns {file_path: {ComponentName: {allowed_prop_names}}} for conservative destructured components."""
    from app.agent.project_builder import _slice_balanced_braces

    result: dict[str, dict[str, set[str]]] = {}
    sig_patterns = (
        re.compile(r"\b(?:export\s+(?:default\s+)?)?function\s+([A-Z][A-Za-z0-9_]*)\s*\(\s*\{"),
        re.compile(r"\b(?:export\s+)?(?:const|let)\s+([A-Z][A-Za-z0-9_]*)\s*(?::[^=]+)?=\s*(?:async\s*)?\(\s*\{"),
    )
    for path, content in sorted(files.items()):
        if Path(path).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx"):
            continue
        text = content or ""
        comp_map: dict[str, set[str]] = {}
        for pat in sig_patterns:
            for m in pat.finditer(text):
                comp_name = m.group(1)
                prefix = text[max(0, m.start() - 20) : m.start()]
                if "forwardRef" in prefix:
                    continue
                body = _slice_balanced_braces(text, m.end(), limit=2000)
                if not body:
                    continue
                props = _extract_destructured_react_props(body)
                if props is not None:
                    comp_map[comp_name] = props
        if comp_map:
            result[path] = comp_map
    return result


def _extract_jsx_tag_attrs(text: str, open_end: int) -> Optional[list[str]]:
    """Extracts explicit attribute names from a JSX opening tag; returns None if `{...spread}` is used."""
    attrs: list[str] = []
    i = open_end
    n = min(len(text), open_end + 1500)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            return None
        if text[i] == ">":
            return attrs
        if text[i] == "/" and i + 1 < n and text[i + 1] == ">":
            return attrs
        if text[i] == "{":
            depth = 1
            j = i + 1
            in_s: Optional[str] = None
            while j < n and depth > 0:
                c = text[j]
                if in_s:
                    if c == "\\":
                        j += 2
                        continue
                    if c == in_s:
                        in_s = None
                elif c in ("'", '"', "`"):
                    in_s = c
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                j += 1
            chunk = text[i + 1 : j - 1].strip()
            if chunk.startswith("..."):
                return None
            i = j
            continue
        m_attr = re.match(r"([A-Za-z_][\w:-]*)", text[i:])
        if not m_attr:
            return None
        attr_name = m_attr.group(1)
        attrs.append(attr_name)
        i += m_attr.end()
        while i < n and text[i].isspace():
            i += 1
        if i < n and text[i] == "=":
            i += 1
            while i < n and text[i].isspace():
                i += 1
            if i >= n:
                return None
            if text[i] in ("'", '"'):
                q = text[i]
                i += 1
                while i < n and text[i] != q:
                    i += 2 if text[i] == "\\" else 1
                i += 1
            elif text[i] == "{":
                depth = 1
                i += 1
                in_s = None
                while i < n and depth > 0:
                    c = text[i]
                    if in_s:
                        if c == "\\":
                            i += 2
                            continue
                        if c == in_s:
                            in_s = None
                    elif c in ("'", '"', "`"):
                        in_s = c
                    elif c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                    i += 1
    return None


def _find_react_component_prop_mismatches(files: dict[str, str]) -> list[str]:
    """Conservatively detects unknown JSX props passed to local React components without `...rest`."""
    file_set = set(files.keys())
    comp_defs = _extract_react_component_prop_map(files)
    if not comp_defs:
        return []
    issues: list[str] = []
    seen: set[str] = set()
    for path, content in sorted(files.items()):
        if Path(path).suffix.lower() not in (".jsx", ".tsx"):
            continue
        text = content or ""
        bindings: dict[str, tuple[str, set[str]]] = {}
        # Same-file components
        for cname, cprops in comp_defs.get(path, {}).items():
            bindings[cname] = (path, cprops)
        # Default imports
        for local_name, rel_spec in _JS_DEFAULT_IMPORT_LINE_RE.findall(text):
            if not local_name[:1].isupper() or _ASSET_IMPORT_RE.search(rel_spec):
                continue
            target = _resolve_relative_js_path(path, rel_spec, file_set)
            if not target or target not in comp_defs:
                continue
            def_name = _extract_js_default_export_name(files.get(target, ""))
            if def_name and def_name in comp_defs[target]:
                bindings[local_name] = (target, comp_defs[target][def_name])
        # Named imports
        for raw_names, rel_spec in _JS_NAMED_IMPORT_RE.findall(text):
            if _ASSET_IMPORT_RE.search(rel_spec):
                continue
            target = _resolve_relative_js_path(path, rel_spec, file_set)
            if not target or target not in comp_defs:
                continue
            for raw_item in raw_names.split(","):
                item = re.sub(r"^\s*type\s+", "", raw_item.strip())
                if not item or item == "default":
                    continue
                parts = re.split(r"\s+as\s+", item, maxsplit=1)
                orig = parts[0].strip()
                local = (parts[1] if len(parts) == 2 else orig).strip()
                if orig in comp_defs[target] and local[:1].isupper():
                    bindings[local] = (target, comp_defs[target][orig])
        if not bindings:
            continue
        for cname, (target_path, allowed) in sorted(bindings.items()):
            for m in re.finditer(rf"<({re.escape(cname)})(?=\s|/?>)", text):
                attrs = _extract_jsx_tag_attrs(text, m.end())
                if not attrs:
                    continue
                for attr in attrs:
                    if attr in allowed or attr in _REACT_ALLOWED_HTML_PROPS:
                        continue
                    if attr.startswith(("data-", "aria-")):
                        continue
                    msg = (
                        f"{path}: <{cname} {attr}=...> passes unknown prop '{attr}' "
                        f"(expected one of: {', '.join(sorted(allowed))}; defined in {target_path})"
                    )
                    if msg not in seen:
                        seen.add(msg)
                        issues.append(msg)
    return issues


def _find_mongoose_query_field_mismatches(files: dict[str, str]) -> tuple[bool, list[str]]:
    """Returns (has_mongoose_schemas, issues) checking Mongoose query/update filter keys against schema fields."""
    from app.agent.project_builder import _extract_top_level_object_keys, _slice_balanced_braces

    schemas: dict[str, set[str]] = {}
    var_to_fields: dict[str, tuple[str, set[str]]] = {}
    model_re = re.compile(r"\b(?:mongoose\.)?model\s*\(\s*['\"]([A-Za-z_$][\w$]*)['\"]\s*,\s*([A-Za-z_$][\w$]*)")
    schema_re = re.compile(
        r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*new\s+(?:mongoose\.)?Schema\s*\(\s*\{"
    )
    inline_schema_re = re.compile(
        r"\b(?:mongoose\.)?model\s*\(\s*['\"]([A-Za-z_$][\w$]*)['\"]\s*,\s*new\s+(?:mongoose\.)?Schema\s*\(\s*\{"
    )
    js_files = {
        p: c for p, c in files.items()
        if Path(p).suffix.lower() in (".js", ".ts", ".mjs", ".cjs")
    }
    for p, content in sorted(js_files.items()):
        text = content or ""
        if "Schema" not in text:
            continue
        for m in schema_re.finditer(text):
            var_name = m.group(1)
            body = _slice_balanced_braces(text, m.end(), limit=8000)
            if not body:
                continue
            tail = text[m.end() + len(body) : m.end() + len(body) + 260]
            if re.search(r"\bstrict\s*:\s*false\b", tail):
                continue
            fields = _extract_top_level_object_keys(body)
            if not fields:
                continue
            fields |= {"_id", "id", "__v"}
            if re.search(r"\btimestamps\s*:\s*true\b", tail):
                fields |= {"createdAt", "updatedAt"}
            var_to_fields[var_name] = (p, fields)
        for m in model_re.finditer(text):
            m_name, s_var = m.group(1), m.group(2)
            if s_var in var_to_fields:
                schemas[m_name] = set(var_to_fields[s_var][1])
        for m in inline_schema_re.finditer(text):
            m_name = m.group(1)
            body = _slice_balanced_braces(text, m.end(), limit=8000)
            if not body:
                continue
            tail = text[m.end() + len(body) : m.end() + len(body) + 260]
            if re.search(r"\bstrict\s*:\s*false\b", tail):
                continue
            fields = _extract_top_level_object_keys(body)
            if fields:
                fields |= {"_id", "id", "__v"}
                if re.search(r"\btimestamps\s*:\s*true\b", tail):
                    fields |= {"createdAt", "updatedAt"}
                schemas[m_name] = fields
    # Fallback name from filename when model() wasn't matched directly
    for var_name, (p, fields) in var_to_fields.items():
        stem = Path(p).stem
        model_guess = re.sub(r"(?:Model|Schema)$", "", stem)
        if model_guess and model_guess not in schemas and model_guess[:1].isupper():
            schemas[model_guess] = fields

    if not schemas:
        return False, []

    issues: list[str] = []
    seen: set[str] = set()
    first_arg_methods = (
        "find|findOne|findOneAndUpdate|findOneAndDelete|countDocuments|exists|deleteOne|deleteMany|updateOne|updateMany"
    )
    query_re = re.compile(rf"\b([A-Za-z_$][\w$]*)\.(?:{first_arg_methods})\s*\(\s*\{{")
    by_id_update_re = re.compile(r"\b([A-Za-z_$][\w$]*)\.findByIdAndUpdate\s*\([^,{]+,\s*\{")

    def _check_obj(path: str, model: str, body: str, allowed: set[str]) -> None:
        if re.search(r"(?:^|,)\s*\.\.\.", body):
            return
        for key in sorted(_extract_top_level_object_keys(body)):
            if key.startswith("$"):
                continue
            root_key = key.split(".", 1)[0]
            if root_key not in allowed:
                msg = f"{path}: {model} query/update references undeclared schema field '{key}'"
                if msg not in seen:
                    seen.add(msg)
                    issues.append(msg)
        for op_m in re.finditer(r"\$(?:set|inc|unset|setOnInsert)\s*:\s*\{", body):
            op_body = _slice_balanced_braces(body, op_m.end(), limit=2000)
            if op_body:
                for key in sorted(_extract_top_level_object_keys(op_body)):
                    if key.startswith("$"):
                        continue
                    root_key = key.split(".", 1)[0]
                    if root_key not in allowed:
                        msg = f"{path}: {model} update operator references undeclared schema field '{key}'"
                        if msg not in seen:
                            seen.add(msg)
                            issues.append(msg)

    for p, content in sorted(js_files.items()):
        text = content or ""
        for pat in (query_re, by_id_update_re):
            for m in pat.finditer(text):
                model = m.group(1)
                if model not in schemas:
                    continue
                body = _slice_balanced_braces(text, m.end(), limit=2000)
                if body:
                    _check_obj(p, model, body, schemas[model])
    return True, issues


_PY_DYNAMIC_BASE_NAMES = frozenset({
    "MagicMock", "Mock", "AsyncMock", "Any", "Protocol", "ABC",
})


_PYTHON_COMMON_IMPORT_HINTS: dict[str, str] = {
    "Session": "from sqlalchemy.orm import Session",
    "AsyncSession": "from sqlalchemy.ext.asyncio import AsyncSession",
    "Depends": "from fastapi import Depends",
    "APIRouter": "from fastapi import APIRouter",
    "FastAPI": "from fastapi import FastAPI",
    "HTTPException": "from fastapi import HTTPException",
    "Request": "from fastapi import Request",
    "Response": "from fastapi import Response",
    "Query": "from fastapi import Query",
    "Path": "from fastapi import Path",
    "Body": "from fastapi import Body",
    "Header": "from fastapi import Header",
    "Cookie": "from fastapi import Cookie",
    "Form": "from fastapi import Form",
    "File": "from fastapi import File",
    "UploadFile": "from fastapi import UploadFile",
    "BackgroundTasks": "from fastapi import BackgroundTasks",
    "status": "from fastapi import status",
    "JSONResponse": "from fastapi.responses import JSONResponse",
    "BaseModel": "from pydantic import BaseModel",
    "Field": "from pydantic import Field",
    "ConfigDict": "from pydantic import ConfigDict",
    "Column": "from sqlalchemy import Column",
    "Integer": "from sqlalchemy import Integer",
    "String": "from sqlalchemy import String",
    "Float": "from sqlalchemy import Float",
    "Boolean": "from sqlalchemy import Boolean",
    "Date": "from sqlalchemy import Date",
    "DateTime": "from sqlalchemy import DateTime",
    "ForeignKey": "from sqlalchemy import ForeignKey",
    "Text": "from sqlalchemy import Text",
    "relationship": "from sqlalchemy.orm import relationship",
    "sessionmaker": "from sqlalchemy.orm import sessionmaker",
    "create_engine": "from sqlalchemy import create_engine",
    "List": "from typing import List",
    "Dict": "from typing import Dict",
    "Set": "from typing import Set",
    "Tuple": "from typing import Tuple",
    "Optional": "from typing import Optional",
    "Any": "from typing import Any",
    "Union": "from typing import Union",
    "datetime": "from datetime import datetime",
    "date": "from datetime import date",
    "timedelta": "from datetime import timedelta",
    "UUID": "from uuid import UUID",
}

_PYTHON_BUILTIN_NAMES: frozenset[str] = frozenset(
    set(dir(__builtins__)) if isinstance(__builtins__, dict) is False else set(__builtins__.keys())
) | frozenset({
    "__name__", "__file__", "__doc__", "__package__", "__spec__",
    "__cached__", "__loader__", "__builtins__", "__annotations__",
    "__debug__", "__all__", "__path__",
})


def _find_python_undefined_names(files: dict[str, str]) -> list[str]:
    """Scope-aware AST check that detects undefined Python names (NameError) at import/runtime.

    Catches missing imports like `Session`, `Depends`, `HTTPException`, `List`, `Optional`,
    `BaseModel`, etc. without executing any generated code or requiring third-party linters.
    Skips modules using wildcard imports (`from x import *`) or dynamic `exec`/`eval` to
    avoid false positives.
    """
    issues: list[str] = []
    seen: set[tuple[str, str]] = set()

    def _extract_target_names(target: ast.AST, out: set[str]) -> None:
        if isinstance(target, ast.Name):
            out.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                _extract_target_names(elt, out)
        elif isinstance(target, ast.Starred):
            _extract_target_names(target.value, out)

    def _extract_pattern_names(pattern: ast.AST, out: set[str]) -> None:
        if isinstance(pattern, ast.MatchAs):
            if pattern.name:
                out.add(pattern.name)
            if pattern.pattern is not None:
                _extract_pattern_names(pattern.pattern, out)
        elif isinstance(pattern, ast.MatchStar):
            if pattern.name:
                out.add(pattern.name)
        elif isinstance(pattern, ast.MatchMapping):
            if pattern.rest:
                out.add(pattern.rest)
            for p in pattern.patterns:
                _extract_pattern_names(p, out)
        elif isinstance(pattern, ast.MatchSequence):
            for p in pattern.patterns:
                _extract_pattern_names(p, out)
        elif isinstance(pattern, ast.MatchClass):
            for p in pattern.patterns:
                _extract_pattern_names(p, out)
            for p in pattern.kwd_patterns:
                _extract_pattern_names(p, out)
        elif isinstance(pattern, ast.MatchOr):
            for p in pattern.patterns:
                _extract_pattern_names(p, out)

    def _collect_bindings(stmts: list[ast.stmt], out: set[str], *, allow_globals: bool = True) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(node.name)
                continue
            if isinstance(node, ast.Import):
                for alias in node.names:
                    out.add((alias.asname or alias.name.split(".", 1)[0]).strip())
                continue
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        out.add((alias.asname or alias.name).strip())
                continue
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    _extract_target_names(t, out)
            elif isinstance(node, ast.AnnAssign):
                _extract_target_names(node.target, out)
            elif isinstance(node, ast.AugAssign):
                _extract_target_names(node.target, out)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                _extract_target_names(node.target, out)
                _collect_bindings(node.body, out, allow_globals=allow_globals)
                _collect_bindings(node.orelse, out, allow_globals=allow_globals)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        _extract_target_names(item.optional_vars, out)
                _collect_bindings(node.body, out, allow_globals=allow_globals)
            elif isinstance(node, ast.If):
                _collect_bindings(node.body, out, allow_globals=allow_globals)
                _collect_bindings(node.orelse, out, allow_globals=allow_globals)
            elif isinstance(node, ast.While):
                _collect_bindings(node.body, out, allow_globals=allow_globals)
                _collect_bindings(node.orelse, out, allow_globals=allow_globals)
            elif isinstance(node, ast.Try) or (hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)):
                _collect_bindings(node.body, out, allow_globals=allow_globals)
                for h in node.handlers:
                    if h.name:
                        out.add(h.name)
                    _collect_bindings(h.body, out, allow_globals=allow_globals)
                _collect_bindings(node.orelse, out, allow_globals=allow_globals)
                _collect_bindings(node.finalbody, out, allow_globals=allow_globals)
            elif isinstance(node, ast.Global) and allow_globals:
                out.update(node.names)
            elif isinstance(node, ast.Nonlocal) and allow_globals:
                out.update(node.names)
            elif hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
                out.add(node.name.id)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                for case in node.cases:
                    _extract_pattern_names(case.pattern, out)
                    _collect_bindings(case.body, out, allow_globals=allow_globals)
            # Also collect walrus (:=) bindings inside expressions at this scope level
            # without descending into nested functions, classes, or lambdas.
            def _collect_walrus(expr_node: ast.AST) -> None:
                if isinstance(expr_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    return
                if isinstance(expr_node, ast.NamedExpr) and isinstance(expr_node.target, ast.Name):
                    out.add(expr_node.target.id)
                for child in ast.iter_child_nodes(expr_node):
                    _collect_walrus(child)

            for child in ast.iter_child_nodes(node):
                if not isinstance(child, ast.stmt):
                    _collect_walrus(child)

    def _has_wildcard_or_dynamic(tree: ast.Module) -> bool:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                return True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in ("exec", "eval", "globals"):
                    return True
        return False

    def _has_future_annotations(tree: ast.Module) -> bool:
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                if any(a.name == "annotations" for a in node.names):
                    return True
            elif not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
                break
        return False

    def _type_param_names(node: ast.AST) -> set[str]:
        names: set[str] = set()
        for tp in getattr(node, "type_params", ()) or ():
            tp_name = getattr(tp, "name", None)
            if isinstance(tp_name, str):
                names.add(tp_name)
        return names

    for p in sorted(files.keys()):
        if not p.endswith(".py"):
            continue
        low_p = p.lower().replace("\\", "/")
        fn = Path(low_p).name
        if "/tests/" in f"/{low_p}" or fn.startswith("test_") or fn.endswith("_test.py") or fn == "conftest.py":
            continue
        src = files.get(p) or ""
        try:
            tree = ast.parse(src, filename=p)
        except SyntaxError:
            continue
        if _has_wildcard_or_dynamic(tree):
            continue
        future_ann = _has_future_annotations(tree)

        def _report(name: str, lineno: int) -> None:
            if name in _PYTHON_BUILTIN_NAMES or (p, name) in seen:
                return
            seen.add((p, name))
            hint = _PYTHON_COMMON_IMPORT_HINTS.get(name)
            suffix = f" (add '{hint}')" if hint else ""
            issues.append(f"{p}:{lineno}: undefined name '{name}'{suffix}")

        def _check_expr(expr: Optional[ast.AST], scopes: list[set[str]]) -> None:
            if expr is None:
                return
            if isinstance(expr, ast.Name):
                if isinstance(expr.ctx, ast.Load):
                    if not any(expr.id in sc for sc in scopes):
                        _report(expr.id, getattr(expr, "lineno", 1))
                return
            if isinstance(expr, ast.Lambda):
                for d in expr.args.defaults:
                    _check_expr(d, scopes)
                for d in expr.args.kw_defaults:
                    _check_expr(d, scopes)
                lscope: set[str] = set()
                for a in (*expr.args.posonlyargs, *expr.args.args, *expr.args.kwonlyargs):
                    lscope.add(a.arg)
                if expr.args.vararg:
                    lscope.add(expr.args.vararg.arg)
                if expr.args.kwarg:
                    lscope.add(expr.args.kwarg.arg)
                _check_expr(expr.body, scopes + [lscope])
                return
            if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                cur_scopes = list(scopes)
                comp_scope: set[str] = set()
                for idx, gen in enumerate(expr.generators):
                    _check_expr(gen.iter, cur_scopes if idx == 0 else cur_scopes + [comp_scope])
                    _extract_target_names(gen.target, comp_scope)
                    for if_expr in gen.ifs:
                        _check_expr(if_expr, cur_scopes + [comp_scope])
                inner_scopes = cur_scopes + [comp_scope]
                if isinstance(expr, ast.DictComp):
                    _check_expr(expr.key, inner_scopes)
                    _check_expr(expr.value, inner_scopes)
                else:
                    _check_expr(expr.elt, inner_scopes)
                return
            if isinstance(expr, ast.NamedExpr):
                _check_expr(expr.value, scopes)
                return
            for child in ast.iter_child_nodes(expr):
                _check_expr(child, scopes)

        def _check_stmt_list(stmts: list[ast.stmt], scopes: list[set[str]], *, in_class: bool = False) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass, ast.Break, ast.Continue, ast.Global, ast.Nonlocal)):
                    continue
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in stmt.decorator_list:
                        _check_expr(dec, scopes)
                    tp_scope = _type_param_names(stmt)
                    ann_scopes = scopes + ([tp_scope] if tp_scope else [])
                    for d in stmt.args.defaults:
                        _check_expr(d, scopes)
                    for d in stmt.args.kw_defaults:
                        _check_expr(d, scopes)
                    if not future_ann:
                        for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
                            _check_expr(a.annotation, ann_scopes)
                        if stmt.args.vararg:
                            _check_expr(stmt.args.vararg.annotation, ann_scopes)
                        if stmt.args.kwarg:
                            _check_expr(stmt.args.kwarg.annotation, ann_scopes)
                        _check_expr(stmt.returns, ann_scopes)
                    fn_scope: set[str] = set()
                    for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
                        fn_scope.add(a.arg)
                    if stmt.args.vararg:
                        fn_scope.add(stmt.args.vararg.arg)
                    if stmt.args.kwarg:
                        fn_scope.add(stmt.args.kwarg.arg)
                    _collect_bindings(stmt.body, fn_scope)
                    # Methods inside a class do NOT inherit the class body scope directly
                    parent_scopes = scopes[:-1] if in_class else scopes
                    next_scopes = parent_scopes + ([tp_scope] if tp_scope else []) + [fn_scope]
                    _check_stmt_list(stmt.body, next_scopes, in_class=False)
                elif isinstance(stmt, ast.ClassDef):
                    for dec in stmt.decorator_list:
                        _check_expr(dec, scopes)
                    tp_scope = _type_param_names(stmt)
                    cls_outer = scopes + ([tp_scope] if tp_scope else [])
                    for base in stmt.bases:
                        _check_expr(base, cls_outer)
                    for kw in stmt.keywords:
                        _check_expr(kw.value, cls_outer)
                    cls_scope: set[str] = set()
                    _collect_bindings(stmt.body, cls_scope, allow_globals=False)
                    _check_stmt_list(stmt.body, cls_outer + [cls_scope], in_class=True)
                elif isinstance(stmt, ast.Assign):
                    _check_expr(stmt.value, scopes)
                    for t in stmt.targets:
                        if not isinstance(t, ast.Name):
                            _check_expr(t, scopes)
                elif isinstance(stmt, ast.AnnAssign):
                    if not future_ann:
                        _check_expr(stmt.annotation, scopes)
                    if stmt.value is not None:
                        _check_expr(stmt.value, scopes)
                    if not isinstance(stmt.target, ast.Name):
                        _check_expr(stmt.target, scopes)
                elif isinstance(stmt, ast.AugAssign):
                    _check_expr(stmt.target, scopes)
                    _check_expr(stmt.value, scopes)
                elif isinstance(stmt, ast.Delete):
                    for t in stmt.targets:
                        if not isinstance(t, ast.Name):
                            _check_expr(t, scopes)
                elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                    _check_expr(stmt.iter, scopes)
                    if not isinstance(stmt.target, ast.Name):
                        _check_expr(stmt.target, scopes)
                    _check_stmt_list(stmt.body, scopes, in_class=in_class)
                    _check_stmt_list(stmt.orelse, scopes, in_class=in_class)
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    for item in stmt.items:
                        _check_expr(item.context_expr, scopes)
                        if item.optional_vars is not None and not isinstance(item.optional_vars, ast.Name):
                            _check_expr(item.optional_vars, scopes)
                    _check_stmt_list(stmt.body, scopes, in_class=in_class)
                elif isinstance(stmt, ast.If):
                    _check_expr(stmt.test, scopes)
                    _check_stmt_list(stmt.body, scopes, in_class=in_class)
                    _check_stmt_list(stmt.orelse, scopes, in_class=in_class)
                elif isinstance(stmt, ast.While):
                    _check_expr(stmt.test, scopes)
                    _check_stmt_list(stmt.body, scopes, in_class=in_class)
                    _check_stmt_list(stmt.orelse, scopes, in_class=in_class)
                elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                    _check_stmt_list(stmt.body, scopes, in_class=in_class)
                    for h in stmt.handlers:
                        _check_expr(h.type, scopes)
                        _check_stmt_list(h.body, scopes, in_class=in_class)
                    _check_stmt_list(stmt.orelse, scopes, in_class=in_class)
                    _check_stmt_list(stmt.finalbody, scopes, in_class=in_class)
                elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                    _check_expr(stmt.subject, scopes)
                    for case in stmt.cases:
                        _check_expr(case.guard, scopes)
                        _check_stmt_list(case.body, scopes, in_class=in_class)
                elif hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
                    continue
                elif isinstance(stmt, ast.Return):
                    _check_expr(stmt.value, scopes)
                elif isinstance(stmt, ast.Raise):
                    _check_expr(stmt.exc, scopes)
                    _check_expr(stmt.cause, scopes)
                elif isinstance(stmt, ast.Assert):
                    _check_expr(stmt.test, scopes)
                    _check_expr(stmt.msg, scopes)
                elif isinstance(stmt, ast.Expr):
                    _check_expr(stmt.value, scopes)

        mod_scope: set[str] = set()
        _collect_bindings(tree.body, mod_scope)
        _check_stmt_list(tree.body, [mod_scope], in_class=False)

        # Detect module-level definition-order NameErrors (e.g. FastAPI route default
        # `Depends(get_current_user)` evaluated before `def get_current_user` below).
        defined_so_far: set[str] = set(_PYTHON_BUILTIN_NAMES)

        def _check_order_expr(expr: Optional[ast.AST]) -> None:
            if expr is None:
                return
            if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
                if expr.id in mod_scope and expr.id not in defined_so_far:
                    key = (p, f"order:{expr.id}")
                    if key not in seen:
                        seen.add(key)
                        issues.append(
                            f"{p}:{getattr(expr, 'lineno', 1)}: '{expr.id}' used before definition at module level "
                            f"(move `def {expr.id}` / its import above this line)"
                        )
                return
            if isinstance(expr, ast.Lambda):
                for d in expr.args.defaults:
                    _check_order_expr(d)
                for d in expr.args.kw_defaults:
                    _check_order_expr(d)
                return
            for child in ast.iter_child_nodes(expr):
                _check_order_expr(child)

        for top_stmt in tree.body:
            if isinstance(top_stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in top_stmt.decorator_list:
                    _check_order_expr(dec)
                for d in top_stmt.args.defaults:
                    _check_order_expr(d)
                for d in top_stmt.args.kw_defaults:
                    _check_order_expr(d)
            elif isinstance(top_stmt, ast.ClassDef):
                for dec in top_stmt.decorator_list:
                    _check_order_expr(dec)
                for base in top_stmt.bases:
                    _check_order_expr(base)
                for kw in top_stmt.keywords:
                    _check_order_expr(kw.value)
            _collect_bindings([top_stmt], defined_so_far)

    return issues


_PYDANTIC_SHADOWED_FIELDS: frozenset[str] = frozenset({
    "schema_json", "schema", "parse_obj", "parse_raw", "parse_file", "from_orm", "construct",
})


def _join_url_prefixes(*parts: str) -> str:
    """Joins URL path prefixes while preserving duplicate segments for detection."""
    segs: list[str] = []
    for raw in parts:
        cleaned = str(raw or "").strip()
        if not cleaned or cleaned == "/":
            continue
        for seg in cleaned.strip("/").split("/"):
            if seg:
                segs.append(seg)
    return "/" + "/".join(segs) if segs else "/"


def _has_duplicated_route_prefix(path: str) -> Optional[str]:
    """Detects doubled/overlapping FastAPI route prefixes like /api/api or /api/auth/api/auth."""
    segs = [s for s in str(path or "").strip().split("/") if s]
    if len(segs) < 2:
        return None
    low = [s.lower() for s in segs]
    # 1. Contiguous repeated prefix block of length 2..4 (e.g. /api/auth/api/auth, /api/v1/api/v1)
    max_block = min(4, len(low) // 2)
    for k in range(max_block, 1, -1):
        for start in range(0, len(low) - 2 * k + 1):
            if any(s.startswith("{") and s.endswith("}") for s in low[start : start + 2 * k]):
                continue
            if low[start : start + k] == low[start + k : start + 2 * k]:
                return "/" + "/".join(segs[start : start + 2 * k])
    # 2. Immediate /api/api or repeated leading /api/.../api/...
    for idx in range(len(low) - 1):
        if low[idx] == "api" and low[idx + 1] == "api":
            return "/" + "/".join(segs[idx : idx + 2])
    if "api" in low:
        first_api = low.index("api")
        if "api" in low[first_api + 1 : min(len(low), first_api + 4)]:
            second_api = low.index("api", first_api + 1)
            return "/" + "/".join(segs[first_api : second_api + 1])
    # 3. Repeated adjacent single resource segment (e.g. /api/tasks/tasks, /api/users/users/{id})
    for idx in range(len(low) - 1):
        a, b = low[idx], low[idx + 1]
        if a == b and len(a) >= 2 and not (a.startswith("{") and a.endswith("}")):
            return "/" + "/".join(segs[idx : idx + 2])
    return None


def ensure_fastapi_single_prefix(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Deterministically removes duplicate FastAPI APIRouter/route prefixes covered by include_router.

    Fixes patterns such as:
      - main.py: include_router(auth.router, prefix='/api/auth') + auth.py: APIRouter(prefix='/api/auth')
      - main.py: include_router(task.router, prefix='/api/tasks') + task.py: APIRouter(prefix='/tasks')
      - main.py: include_router(health.router, prefix='/api') + health.py: @router.get('/api/health')
    """
    if not files:
        return files, []
    out = dict(files)
    fixed_paths: list[str] = []
    routes = _resolve_fastapi_routes(out)
    # Track router files whose APIRouter prefix should be cleared
    clear_router_prefix: dict[str, str] = {}
    # Track (source_file, raw_path) -> new_raw_path when route decorator repeats mount prefix
    strip_route_prefix: dict[tuple[str, str], str] = {}

    for rt in routes:
        if not _has_duplicated_route_prefix(rt["path"]):
            continue
        mount = (rt.get("mount_prefix") or "").strip("/")
        rpref = (rt.get("router_prefix") or "").strip("/")
        raw_p = (rt.get("raw_path") or "").strip("/")
        src_file = rt["source_file"]
        if not mount or src_file not in out:
            continue
        mount_segs = [s for s in mount.split("/") if s]
        rpref_segs = [s for s in rpref.split("/") if s]
        raw_segs = [s for s in raw_p.split("/") if s]
        if rpref_segs and (
            rpref_segs == mount_segs
            or mount_segs[-len(rpref_segs):] == rpref_segs
            or (rpref_segs[0].lower() == "api" and mount_segs[0].lower() == "api")
        ):
            clear_router_prefix[src_file] = rt["router_prefix"]
        elif not rpref_segs and raw_segs:
            if len(raw_segs) >= len(mount_segs) and [s.lower() for s in raw_segs[: len(mount_segs)]] == [s.lower() for s in mount_segs]:
                remainder = "/" + "/".join(raw_segs[len(mount_segs):])
                strip_route_prefix[(src_file, rt["raw_path"])] = remainder if remainder != "/" else ""
            elif mount_segs and raw_segs[0].lower() == mount_segs[-1].lower():
                remainder = "/" + "/".join(raw_segs[1:])
                strip_route_prefix[(src_file, rt["raw_path"])] = remainder if remainder != "/" else ""

    for src_file, bad_pref in clear_router_prefix.items():
        text = out.get(src_file) or ""
        new_text = re.sub(
            rf"""(APIRouter\s*\([^)]*?)\s*,?\s*\bprefix\s*=\s*["']{re.escape(bad_pref)}["']\s*,?\s*""",
            lambda m: m.group(1) if m.group(1).rstrip().endswith("(") else m.group(1).rstrip(", "),
            text,
            count=1,
        )
        # Clean stray `( , ` or `, )`
        new_text = re.sub(r"APIRouter\(\s*,\s*", "APIRouter(", new_text)
        new_text = re.sub(r",\s*\)", ")", new_text)
        if new_text != text:
            out[src_file] = new_text
            if src_file not in fixed_paths:
                fixed_paths.append(src_file)

    for (src_file, old_raw), new_raw in strip_route_prefix.items():
        text = out.get(src_file) or ""
        new_text = re.sub(
            rf"""(@[A-Za-z_]\w*\.(?:get|post|put|patch|delete)\s*\(\s*)(["']){re.escape(old_raw)}\2""",
            rf"""\1\2{new_raw}\2""",
            text,
        )
        if new_text != text:
            out[src_file] = new_text
            if src_file not in fixed_paths:
                fixed_paths.append(src_file)

    return out, fixed_paths


def ensure_js_service_export_aliases(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Adds safe alias exports in services/api.js when pages import authService/taskService for authAPI/taskAPI."""
    if not files:
        return files, []
    out = dict(files)
    fixed_paths: list[str] = []

    api_files = [
        p for p in sorted(out)
        if Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx")
        and "/services/" in f"/{p.replace(chr(92), '/').lower()}"
        and "node_modules/" not in p.lower()
    ]
    if not api_files:
        return out, []

    def _stem_of(sym: str) -> Optional[str]:
        m = re.match(r"^([a-zA-Z][a-zA-Z0-9_]*?)(Service|API|Api)$", sym)
        return m.group(1).lower() if m else None

    for api_path in api_files:
        api_text = out.get(api_path) or ""
        exported = set(
            re.findall(r"^\s*export\s+(?:const|let|var|function|async\s+function)\s+([A-Za-z_]\w*)", api_text, re.MULTILINE)
        )
        for blk in re.findall(r"^\s*export\s*\{([^}]+)\}", api_text, re.MULTILINE):
            for tok in blk.split(","):
                name = tok.strip().split(" as ")[-1].strip()
                if name:
                    exported.add(name)
        stem_to_export: dict[str, str] = {}
        for ex in exported:
            st = _stem_of(ex)
            if st and st not in stem_to_export:
                stem_to_export[st] = ex
        if not stem_to_export:
            continue

        api_stem = Path(api_path).stem.lower()
        needed_aliases: dict[str, str] = {}
        for p, src in out.items():
            if p == api_path or Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx"):
                continue
            for m_imp in re.finditer(
                r"""import\s*\{([^}]+)\}\s*from\s*["']([^"']+)["']""",
                src or "",
            ):
                spec = m_imp.group(2).replace("\\", "/")
                if Path(spec).stem.lower() != api_stem:
                    continue
                for raw_tok in m_imp.group(1).split(","):
                    sym = raw_tok.strip().split(" as ")[0].strip()
                    if not sym or sym in exported:
                        continue
                    st = _stem_of(sym)
                    if st and st in stem_to_export:
                        needed_aliases[sym] = stem_to_export[st]

        if needed_aliases:
            alias_lines = [f"export const {alias} = {target};" for alias, target in sorted(needed_aliases.items())]
            # Insert aliases before `export default` when present to keep style clean
            if re.search(r"^\s*export\s+default\b", api_text, re.MULTILINE):
                new_text = re.sub(
                    r"(^\s*export\s+default\b)",
                    "\n".join(alias_lines) + "\n\n\\1",
                    api_text,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                new_text = api_text.rstrip() + "\n\n" + "\n".join(alias_lines) + "\n"
            out[api_path] = new_text
            fixed_paths.append(api_path)

    return out, fixed_paths


def _ast_const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _ast_kw_str(call: ast.Call, kw_name: str) -> Optional[str]:
    for kw in call.keywords:
        if kw.arg == kw_name:
            return _ast_const_str(kw.value)
    return None


def _resolve_fastapi_routes(files: dict[str, str]) -> list[dict[str, Any]]:
    """AST-resolves FastAPI routes including APIRouter(prefix=...) and include_router(..., prefix=...)."""
    py_files: dict[str, str] = {}
    mod_to_path: dict[str, str] = {}
    for p, content in sorted((files or {}).items()):
        norm = str(p).replace("\\", "/")
        if not norm.endswith(".py"):
            continue
        low_p = norm.lower()
        if "/tests/" in f"/{low_p}" or Path(low_p).name.startswith("test_") or Path(low_p).name.endswith("_test.py"):
            continue
        py_files[norm] = content or ""
        # Index module dotted names both relative to backend/ and project root
        no_ext = norm[:-3]
        if no_ext.endswith("/__init__"):
            no_ext = no_ext[:-9]
        dotted_full = no_ext.replace("/", ".")
        mod_to_path.setdefault(dotted_full, norm)
        parts = dotted_full.split(".")
        for i in range(1, len(parts)):
            tail = ".".join(parts[i:])
            if tail:
                mod_to_path.setdefault(tail, norm)

    def _resolve_import_module(cur_path: str, module: Optional[str], level: int) -> Optional[str]:
        if level > 0:
            cur_dir = str(Path(cur_path).parent).replace("\\", "/")
            base_parts = [] if cur_dir in ("", ".") else cur_dir.split("/")
            up = level - 1
            if up > 0:
                base_parts = base_parts[: max(0, len(base_parts) - up)]
            if module:
                base_parts.extend(module.split("."))
            cand = ".".join(p for p in base_parts if p)
            if cand in mod_to_path:
                return mod_to_path[cand]
            return None
        if not module:
            return None
        return mod_to_path.get(module)

    mod_info: dict[str, dict[str, Any]] = {}
    for norm, src in py_files.items():
        try:
            tree = ast.parse(src, filename=norm)
        except SyntaxError:
            continue
        info: dict[str, Any] = {
            "routers": {},  # var_name -> prefix
            "apps": set(),
            "routes": [],  # list of route dicts
            "imports": {},  # local_alias -> (resolved_path, attr_name_or_None)
            "includes": [],  # list of mount dicts
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base_mod = _resolve_import_module(norm, node.module, node.level)
                for alias in node.names:
                    local = alias.asname or alias.name
                    sub_mod = f"{node.module}.{alias.name}" if node.module else alias.name
                    sub_path = _resolve_import_module(norm, sub_mod, node.level)
                    if sub_path:
                        info["imports"][local] = (sub_path, None)
                    elif base_mod:
                        info["imports"][local] = (base_mod, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    resolved = mod_to_path.get(alias.name)
                    if resolved:
                        info["imports"][local] = (resolved, None)
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                cname = (
                    node.value.func.id
                    if isinstance(node.value.func, ast.Name)
                    else (node.value.func.attr if isinstance(node.value.func, ast.Attribute) else "")
                )
                if cname == "APIRouter":
                    pref = _ast_kw_str(node.value, "prefix") or ""
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            info["routers"][tgt.id] = pref
                elif cname == "FastAPI":
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            info["apps"].add(tgt.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_src = ast.get_source_segment(src, node) or ""
                is_prot = bool(
                    re.search(r"Depends\s*\([^)]*(?:auth|user|token|bearer|verify|security)", fn_src, re.IGNORECASE)
                )
                for dec in node.decorator_list:
                    if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                        continue
                    verb = dec.func.attr.upper()
                    if verb not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                        continue
                    owner = dec.func.value.id if isinstance(dec.func.value, ast.Name) else ""
                    if not owner:
                        continue
                    raw_path = _ast_const_str(dec.args[0]) if dec.args else ""
                    if raw_path is None:
                        continue
                    sc_val: Optional[int] = None
                    for kw in dec.keywords:
                        if kw.arg == "status_code" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
                            sc_val = kw.value.value
                    info["routes"].append({
                        "owner": owner,
                        "method": verb,
                        "raw_path": raw_path,
                        "expected_statuses": [sc_val] if sc_val is not None else None,
                        "is_protected": is_prot,
                        "lineno": dec.lineno,
                        "source_file": norm,
                    })
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute):
                if node.value.func.attr != "include_router" or not node.value.args:
                    continue
                parent_var = node.value.func.value.id if isinstance(node.value.func.value, ast.Name) else ""
                mount_pref = _ast_kw_str(node.value, "prefix") or ""
                arg0 = node.value.args[0]
                target_file: Optional[str] = None
                target_var: Optional[str] = None
                if isinstance(arg0, ast.Attribute) and isinstance(arg0.value, ast.Name):
                    imp = info["imports"].get(arg0.value.id)
                    if imp and imp[1] is None:
                        target_file, target_var = imp[0], arg0.attr
                elif isinstance(arg0, ast.Name):
                    if arg0.id in info["routers"]:
                        target_file, target_var = norm, arg0.id
                    else:
                        imp = info["imports"].get(arg0.id)
                        if imp:
                            target_file = imp[0]
                            target_var = imp[1] or "router"
                if target_file and target_var:
                    info["includes"].append({
                        "parent_var": parent_var,
                        "target_file": target_file,
                        "target_var": target_var,
                        "mount_prefix": mount_pref,
                        "include_file": norm,
                        "lineno": node.lineno,
                    })
        mod_info[norm] = info

    resolved: list[dict[str, Any]] = []
    mounted_keys: set[tuple[str, str]] = set()

    def _emit_router_routes(
        file_path: str,
        router_var: str,
        mount_prefixes: list[str],
        include_file: str,
        include_lineno: int,
        visited: set[tuple[str, str]],
    ) -> None:
        key = (file_path, router_var)
        if key in visited or file_path not in mod_info:
            return
        visited = visited | {key}
        info = mod_info[file_path]
        r_pref = info["routers"].get(router_var, "")
        chain = [*mount_prefixes, r_pref]
        for rt in info["routes"]:
            if rt["owner"] != router_var:
                continue
            full_path = _join_url_prefixes(*chain, rt["raw_path"])
            resolved.append({
                "method": rt["method"],
                "path": full_path,
                "source_file": rt["source_file"],
                "include_file": include_file,
                "include_lineno": include_lineno,
                "mount_prefix": _join_url_prefixes(*mount_prefixes) if any(mount_prefixes) else "",
                "router_prefix": r_pref,
                "raw_path": rt["raw_path"],
                "expected_statuses": rt["expected_statuses"],
                "is_protected": rt["is_protected"],
                "lineno": rt["lineno"],
            })
        for inc in info["includes"]:
            if inc["parent_var"] == router_var:
                _emit_router_routes(
                    inc["target_file"],
                    inc["target_var"],
                    [*chain, inc["mount_prefix"]],
                    inc["include_file"],
                    inc["lineno"],
                    visited,
                )

    for norm, info in mod_info.items():
        for inc in info["includes"]:
            if inc["parent_var"] in info["apps"] or inc["parent_var"] not in info["routers"]:
                mounted_keys.add((inc["target_file"], inc["target_var"]))
                _emit_router_routes(
                    inc["target_file"],
                    inc["target_var"],
                    [inc["mount_prefix"]] if inc["mount_prefix"] else [],
                    inc["include_file"],
                    inc["lineno"],
                    set(),
                )
        for rt in info["routes"]:
            if rt["owner"] in info["apps"]:
                resolved.append({
                    "method": rt["method"],
                    "path": _join_url_prefixes(rt["raw_path"]),
                    "source_file": rt["source_file"],
                    "include_file": rt["source_file"],
                    "include_lineno": rt["lineno"],
                    "mount_prefix": "",
                    "router_prefix": "",
                    "raw_path": rt["raw_path"],
                    "expected_statuses": rt["expected_statuses"],
                    "is_protected": rt["is_protected"],
                    "lineno": rt["lineno"],
                })

    # Also include unmounted routers so single-file router snippets still resolve cleanly
    for norm, info in mod_info.items():
        for r_var, r_pref in info["routers"].items():
            if (norm, r_var) in mounted_keys:
                continue
            for rt in info["routes"]:
                if rt["owner"] != r_var:
                    continue
                resolved.append({
                    "method": rt["method"],
                    "path": _join_url_prefixes(r_pref, rt["raw_path"]),
                    "source_file": rt["source_file"],
                    "include_file": rt["source_file"],
                    "include_lineno": rt["lineno"],
                    "mount_prefix": "",
                    "router_prefix": r_pref,
                    "raw_path": rt["raw_path"],
                    "expected_statuses": rt["expected_statuses"],
                    "is_protected": rt["is_protected"],
                    "lineno": rt["lineno"],
                })
    return resolved


def _find_fastapi_double_prefixes(files: dict[str, str]) -> list[str]:
    """Detects doubled/overlapping FastAPI route prefixes across main.py and routers."""
    issues: list[str] = []
    seen: set[str] = set()
    for rt in _resolve_fastapi_routes(files):
        dup = _has_duplicated_route_prefix(rt["path"])
        if not dup:
            continue
        loc = f"{rt['include_file']}:{rt['include_lineno']}"
        parts_desc: list[str] = []
        if rt["mount_prefix"]:
            parts_desc.append(f"include_router prefix='{rt['mount_prefix']}'")
        if rt["router_prefix"]:
            parts_desc.append(f"APIRouter prefix='{rt['router_prefix']}'")
        parts_desc.append(f"path='{rt['raw_path']}'")
        msg = (
            f"{loc}: FastAPI route prefix doubled ({dup}) -> "
            f"'{rt['method']} {rt['path']}' ({' + '.join(parts_desc)}). "
            "Declare the '/api/...' prefix in ONE place only."
        )
        if msg not in seen:
            seen.add(msg)
            issues.append(msg)
    return issues


def _build_synthetic_openapi_payload(schema: dict[str, Any], schemas_map: dict[str, Any], tag: str) -> dict[str, Any]:
    """Builds a minimal valid JSON payload from an OpenAPI schema object."""
    def _resolve(s: Any) -> dict[str, Any]:
        if not isinstance(s, dict):
            return {}
        ref = s.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            return schemas_map.get(ref.rsplit("/", 1)[-1], {})
        return s

    resolved = _resolve(schema)
    props = resolved.get("properties") if isinstance(resolved.get("properties"), dict) else {}
    required = resolved.get("required") if isinstance(resolved.get("required"), list) else []
    payload: dict[str, Any] = {}
    for key, raw_prop in props.items():
        prop = _resolve(raw_prop)
        low_k = key.lower()
        ptype = prop.get("type")
        if not ptype and isinstance(prop.get("anyOf"), list):
            non_null = [a for a in prop["anyOf"] if isinstance(a, dict) and a.get("type") != "null"]
            if non_null:
                prop = _resolve(non_null[0])
                ptype = prop.get("type")
        if key not in required and ptype is None:
            continue
        pformat = str(prop.get("format") or "").lower()
        if "email" in low_k or pformat == "email":
            payload[key] = f"smoke-{tag}@example.com"
        elif "password" in low_k:
            payload[key] = f"SmokePass!{tag}"
        elif pformat == "date":
            payload[key] = "2027-01-02"
        elif pformat == "date-time":
            payload[key] = "2027-01-02T12:00:00Z"
        elif pformat == "uuid":
            payload[key] = "00000000-0000-4000-8000-000000000001"
        elif pformat == "uri":
            payload[key] = "https://example.com"
        elif "name" in low_k and ptype == "string":
            payload[key] = f"Smoke User {tag}"
        elif ptype == "string":
            payload[key] = prop.get("default") or (prop.get("enum") or [f"smoke-{low_k}-{tag}"])[0]
        elif ptype == "integer":
            min_v = prop.get("minimum")
            default_v = prop.get("default")
            if isinstance(default_v, int):
                payload[key] = default_v
            elif isinstance(min_v, (int, float)):
                payload[key] = int(min_v)
            else:
                payload[key] = 1
        elif ptype == "number":
            min_v = prop.get("minimum")
            default_v = prop.get("default")
            if isinstance(default_v, (int, float)):
                payload[key] = default_v
            elif isinstance(min_v, (int, float)):
                payload[key] = float(min_v)
            else:
                payload[key] = 12.5
        elif ptype == "boolean":
            payload[key] = bool(prop.get("default", True))
        elif ptype == "array":
            payload[key] = []
        elif ptype == "object":
            payload[key] = {}
    return payload


def smoke_test_fastapi_app(
    base_url: str,
    *,
    client: Any = None,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Runs an end-to-end HTTP smoke test against a live FastAPI app (or injected httpx/TestClient).

    Verifies:
    1. ``/openapi.json`` loads and contains NO doubled path prefixes.
    2. ``GET /api/health`` (if declared) returns 200.
    3. Auth flow (if register/login/me exist): register -> login -> me (200) + bad token (401/403).
    4. First CRUD collection route (if declared): POST -> GET -> PUT/PATCH -> DELETE.
    """
    import uuid
    import httpx

    tag = uuid.uuid4().hex[:8]
    root_url = base_url.rstrip("/")
    checks: list[dict[str, Any]] = []
    owns_client = client is None
    http = client or httpx.Client(base_url=root_url, timeout=timeout_seconds)

    def _record(name: str, passed: bool, detail: str, *, status_code: Optional[int] = None) -> None:
        checks.append({
            "name": name,
            "passed": bool(passed),
            "status_code": status_code,
            "detail": detail,
        })

    def _req(method: str, path: str, **kwargs: Any) -> Any:
        target = path if owns_client else f"{root_url}{path}"
        if owns_client:
            return http.request(method, target, **kwargs)
        # Support Starlette/FastAPI TestClient (relative paths) and MockTransport clients
        try:
            return http.request(method, path, **kwargs)
        except httpx.UnsupportedProtocol:
            return http.request(method, target, **kwargs)

    double_prefix_paths: list[str] = []
    openapi_paths: dict[str, Any] = {}
    schemas_map: dict[str, Any] = {}
    try:
        try:
            oa_resp = _req("GET", "/openapi.json")
        except Exception as exc:
            _record("openapi_reachable", False, f"Failed to reach /openapi.json: {exc}")
            return {
                "passed": False,
                "base_url": root_url,
                "checks": checks,
                "failed": [c for c in checks if not c["passed"]],
                "double_prefix_paths": [],
                "openapi_paths": [],
            }

        if oa_resp.status_code != 200:
            _record("openapi_reachable", False, f"/openapi.json returned HTTP {oa_resp.status_code}", status_code=oa_resp.status_code)
            return {
                "passed": False,
                "base_url": root_url,
                "checks": checks,
                "failed": [c for c in checks if not c["passed"]],
                "double_prefix_paths": [],
                "openapi_paths": [],
            }

        oa_data = oa_resp.json()
        openapi_paths = oa_data.get("paths") if isinstance(oa_data.get("paths"), dict) else {}
        schemas_map = ((oa_data.get("components") or {}).get("schemas")) or {}
        _record("openapi_reachable", True, f"Loaded {len(openapi_paths)} OpenAPI path(s)", status_code=200)

        for route_path in sorted(openapi_paths.keys()):
            dup = _has_duplicated_route_prefix(route_path)
            if dup:
                double_prefix_paths.append(route_path)
        _record(
            "openapi_no_double_prefixes",
            not double_prefix_paths,
            (
                "No doubled route prefixes detected in OpenAPI schema"
                if not double_prefix_paths
                else f"Doubled route prefix(es) in OpenAPI: {', '.join(double_prefix_paths[:8])}"
            ),
        )

        # Health endpoint
        if "/api/health" in openapi_paths and "get" in {k.lower() for k in openapi_paths["/api/health"]}:
            hr = _req("GET", "/api/health")
            _record("health_check", hr.status_code == 200, f"GET /api/health -> HTTP {hr.status_code}", status_code=hr.status_code)

        # Helper to extract JSON request schema for (path, method)
        def _req_schema(path: str, method: str) -> dict[str, Any]:
            ops = {k.lower(): v for k, v in (openapi_paths.get(path) or {}).items() if isinstance(v, dict)}
            op = ops.get(method.lower()) or {}
            content = ((op.get("requestBody") or {}).get("content")) or {}
            j_entry = content.get("application/json") or {}
            return j_entry.get("schema") or {}

        def _has_op(path: str, method: str) -> bool:
            return method.lower() in {k.lower() for k in (openapi_paths.get(path) or {})}

        # Auth flow: register -> login -> me -> bad token check
        auth_headers: dict[str, str] = {}
        reg_path = next((p for p in ("/api/auth/register", "/auth/register") if _has_op(p, "POST")), None)
        login_path = next((p for p in ("/api/auth/login", "/auth/login") if _has_op(p, "POST")), None)
        me_path = next((p for p in ("/api/auth/me", "/auth/me") if _has_op(p, "GET")), None)

        if reg_path and login_path:
            reg_payload = _build_synthetic_openapi_payload(_req_schema(reg_path, "POST"), schemas_map, tag)
            reg_resp = _req("POST", reg_path, json=reg_payload)
            _record(
                "auth_register",
                reg_resp.status_code in (200, 201),
                f"POST {reg_path} -> HTTP {reg_resp.status_code}",
                status_code=reg_resp.status_code,
            )
            login_payload = {
                k: v
                for k, v in _build_synthetic_openapi_payload(_req_schema(login_path, "POST"), schemas_map, tag).items()
            }
            for k in list(login_payload.keys()):
                if k in reg_payload:
                    login_payload[k] = reg_payload[k]
            login_resp = _req("POST", login_path, json=login_payload)
            token: Optional[str] = None
            if login_resp.status_code == 200:
                try:
                    ldata = login_resp.json()
                    token = ldata.get("access_token") or ldata.get("token")
                except Exception:
                    token = None
            _record(
                "auth_login",
                login_resp.status_code == 200 and bool(token),
                f"POST {login_path} -> HTTP {login_resp.status_code}" + (" (token issued)" if token else " (no token)"),
                status_code=login_resp.status_code,
            )
            if token:
                auth_headers = {"Authorization": f"Bearer {token}"}
            if me_path:
                if auth_headers:
                    me_ok = _req("GET", me_path, headers=auth_headers)
                    _record(
                        "auth_me_valid_token",
                        me_ok.status_code == 200,
                        f"GET {me_path} (valid token) -> HTTP {me_ok.status_code}",
                        status_code=me_ok.status_code,
                    )
                me_bad = _req("GET", me_path, headers={"Authorization": "Bearer invalid.smoke.token"})
                _record(
                    "auth_me_invalid_token",
                    me_bad.status_code in (401, 403),
                    f"GET {me_path} (invalid token) -> HTTP {me_bad.status_code} (expected 401/403, not 500)",
                    status_code=me_bad.status_code,
                )

        # CRUD round-trip on first non-auth collection endpoint
        crud_col = next(
            (
                p
                for p in sorted(openapi_paths.keys())
                if "{" not in p
                and "/auth" not in p.lower()
                and "health" not in p.lower()
                and _has_op(p, "POST")
                and _has_op(p, "GET")
                and not _has_duplicated_route_prefix(p)
            ),
            None,
        )
        if crud_col:
            create_body = _build_synthetic_openapi_payload(_req_schema(crud_col, "POST"), schemas_map, tag)
            cr = _req("POST", crud_col, json=create_body, headers=auth_headers)
            created_id: Any = None
            if cr.status_code in (200, 201):
                try:
                    c_json = cr.json()
                    if isinstance(c_json, dict):
                        created_id = c_json.get("id")
                except Exception:
                    created_id = None
            _record(
                "crud_create",
                cr.status_code in (200, 201),
                f"POST {crud_col} -> HTTP {cr.status_code}",
                status_code=cr.status_code,
            )
            gr = _req("GET", crud_col, headers=auth_headers)
            _record(
                "crud_list",
                gr.status_code == 200,
                f"GET {crud_col} -> HTTP {gr.status_code}",
                status_code=gr.status_code,
            )
            item_tpl = next(
                (p for p in sorted(openapi_paths.keys()) if re.match(rf"^{re.escape(crud_col)}/\{{[^}}]+\}}$", p)),
                None,
            )
            if created_id is not None and item_tpl:
                item_path = re.sub(r"\{[^}]+\}", str(created_id), item_tpl, count=1)
                if _has_op(item_tpl, "PUT") or _has_op(item_tpl, "PATCH"):
                    upd_method = "PUT" if _has_op(item_tpl, "PUT") else "PATCH"
                    upd_body = _build_synthetic_openapi_payload(_req_schema(item_tpl, upd_method), schemas_map, f"{tag}u")
                    ur = _req(upd_method, item_path, json=upd_body or create_body, headers=auth_headers)
                    _record(
                        "crud_update",
                        ur.status_code in (200, 204),
                        f"{upd_method} {item_path} -> HTTP {ur.status_code}",
                        status_code=ur.status_code,
                    )
                if _has_op(item_tpl, "DELETE"):
                    dr = _req("DELETE", item_path, headers=auth_headers)
                    _record(
                        "crud_delete",
                        dr.status_code in (200, 204),
                        f"DELETE {item_path} -> HTTP {dr.status_code}",
                        status_code=dr.status_code,
                    )
    finally:
        if owns_client:
            http.close()

    failed = [c for c in checks if not c["passed"]]
    return {
        "passed": not failed,
        "base_url": root_url,
        "checks": checks,
        "failed": failed,
        "double_prefix_paths": double_prefix_paths,
        "openapi_paths": sorted(openapi_paths.keys()),
    }


_AUTH_TOKEN_KEYS = frozenset({"token", "access_token", "auth_token", "authToken", "jwt", "jwt_token"})


def _find_frontend_contract_issues(files: dict[str, str]) -> list[str]:
    """Detects common generated React frontend bugs before preview runtime."""
    issues: list[str] = []
    fe_js: dict[str, str] = {}
    for p, c in sorted((files or {}).items()):
        norm = str(p).replace("\\", "/")
        low = norm.lower()
        if low.startswith("backend/") or "node_modules/" in low:
            continue
        if Path(low).suffix in (".js", ".jsx", ".ts", ".tsx"):
            fe_js[norm] = c or ""
    if not fe_js:
        return issues

    # 1. localStorage auth token key mismatch (e.g. AppContext sets 'token', api.js reads 'access_token')
    token_keys_by_file: dict[str, set[str]] = {}
    for p, src in fe_js.items():
        found = set(
            re.findall(
                r"""localStorage\.(?:getItem|setItem|removeItem)\s*\(\s*['"](token|access_token|auth_token|authToken|jwt|jwt_token)['"]""",
                src,
            )
        )
        if found:
            token_keys_by_file[p] = found
    all_token_keys = set().union(*token_keys_by_file.values()) if token_keys_by_file else set()
    if len(all_token_keys) > 1:
        summary = ", ".join(f"{p} ({sorted(ks)})" for p, ks in sorted(token_keys_by_file.items())[:4])
        issues.append(
            f"Inconsistent localStorage auth token keys {sorted(all_token_keys)} across {summary}. Use one key everywhere (e.g., 'access_token')."
        )

    # 2. Escaped literal <Link>/<NavLink> text rendered to satisfy static nav analyzers
    for p, src in fe_js.items():
        if re.search(r"&lt;\s*/?\s*(?:Link|NavLink)\b", src):
            issues.append(f"{p}: renders literal escaped '&lt;Link&gt;'/'&lt;NavLink&gt;' text instead of real navigation elements.")

    # 3. Hidden <form onSubmit=...> (inputs/submit button outside form so Add/Submit does nothing)
    for p, src in fe_js.items():
        if re.search(
            r"""<form\b[^>]*onSubmit\s*=[^>]*className\s*=\s*['"][^'"]*\bhidden\b[^'"]*['"]"""
            r"""|<form\b[^>]*className\s*=\s*['"][^'"]*\bhidden\b[^'"]*['"][^>]*onSubmit\s*=""",
            src,
            re.IGNORECASE,
        ):
            issues.append(f"{p}: contains a hidden <form onSubmit=...> — keep inputs and submit button inside the visible <form>.")

    # 4. authService.login / register object-vs-positional parameter mismatch
    auth_param_style: dict[str, tuple[str, int, str]] = {}
    for p, src in fe_js.items():
        if "service" not in p.lower() and "/api." not in f"/{p.lower()}":
            continue
        for fn_name in ("login", "register"):
            m_obj = re.search(rf"""\b(?:async\s+)?{fn_name}\s*\(\s*\{{([^}}]*)\}}\s*\)""", src)
            m_pos = re.search(rf"""\b(?:async\s+)?{fn_name}\s*\(\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\s*\)""", src)
            if m_obj:
                auth_param_style[fn_name] = ("object", 1, p)
            elif m_pos:
                argc = len([x for x in m_pos.group(1).split(",") if x.strip()])
                auth_param_style[fn_name] = ("positional", argc, p)
    for p, src in fe_js.items():
        for fn_name, (style, argc, def_file) in auth_param_style.items():
            for cm in re.finditer(rf"""\bauthService\.{fn_name}\s*\(([^)]*)\)""", src):
                arg_str = cm.group(1).strip()
                if not arg_str:
                    continue
                is_obj_call = arg_str.startswith("{") or arg_str in ("formData", "credentials", "payload", "data")
                is_multi_arg = "," in arg_str and not arg_str.startswith("{")
                if style == "positional" and is_obj_call and not is_multi_arg:
                    issues.append(
                        f"{p}: calls authService.{fn_name}({arg_str}) with an object, but {def_file} expects {argc} positional argument(s)."
                    )
                elif style == "object" and is_multi_arg:
                    issues.append(
                        f"{p}: calls authService.{fn_name}({arg_str}) with positional arguments, but {def_file} expects an object parameter."
                    )

    # 4b. AppContext / AuthContext login & register object-vs-positional parameter mismatch
    ctx_auth_style: dict[str, tuple[str, int, str]] = {}
    ctx_auth_files: set[str] = set()
    for p, src in fe_js.items():
        if "context" not in p.lower() or "createContext" not in src:
            continue
        ctx_auth_files.add(p)
        for fn_name in ("login", "register"):
            m_obj = re.search(
                rf"""\b(?:const|let|var)\s+{fn_name}\s*=\s*(?:async\s*)?\(\s*\{{([^}}]*)\}}\s*\)\s*=>"""
                rf"""|\bfunction\s+{fn_name}\s*\(\s*\{{([^}}]*)\}}\s*\)"""
                rf"""|\b(?:const|let|var)\s+{fn_name}\s*=\s*(?:async\s*)?\(\s*(?:credentials|userData|payload|data|formData)\s*\)\s*=>"""
                rf"""|\bfunction\s+{fn_name}\s*\(\s*(?:credentials|userData|payload|data|formData)\s*\)""",
                src,
            )
            m_pos = re.search(
                rf"""\b(?:const|let|var)\s+{fn_name}\s*=\s*(?:async\s*)?\(\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\s*\)\s*=>"""
                rf"""|\bfunction\s+{fn_name}\s*\(\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\s*\)""",
                src,
            )
            if m_obj:
                ctx_auth_style[fn_name] = ("object", 1, p)
            elif m_pos:
                params_raw = m_pos.group(1) or m_pos.group(2) or ""
                argc = len([x for x in params_raw.split(",") if x.strip()])
                ctx_auth_style[fn_name] = ("positional", argc, p)
    for p, src in fe_js.items():
        if p in ctx_auth_files:
            continue
        for fn_name, (style, argc, def_file) in ctx_auth_style.items():
            # Only check files that actually consume `fn_name` from a React auth/app context
            if not re.search(
                rf"""const\s*\{{[^}}]*\b{fn_name}\b[^}}]*\}}\s*=\s*(?:use(?:App|Auth)(?:Context)?\s*\(|useContext\s*\(\s*(?:App|Auth)Context\s*\))""",
                src,
            ):
                continue
            for cm in re.finditer(rf"""(?<![.\w]){fn_name}\s*\(([^)]*)\)""", src):
                prefix = src[max(0, cm.start() - 24):cm.start()]
                if re.search(r"\b(?:function|const|let|var)\s+$", prefix):
                    continue
                arg_str = cm.group(1).strip()
                if not arg_str:
                    continue
                is_obj_call = arg_str.startswith("{") or arg_str in ("formData", "credentials", "payload", "data")
                is_multi_arg = "," in arg_str and not arg_str.startswith("{")
                if style == "positional" and is_obj_call and not is_multi_arg:
                    issues.append(
                        f"{p}: calls context {fn_name}({arg_str}) with an object, but {def_file} expects {argc} positional argument(s)."
                    )
                elif style == "object" and is_multi_arg:
                    issues.append(
                        f"{p}: calls context {fn_name}({arg_str}) with positional arguments, but {def_file} expects an object parameter."
                    )

    # 5. AuthContext missing `token` export when App/ProtectedRoute consumes `{ token }`
    ctx_provides_token = True
    ctx_file: Optional[str] = None
    for p, src in fe_js.items():
        if "context" in p.lower() and re.search(r"Provider\s+value\s*=\s*\{\{([^}]*)\}\}", src):
            m_val = re.search(r"Provider\s+value\s*=\s*\{\{([^}]*)\}\}", src)
            if m_val and "login" in m_val.group(1) and "logout" in m_val.group(1):
                ctx_file = p
                if not re.search(r"\btoken\b", m_val.group(1)):
                    ctx_provides_token = False
    if ctx_file and not ctx_provides_token:
        consumers = [
            p for p, src in fe_js.items()
            if p != ctx_file and re.search(r"const\s*\{[^}]*\btoken\b[^}]*\}\s*=\s*use(?:App|Auth)\s*\(", src)
        ]
        if consumers:
            issues.append(
                f"{ctx_file}: Provider value omits 'token', but {', '.join(consumers[:3])} destructures 'token' from context."
            )

    # 6. FastAPI OAuth2PasswordRequestForm login vs JSON frontend login request mismatch
    oauth_form_login_files: list[str] = []
    for p, c in sorted((files or {}).items()):
        norm = str(p).replace("\\", "/")
        if not norm.lower().endswith(".py") or "/tests/" in f"/{norm.lower()}":
            continue
        src = c or ""
        if "OAuth2PasswordRequestForm" in src and re.search(
            r"""@\w+\.post\s*\(\s*["'][^"']*login[^"']*["'][\s\S]{0,240}OAuth2PasswordRequestForm""",
            src,
            re.IGNORECASE,
        ):
            oauth_form_login_files.append(norm)
    if oauth_form_login_files:
        uses_form_encoded = any(
            re.search(r"URLSearchParams|FormData|x-www-form-urlencoded", src, re.IGNORECASE)
            for src in fe_js.values()
        )
        fe_login_callers = [
            p for p, src in fe_js.items()
            if re.search(r"""['"][^'"]*/auth/login['"]""", src, re.IGNORECASE)
        ]
        if fe_login_callers and not uses_form_encoded:
            issues.append(
                f"{', '.join(oauth_form_login_files[:2])}: POST login uses OAuth2PasswordRequestForm (form-data), "
                f"but {', '.join(fe_login_callers[:2])} sends JSON. Use a JSON Pydantic LoginRequest {{ email, password }}."
            )

    # 7. Double `.data` unwrapping when services/api.* already returns `response.data`
    unwrapped_service_methods: dict[tuple[str, str], str] = {}
    wrapped_scalar_params: dict[tuple[str, str], tuple[int, str, str]] = {}
    for p, src in fe_js.items():
        if "service" not in p.lower() and "/api." not in f"/{p.lower()}":
            continue
        for obj_m in re.finditer(
            r"""export\s+const\s+([A-Za-z_]\w*(?:Service|API|Api))\s*=\s*\{""",
            src,
        ):
            obj_name = obj_m.group(1)
            start = obj_m.end()
            depth = 1
            pos = start
            while pos < len(src) and depth > 0:
                ch = src[pos]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                pos += 1
            body = src[start : max(start, pos - 1)]
            # Parse top-level async/sync methods inside the exported service object
            m_depth = 0
            for m_head in re.finditer(
                r"""\b(?:async\s+)?([A-Za-z_]\w*)\s*\(([^)]*)\)\s*\{""",
                body,
            ):
                # Ensure method header is at object depth 0
                prefix_segment = body[: m_head.start()]
                m_depth = prefix_segment.count("{") - prefix_segment.count("}")
                if m_depth != 0:
                    continue
                fn_name = m_head.group(1)
                raw_params = [
                    x.strip().split("=", 1)[0].strip()
                    for x in m_head.group(2).split(",")
                    if x.strip()
                ]
                m_start = m_head.end()
                b_depth = 1
                b_pos = m_start
                while b_pos < len(body) and b_depth > 0:
                    ch = body[b_pos]
                    if ch == "{":
                        b_depth += 1
                    elif ch == "}":
                        b_depth -= 1
                    b_pos += 1
                fn_body = body[m_start : max(m_start, b_pos - 1)]
                if re.search(r"""\breturn\s+(?:response|res|resp|r)\.data\b""", fn_body):
                    unwrapped_service_methods[(obj_name, fn_name)] = p
                # 8. Detect methods that wrap a scalar parameter in `{ param }` when calling axios/api
                for p_idx, p_name in enumerate(raw_params):
                    if not re.fullmatch(r"[A-Za-z_]\w*", p_name):
                        continue
                    if re.search(
                        rf"""\b(?:api|axios)\.(?:post|put|patch)\s*\([^,]+,\s*\{{\s*{re.escape(p_name)}\s*\}}\s*[,)]""",
                        fn_body,
                    ):
                        wrapped_scalar_params[(obj_name, fn_name)] = (p_idx, p_name, p)
                        break

    seen_fe_contract: set[str] = set()
    for p, src in fe_js.items():
        if unwrapped_service_methods:
            for m_call in re.finditer(
                r"""\b(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*await\s+([A-Za-z_]\w*(?:Service|API|Api))\.([A-Za-z_]\w*)\s*\(""",
                src,
            ):
                var_name, obj_name, fn_name = m_call.group(1), m_call.group(2), m_call.group(3)
                def_file = unwrapped_service_methods.get((obj_name, fn_name))
                if not def_file:
                    continue
                tail = src[m_call.end() : m_call.end() + 450]
                if re.search(rf"""(?<![.\w]){re.escape(var_name)}\.data\b""", tail):
                    msg = (
                        f"{p}: reads '{var_name}.data' after '{obj_name}.{fn_name}()', "
                        f"but {def_file} already returns 'response.data' (double unwrapping)."
                    )
                    if msg not in seen_fe_contract:
                        seen_fe_contract.add(msg)
                        issues.append(msg)

        if wrapped_scalar_params:
            for (obj_name, fn_name), (p_idx, p_name, def_file) in wrapped_scalar_params.items():
                for m_call in re.finditer(
                    rf"""\b{re.escape(obj_name)}\.{re.escape(fn_name)}\s*\(([^)]*)\)""",
                    src,
                ):
                    raw_args = m_call.group(1).strip()
                    if not raw_args:
                        continue
                    # Split top-level args (respecting nested braces)
                    args_list: list[str] = []
                    cur: list[str] = []
                    brace_lvl = 0
                    for ch in raw_args:
                        if ch == "{":
                            brace_lvl += 1
                        elif ch == "}":
                            brace_lvl = max(0, brace_lvl - 1)
                        elif ch == "," and brace_lvl == 0:
                            args_list.append("".join(cur).strip())
                            cur = []
                            continue
                        cur.append(ch)
                    if cur:
                        args_list.append("".join(cur).strip())
                    if p_idx < len(args_list):
                        arg_val = args_list[p_idx]
                        if re.match(rf"""^\{{\s*{re.escape(p_name)}(?:\s*[:}}])""", arg_val):
                            msg = (
                                f"{p}: passes object '{arg_val}' to '{obj_name}.{fn_name}()', "
                                f"but {def_file} already wraps '{p_name}' in '{{ {p_name} }}'."
                            )
                            if msg not in seen_fe_contract:
                                seen_fe_contract.add(msg)
                                issues.append(msg)

    return issues


def _find_css_syntax_issues(files: dict[str, str]) -> list[str]:
    """Detects CSS syntax errors (unbalanced braces, comma instead of unit/semicolon) before Vite runs."""
    issues: list[str] = []
    for p, content in sorted((files or {}).items()):
        norm = str(p).replace("\\", "/")
        if not norm.lower().endswith(".css") or "node_modules/" in norm.lower():
            continue
        raw = content or ""
        stripped = re.sub(r"/\*[\s\S]*?\*/", "", raw)
        # 1. Balanced braces check
        depth = 0
        for ch in stripped:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    issues.append(f"{norm}: unexpected closing brace '}}'.")
                    break
        if depth > 0:
            issues.append(f"{norm}: {depth} unclosed '{{' brace(s).")
        # 2. Catch missing unit/semicolon typo like `font-size: 0.8, color: var(--danger);`
        for lineno, line in enumerate((raw or "").splitlines(), start=1):
            clean_line = re.sub(r"/\*.*?\*/", "", line)
            if re.search(
                r"\b(?:font-size|line-height|width|height|padding|margin|gap|border-radius|top|left|right|bottom)\s*:\s*-?\d+(?:\.\d+)?\s*,\s*[a-z-]+\s*:",
                clean_line,
                re.IGNORECASE,
            ):
                issues.append(f"{norm}:{lineno}: invalid CSS separator ',' instead of unit/';' -> `{line.strip()[:90]}`")
    return issues


def _find_python_framework_compat_issues(files: dict[str, str]) -> list[str]:
    """Detects recurring Python/FastAPI/Pydantic/passlib compatibility bugs before container run."""
    issues: list[str] = []
    req_paths = [p for p in sorted(files) if Path(p).name.lower() == "requirements.txt"]
    uses_pydantic_v2 = any(
        Path(p).name.lower() == "requirements.txt"
        and re.search(r"^\s*pydantic(?:\[[^\]]*\])?(?:\s*==\s*2\.|\s*>=\s*2\b)", files.get(p) or "", re.MULTILINE | re.IGNORECASE)
        for p in req_paths
    )
    for req_path in req_paths:
        req_text = files.get(req_path) or ""
        if re.search(r"^\s*passlib(?:\[[^\]]*\])?(?:[=<>!~].*)?$", req_text, re.MULTILINE | re.IGNORECASE):
            m_bc = re.search(r"^\s*bcrypt\s*([=<>!~][^\s#]*)?", req_text, re.MULTILINE | re.IGNORECASE)
            spec = (m_bc.group(1) or "").strip() if m_bc else ""
            if not (re.match(r"^==\s*(?:3\.|4\.0\.)", spec) or re.match(r"^<\s*4\.1\b", spec)):
                issues.append(
                    f"{req_path}: passlib with unpinned/incompatible bcrypt (pin 'bcrypt==4.0.1' or switch to direct bcrypt)"
                )

    for p in sorted(files):
        if not p.endswith(".py"):
            continue
        low_p = p.lower().replace("\\", "/")
        fn = Path(low_p).name
        if "/tests/" in f"/{low_p}" or fn.startswith("test_") or fn.endswith("_test.py"):
            continue
        src = files.get(p) or ""
        try:
            tree = ast.parse(src, filename=p)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                is_pydantic = any(
                    (isinstance(b, ast.Name) and b.id == "BaseModel")
                    or (isinstance(b, ast.Attribute) and b.attr == "BaseModel")
                    for b in node.bases
                )
                if not is_pydantic:
                    continue
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        if stmt.target.id in _PYDANTIC_SHADOWED_FIELDS:
                            issues.append(
                                f"{p}:{stmt.lineno}: Pydantic field '{stmt.target.id}' on {node.name} shadows BaseModel attribute"
                            )
                    if uses_pydantic_v2 and isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
                        for c_stmt in stmt.body:
                            if isinstance(c_stmt, ast.Assign) and any(
                                isinstance(t, ast.Name) and t.id == "orm_mode" for t in c_stmt.targets
                            ):
                                issues.append(
                                    f"{p}:{c_stmt.lineno}: '{node.name}.Config.orm_mode' is Pydantic v1; use `model_config = ConfigDict(from_attributes=True)`"
                                )
            elif uses_pydantic_v2 and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "from_orm":
                    issues.append(
                        f"{p}:{node.lineno}: `.from_orm()` is Pydantic v1; use `.model_validate()`"
                    )

    # Detect delete_* service functions that return None (no return statement) while a router checks `if not delete_*(...)`
    none_returning_deletes: set[str] = set()
    for p in sorted(files):
        if not p.endswith(".py") or "/services/" not in f"/{p.lower().replace(chr(92), '/')}":
            continue
        try:
            tree = ast.parse(files.get(p) or "", filename=p)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("delete_"):
                has_return_val = any(isinstance(sub, ast.Return) and sub.value is not None for sub in ast.walk(node))
                if not has_return_val:
                    none_returning_deletes.add(node.name)

    if none_returning_deletes:
        for p in sorted(files):
            if not p.endswith(".py") or "/routers/" not in f"/{p.lower().replace(chr(92), '/')}":
                continue
            src = files.get(p) or ""
            for fn_name in sorted(none_returning_deletes):
                if re.search(
                    rf"""\b([A-Za-z_]\w*)\s*=\s*{re.escape(fn_name)}\s*\([^)]*\)[\s\S]{{0,120}}\bif\s+not\s+\1\b""",
                    src,
                ):
                    issues.append(
                        f"{p}: checks truthiness of `{fn_name}(...)`, which returns None — return `True` after commit so DELETE doesn't return 404."
                    )
    return issues


_VALIDATED_PY_FRAMEWORK_MODULES = frozenset({
    "fastapi",
    "fastapi.middleware.cors",
    "fastapi.responses",
    "fastapi.security",
    "fastapi.encoders",
    "starlette.middleware.cors",
    "starlette.responses",
    "starlette.status",
    "sqlalchemy",
    "sqlalchemy.orm",
    "pydantic",
    "pydantic_settings",
})
_FASTAPI_FALLBACK_EXPORTS = frozenset({
    "APIRouter", "BackgroundTasks", "Body", "Cookie", "Depends", "FastAPI",
    "File", "Form", "HTTPException", "Header", "Path", "Query", "Request",
    "Response", "Security", "UploadFile", "WebSocket", "WebSocketDisconnect",
    "WebSocketException", "status",
})


@lru_cache(maxsize=32)
def _get_framework_module_exports(module_name: str) -> tuple[Optional[frozenset[str]], bool]:
    """Returns (export_names, has_dynamic_getattr) for known backend framework modules."""
    try:
        mod = importlib.import_module(module_name)
    except Exception:
        if module_name == "fastapi":
            return _FASTAPI_FALLBACK_EXPORTS, False
        return None, True
    syms = {s for s in dir(mod) if not s.startswith("_")}
    if hasattr(mod, "__path__"):
        try:
            syms |= {info.name for info in pkgutil.iter_modules(mod.__path__)}
        except Exception:
            pass
    return frozenset(syms), bool(hasattr(mod, "__getattr__"))


def _suggest_symbol(name: str, exports: frozenset[str]) -> Optional[str]:
    low_map = {s.lower(): s for s in exports}
    if name.lower() in low_map:
        return low_map[name.lower()]
    matches = difflib.get_close_matches(name.lower(), list(low_map.keys()), n=1, cutoff=0.72)
    return low_map[matches[0]] if matches else None


def _check_call_kwargs(
    call_node: ast.Call,
    args_spec: ast.arguments,
    *,
    drop_first_param: bool,
    source_path: str,
    call_label: str,
    target_mod: str,
) -> list[str]:
    """Checks keyword arguments passed in call_node against target function/method signature."""
    if not call_node.keywords:
        return []
    # Skip if target accepts **kwargs or caller unpacks **mapping
    if args_spec.kwarg is not None:
        return []
    if any(kw.arg is None for kw in call_node.keywords):
        return []
    pos_args = list(args_spec.args)
    if drop_first_param and pos_args:
        pos_args = pos_args[1:]
    allowed_order = [a.arg for a in pos_args] + [a.arg for a in args_spec.kwonlyargs]
    allowed_set = set(allowed_order)
    errs: list[str] = []
    for kw in call_node.keywords:
        if kw.arg and kw.arg not in allowed_set:
            expected = ", ".join(allowed_order) if allowed_order else "none"
            errs.append(
                f"{source_path}: {call_label}({kw.arg}=...) does not match parameter(s) ({expected}) in {target_mod}"
            )
    return errs


def _find_python_cross_file_mismatches(files: dict[str, str]) -> list[str]:
    """AST-based check for missing functions/methods, framework import typos, and kwarg mismatches."""
    py_norm: dict[str, str] = {}
    for p, c in files.items():
        if p.endswith(".py"):
            py_norm[p.replace("\\", "/").lstrip("/")] = c or ""
    if not py_norm:
        return []
    py_set = set(py_norm.keys())

    roots: set[str] = {""}
    for p in py_set:
        parts = p.split("/")
        if len(parts) >= 2 and parts[0].lower() in ("backend", "src", "api", "server"):
            roots.add(parts[0] + "/")
            if len(parts) >= 3 and parts[1].lower() == "src":
                roots.add(f"{parts[0]}/src/")

    def _resolve_mod_file(base_rel: str) -> Optional[str]:
        norm = base_rel.strip("/")
        if not norm:
            return None
        for root in roots:
            cand = f"{root}{norm}"
            if f"{cand}.py" in py_set:
                return f"{cand}.py"
            if f"{cand}/__init__.py" in py_set:
                return f"{cand}/__init__.py"
        return None

    def _resolve_rel_dir(file_path: str, level: int) -> Optional[str]:
        parts = file_path.split("/")[:-1]
        up = max(level - 1, 0)
        if up > len(parts):
            return None
        return "/".join(parts[: len(parts) - up]) if up else "/".join(parts)

    trees: dict[str, ast.Module] = {}
    mod_exports: dict[str, set[str]] = {}
    mod_dynamic: dict[str, bool] = {}
    mod_func_sigs: dict[str, dict[str, ast.arguments]] = {}
    mod_classes: dict[str, dict[str, dict[str, Any]]] = {}

    for p, src in py_norm.items():
        try:
            tree = ast.parse(src, filename=p)
        except SyntaxError:
            continue
        trees[p] = tree
        exports: set[str] = set()
        has_dynamic = False
        func_sigs: dict[str, ast.arguments] = {}
        classes: dict[str, dict[str, Any]] = {}

        def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
            names: set[str] = set()
            for dec in node.decorator_list:
                if isinstance(dec, ast.Name):
                    names.add(dec.id)
                elif isinstance(dec, ast.Attribute):
                    names.add(dec.attr)
            return names

        def _collect_exports(stmts: list[ast.stmt]) -> None:
            nonlocal has_dynamic
            for node in stmts:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    exports.add(node.name)
                    if node.name in func_sigs:
                        func_sigs.pop(node.name, None)  # overloaded/redefined; avoid false positive
                    else:
                        func_sigs[node.name] = node.args
                    if node.name in ("__getattr__", "__getattribute__"):
                        has_dynamic = True
                elif isinstance(node, ast.ClassDef):
                    exports.add(node.name)
                    methods: set[str] = set()
                    method_sigs: dict[str, tuple[ast.arguments, set[str]]] = {}
                    cls_dynamic = False
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            methods.add(item.name)
                            decs = _decorator_names(item)
                            if item.name in method_sigs:
                                method_sigs.pop(item.name, None)
                            else:
                                method_sigs[item.name] = (item.args, decs)
                            if item.name in ("__getattr__", "__getattribute__"):
                                cls_dynamic = True
                        elif isinstance(item, ast.Assign):
                            for t in item.targets:
                                if isinstance(t, ast.Name):
                                    methods.add(t.id)
                        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                            methods.add(item.target.id)
                    bases: list[str] = []
                    for b in node.bases:
                        if isinstance(b, ast.Name):
                            bases.append(b.id)
                        else:
                            cls_dynamic = True
                    classes[node.name] = {
                        "methods": methods,
                        "method_sigs": method_sigs,
                        "bases": bases,
                        "dynamic": cls_dynamic,
                    }
                elif isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            exports.add(t.id)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    exports.add(node.target.id)
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name == "*":
                            has_dynamic = True
                        else:
                            exports.add(alias.asname or alias.name)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        exports.add(alias.asname or alias.name.split(".", 1)[0])
                elif isinstance(node, ast.If):
                    _collect_exports(node.body)
                    _collect_exports(node.orelse)
                elif isinstance(node, ast.Try):
                    _collect_exports(node.body)
                    for h in node.handlers:
                        _collect_exports(h.body)
                    _collect_exports(node.orelse)
                    _collect_exports(node.finalbody)
                elif isinstance(node, ast.With):
                    _collect_exports(node.body)
                elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                    if isinstance(node.value.func, ast.Name) and node.value.func.id in ("exec", "globals"):
                        has_dynamic = True

        _collect_exports(tree.body)
        mod_exports[p] = exports
        mod_dynamic[p] = has_dynamic
        mod_func_sigs[p] = func_sigs
        mod_classes[p] = classes

    def _resolve_class_methods(mod_path: str, cls_name: str, _visited: Optional[set[tuple[str, str]]] = None) -> tuple[set[str], bool]:
        visited = _visited or set()
        key = (mod_path, cls_name)
        if key in visited:
            return set(), False
        visited.add(key)
        cinfo = mod_classes.get(mod_path, {}).get(cls_name)
        if not cinfo:
            return set(), True
        if cinfo["dynamic"]:
            return set(cinfo["methods"]), True
        all_methods = set(cinfo["methods"])
        for base in cinfo["bases"]:
            if base == "object":
                continue
            if base in mod_classes.get(mod_path, {}):
                bm, bdyn = _resolve_class_methods(mod_path, base, visited)
                if bdyn:
                    return all_methods, True
                all_methods |= bm
            else:
                return all_methods, True
        return all_methods, False

    def _add_issue(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            issues.append(msg)

    issues: list[str] = []
    seen: set[str] = set()

    for p, tree in sorted(trees.items()):
        low_p = p.lower()
        if "/tests/" in f"/{low_p}" or Path(low_p).name.startswith("test_") or Path(low_p).name.endswith("_test.py"):
            continue
        mod_aliases: dict[str, str] = {}
        cls_aliases: dict[str, tuple[str, str]] = {}
        func_aliases: dict[str, tuple[str, str]] = {}

        try_import_nodes: set[ast.AST] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.ImportFrom):
                        try_import_nodes.add(sub)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = _resolve_mod_file(alias.name.replace(".", "/"))
                    if resolved:
                        mod_aliases[alias.asname or alias.name] = resolved
            elif isinstance(node, ast.ImportFrom):
                if (node.level or 0) > 0:
                    base_dir = _resolve_rel_dir(p, node.level)
                    if base_dir is None:
                        continue
                    rel_mod = f"{base_dir}/{node.module.replace('.', '/')}" if node.module else base_dir
                    resolved_mod = _resolve_mod_file(rel_mod)
                else:
                    rel_mod = node.module.replace(".", "/") if node.module else ""
                    resolved_mod = _resolve_mod_file(rel_mod) if rel_mod else None
                in_try = node in try_import_nodes
                if (
                    not resolved_mod
                    and not (node.level or 0)
                    and not in_try
                    and node.module in _VALIDATED_PY_FRAMEWORK_MODULES
                ):
                    fw_exports, fw_has_getattr = _get_framework_module_exports(node.module)
                    if fw_exports is not None:
                        fw_mod = None
                        if fw_has_getattr:
                            try:
                                fw_mod = importlib.import_module(node.module)
                            except Exception:
                                fw_mod = None
                        for alias in node.names:
                            if alias.name == "*":
                                continue
                            if alias.name in fw_exports:
                                continue
                            if fw_has_getattr and fw_mod is not None and hasattr(fw_mod, alias.name):
                                continue
                            suggestion = _suggest_symbol(alias.name, fw_exports)
                            hint = f" (did you mean '{suggestion}'?)" if suggestion else ""
                            _add_issue(f"{p}: cannot import '{alias.name}' from '{node.module}'{hint}")
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local = alias.asname or alias.name
                    if resolved_mod:
                        if alias.name in mod_classes.get(resolved_mod, {}):
                            cls_aliases[local] = (resolved_mod, alias.name)
                        elif alias.name in mod_func_sigs.get(resolved_mod, {}):
                            func_aliases[local] = (resolved_mod, alias.name)
                        else:
                            sub_mod = _resolve_mod_file(f"{rel_mod}/{alias.name}") if rel_mod else None
                            if sub_mod:
                                mod_aliases[local] = sub_mod
                            elif (
                                not in_try
                                and not mod_dynamic.get(resolved_mod)
                                and resolved_mod in mod_exports
                                and alias.name not in mod_exports[resolved_mod]
                            ):
                                mod_label = f"{'.' * (node.level or 0)}{node.module or ''}"
                                _add_issue(f"{p}: cannot import '{alias.name}' from '{mod_label}' ({resolved_mod})")
                    elif rel_mod:
                        sub_mod = _resolve_mod_file(f"{rel_mod}/{alias.name}")
                        if sub_mod:
                            mod_aliases[local] = sub_mod

        for cname in mod_classes.get(p, {}):
            cls_aliases.setdefault(cname, (p, cname))

        var_to_cls: dict[str, tuple[str, str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
                cname = node.value.func.id
                if cname in _PY_DYNAMIC_BASE_NAMES:
                    continue
                if cname in cls_aliases:
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            var_to_cls.setdefault(t.id, cls_aliases[cname])
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.annotation, ast.Name):
                cname = node.annotation.id
                if cname in cls_aliases and cname not in _PY_DYNAMIC_BASE_NAMES:
                    var_to_cls.setdefault(node.target.id, cls_aliases[cname])
            elif isinstance(node, ast.arg) and isinstance(node.annotation, ast.Name):
                cname = node.annotation.id
                if cname in cls_aliases and cname not in _PY_DYNAMIC_BASE_NAMES:
                    var_to_cls.setdefault(node.arg, cls_aliases[cname])

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                fname = node.func.id
                if fname in func_aliases:
                    tmod, orig_fn = func_aliases[fname]
                    sig = mod_func_sigs.get(tmod, {}).get(orig_fn)
                    if sig is not None:
                        for msg in _check_call_kwargs(
                            node,
                            sig,
                            drop_first_param=False,
                            source_path=p,
                            call_label=fname,
                            target_mod=tmod,
                        ):
                            _add_issue(msg)
                continue
            if not isinstance(node.func, ast.Attribute):
                continue
            attr = node.func.attr
            if attr.startswith("_"):
                continue
            if not isinstance(node.func.value, ast.Name):
                continue
            target_name = node.func.value.id
            if target_name in mod_aliases:
                tmod = mod_aliases[target_name]
                if mod_dynamic.get(tmod) or tmod not in mod_exports:
                    continue
                if attr not in mod_exports[tmod]:
                    _add_issue(f"{p}: {target_name}.{attr}() does not exist in {tmod}")
                elif attr in mod_func_sigs.get(tmod, {}):
                    for msg in _check_call_kwargs(
                        node,
                        mod_func_sigs[tmod][attr],
                        drop_first_param=False,
                        source_path=p,
                        call_label=f"{target_name}.{attr}",
                        target_mod=tmod,
                    ):
                        _add_issue(msg)
            elif target_name in cls_aliases:
                tmod, tcls = cls_aliases[target_name]
                methods, is_dyn = _resolve_class_methods(tmod, tcls)
                if not is_dyn and methods and attr not in methods:
                    _add_issue(f"{p}: {tcls}.{attr}() does not exist in {tmod}")
                    continue
                sig_entry = mod_classes.get(tmod, {}).get(tcls, {}).get("method_sigs", {}).get(attr)
                if sig_entry is not None:
                    args_spec, decs = sig_entry
                    drop_first = "staticmethod" not in decs
                    for msg in _check_call_kwargs(
                        node,
                        args_spec,
                        drop_first_param=drop_first,
                        source_path=p,
                        call_label=f"{tcls}.{attr}",
                        target_mod=tmod,
                    ):
                        _add_issue(msg)
            elif target_name in var_to_cls:
                tmod, tcls = var_to_cls[target_name]
                methods, is_dyn = _resolve_class_methods(tmod, tcls)
                if not is_dyn and methods and attr not in methods:
                    _add_issue(f"{p}: {tcls}.{attr}() does not exist in {tmod}")
                    continue
                sig_entry = mod_classes.get(tmod, {}).get(tcls, {}).get("method_sigs", {}).get(attr)
                if sig_entry is not None:
                    args_spec, decs = sig_entry
                    drop_first = "staticmethod" not in decs
                    for msg in _check_call_kwargs(
                        node,
                        args_spec,
                        drop_first_param=drop_first,
                        source_path=p,
                        call_label=f"{tcls}.{attr}",
                        target_mod=tmod,
                    ):
                        _add_issue(msg)

        # Also catch bare module attribute reads like `Depends(auth_service.oauth2_scheme)`
        call_func_nodes = {
            node.func
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or node in call_func_nodes:
                continue
            attr = node.attr
            if attr.startswith("_") or not isinstance(node.value, ast.Name):
                continue
            target_name = node.value.id
            if target_name in mod_aliases:
                tmod = mod_aliases[target_name]
                if mod_dynamic.get(tmod) or tmod not in mod_exports:
                    continue
                if attr not in mod_exports[tmod]:
                    _add_issue(f"{p}: module '{target_name}' has no attribute '{attr}' ({tmod})")
    return issues


def _find_python_sqlalchemy_issues(files: dict[str, str]) -> tuple[bool, list[str]]:
    """Returns (has_orm_models, issues) for SQLAlchemy PK, ForeignKey, and filter_by field integrity."""
    models: dict[str, dict[str, Any]] = {}  # class_name -> info
    tables: dict[str, set[str]] = {}  # tablename -> columns
    trees: dict[str, ast.Module] = {}

    def _call_name(expr: ast.AST) -> Optional[str]:
        if isinstance(expr, ast.Name):
            return expr.id
        if isinstance(expr, ast.Attribute):
            return expr.attr
        return None

    for p, content in sorted(files.items()):
        if not p.endswith(".py"):
            continue
        try:
            tree = ast.parse(content or "", filename=p)
        except SyntaxError:
            continue
        trees[p] = tree
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            tablename: Optional[str] = None
            is_abstract = False
            columns: set[str] = set()
            relationships: set[str] = set()
            has_pk = False
            has_custom_init = False
            fks: list[tuple[str, str, str]] = []  # (col_name, target_table, target_col)
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                    has_custom_init = True
                target_name: Optional[str] = None
                value: Optional[ast.AST] = None
                if isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                    target_name = item.targets[0].id
                    value = item.value
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and item.value is not None:
                    target_name = item.target.id
                    value = item.value
                if not target_name or value is None:
                    continue
                if target_name == "__tablename__" and isinstance(value, ast.Constant) and isinstance(value.value, str):
                    tablename = value.value
                elif target_name == "__abstract__" and isinstance(value, ast.Constant) and value.value is True:
                    is_abstract = True
                elif isinstance(value, ast.Call):
                    cname = _call_name(value.func)
                    if cname in ("Column", "mapped_column"):
                        columns.add(target_name)
                        for kw in value.keywords:
                            if kw.arg == "primary_key" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                                has_pk = True
                        for arg in value.args:
                            if isinstance(arg, ast.Call) and _call_name(arg.func) == "ForeignKey":
                                if arg.args and isinstance(arg.args[0], ast.Constant) and isinstance(arg.args[0].value, str):
                                    fk_val = arg.args[0].value
                                    if "." in fk_val:
                                        tt, tc = fk_val.split(".", 1)
                                        fks.append((target_name, tt, tc))
                    elif cname == "relationship":
                        relationships.add(target_name)
            if tablename and not is_abstract and columns:
                models[node.name] = {
                    "path": p,
                    "table": tablename,
                    "columns": columns,
                    "relationships": relationships,
                    "has_pk": has_pk,
                    "has_custom_init": has_custom_init,
                    "fks": fks,
                    "bases": [b.id for b in node.bases if isinstance(b, ast.Name)],
                }
                tables[tablename] = set(columns)

    if not models:
        return False, []

    # Collect Pydantic BaseModel schemas & their declared/inherited fields so we can catch
    # `Model(**schema.dict())` / `Model(**schema.model_dump())` mismatches with ORM columns.
    raw_pydantic_defs: dict[str, dict[str, Any]] = {}
    for p, tree in sorted(trees.items()):
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            if node.name in models:
                continue
            bases = [_call_name(b) for b in node.bases]
            if not bases or any(b is None for b in bases):
                continue
            own_fields: set[str] = set()
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    fname = item.target.id
                    if not fname.startswith("_"):
                        own_fields.add(fname)
            raw_pydantic_defs[node.name] = {
                "bases": [b for b in bases if b],
                "own_fields": own_fields,
            }

    pydantic_schemas: dict[str, set[str]] = {}
    changed = True
    while changed:
        changed = False
        for sname, sdef in raw_pydantic_defs.items():
            if sname in pydantic_schemas:
                continue
            bases = sdef["bases"]
            if all(b == "BaseModel" or b in pydantic_schemas for b in bases):
                fields = set(sdef["own_fields"])
                for b in bases:
                    if b in pydantic_schemas:
                        fields |= pydantic_schemas[b]
                pydantic_schemas[sname] = fields
                changed = True

    issues: list[str] = []
    seen: set[str] = set()

    for mname, info in sorted(models.items()):
        if not info["has_pk"]:
            inherited_pk = any(
                b in models and models[b]["has_pk"]
                for b in info["bases"]
            )
            if not inherited_pk:
                msg = f"{info['path']}: SQLAlchemy model '{mname}' (table '{info['table']}') has no primary_key column"
                if msg not in seen:
                    seen.add(msg)
                    issues.append(msg)
        for col_name, tt, tc in info["fks"]:
            if tt in tables and tc not in tables[tt]:
                msg = f"{info['path']}: {mname}.{col_name} ForeignKey('{tt}.{tc}') references nonexistent column '{tc}'"
                if msg not in seen:
                    seen.add(msg)
                    issues.append(msg)

    for p, tree in sorted(trees.items()):
        # Map typed parameters -> Pydantic schema name per function for **schema.dict()/model_dump() checks
        def _check_call_node(node: ast.Call, param_schemas: dict[str, str]) -> None:
            if isinstance(node.func, ast.Name) and node.func.id in models:
                model_name = node.func.id
                info = models[model_name]
                if not info.get("has_custom_init") and all(
                    b in models or b in ("Base", "object", "DeclarativeBase")
                    for b in info["bases"]
                ):
                    allowed = info["columns"] | info["relationships"]
                    for kw in node.keywords:
                        if kw.arg:
                            if kw.arg not in allowed:
                                msg = f"{p}: {model_name}({kw.arg}=...) passes nonexistent field '{kw.arg}' to SQLAlchemy model '{model_name}'"
                                if msg not in seen:
                                    seen.add(msg)
                                    issues.append(msg)
                        elif (
                            isinstance(kw.value, ast.Call)
                            and isinstance(kw.value.func, ast.Attribute)
                            and kw.value.func.attr in ("dict", "model_dump")
                            and isinstance(kw.value.func.value, ast.Name)
                            and kw.value.func.value.id in param_schemas
                            and not any(sub_kw.arg == "exclude" for sub_kw in kw.value.keywords)
                        ):
                            schema_name = param_schemas[kw.value.func.value.id]
                            schema_fields = pydantic_schemas.get(schema_name) or set()
                            bad_fields = sorted(f for f in schema_fields if f not in allowed)
                            for bf in bad_fields:
                                msg = (
                                    f"{p}: {model_name}(**{kw.value.func.value.id}.{kw.value.func.attr}()) "
                                    f"passes field '{bf}' from schema '{schema_name}' not defined on SQLAlchemy model '{model_name}'"
                                )
                                if msg not in seen:
                                    seen.add(msg)
                                    issues.append(msg)
                return
            if not isinstance(node.func, ast.Attribute):
                return
            if node.func.attr != "filter_by":
                return
            model_name: Optional[str] = None
            recv = node.func.value
            if isinstance(recv, ast.Call) and _call_name(recv.func) in ("query", "select"):
                if len(recv.args) == 1 and isinstance(recv.args[0], ast.Name) and recv.args[0].id in models:
                    model_name = recv.args[0].id
            elif isinstance(recv, ast.Attribute) and recv.attr == "query" and isinstance(recv.value, ast.Name):
                if recv.value.id in models:
                    model_name = recv.value.id
            if not model_name:
                return
            allowed = models[model_name]["columns"] | models[model_name]["relationships"]
            for kw in node.keywords:
                if kw.arg and kw.arg not in allowed:
                    msg = f"{p}: filter_by({kw.arg}=...) references nonexistent field '{kw.arg}' on SQLAlchemy model '{model_name}'"
                    if msg not in seen:
                        seen.add(msg)
                        issues.append(msg)

        def _walk_scope(stmts: list[ast.AST], param_schemas: dict[str, str]) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    local_schemas = dict(param_schemas)
                    for arg in list(stmt.args.posonlyargs) + list(stmt.args.args) + list(stmt.args.kwonlyargs):
                        ann = _call_name(arg.annotation) if arg.annotation is not None else None
                        if ann and ann in pydantic_schemas:
                            local_schemas[arg.arg] = ann
                        else:
                            local_schemas.pop(arg.arg, None)
                    _walk_scope(stmt.body, local_schemas)
                elif isinstance(stmt, ast.ClassDef):
                    _walk_scope(stmt.body, {})
                else:
                    for child in ast.iter_child_nodes(stmt):
                        if isinstance(child, ast.Call):
                            _check_call_node(child, param_schemas)
                        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            _walk_scope([child], param_schemas)
                        else:
                            _walk_scope([child], param_schemas)

        _walk_scope(tree.body, {})
    return True, issues


def _count_java_call_args(text: str, open_paren_idx: int) -> Optional[int]:
    """Counts top-level comma-separated arguments inside balanced `(...)` starting at open_paren_idx."""
    n = len(text)
    if open_paren_idx >= n or text[open_paren_idx] != "(":
        return None
    depth_p = 1
    depth_a = 0
    depth_b = 0
    depth_k = 0
    in_str: Optional[str] = None
    i = open_paren_idx + 1
    has_non_ws = False
    commas = 0
    while i < n and depth_p > 0:
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = ch
            has_non_ws = True
            i += 1
            continue
        if ch == "(":
            depth_p += 1
            has_non_ws = True
        elif ch == ")":
            depth_p -= 1
            if depth_p == 0:
                return (commas + 1) if has_non_ws else 0
        elif ch == "<":
            depth_a += 1
            has_non_ws = True
        elif ch == ">" and depth_a > 0:
            depth_a -= 1
        elif ch == "{":
            depth_b += 1
            has_non_ws = True
        elif ch == "}":
            depth_b = max(0, depth_b - 1)
        elif ch == "[":
            depth_k += 1
            has_non_ws = True
        elif ch == "]":
            depth_k = max(0, depth_k - 1)
        elif ch == "," and depth_p == 1 and depth_a == 0 and depth_b == 0 and depth_k == 0:
            commas += 1
        elif not ch.isspace():
            has_non_ws = True
        i += 1
    return None


def _find_java_signature_arity_mismatches(files: dict[str, str]) -> list[str]:
    """Detects calls to local Java methods passing the wrong number of arguments."""
    java_files = {p: c for p, c in files.items() if p.endswith(".java") and "/test/" not in f"/{p.lower()}"}
    if not java_files:
        return []

    class_arities: dict[str, dict[str, tuple[set[int], bool]]] = {}
    is_jpa_repo: dict[str, bool] = {}

    decl_re = re.compile(
        r"(?:^|\n)\s*(?:(?:public|protected|private|static|default|abstract|final)\s+)+"
        r"(?:<[^>]+>\s+)?[A-Za-z0-9_<>,\[\]\.?]+\s+([a-zA-Z_]\w*)\s*\("
    )
    for p, content in java_files.items():
        text = content or ""
        type_m = re.search(r"\b(?:public\s+)?(?:class|interface|record)\s+([A-Za-z_]\w*)", text)
        if not type_m:
            continue
        cls_name = type_m.group(1)
        if re.search(r"@(?:Data|Getter|Setter|Builder|Value)\b", text):
            continue
        arities: dict[str, tuple[set[int], bool]] = {}
        for m in decl_re.finditer(text):
            m_name = m.group(1)
            if m_name in ("if", "for", "while", "switch", "catch", "return", "new", cls_name):
                continue
            open_idx = m.end() - 1
            depth = 1
            idx = open_idx + 1
            while idx < len(text) and depth > 0:
                if text[idx] == "(":
                    depth += 1
                elif text[idx] == ")":
                    depth -= 1
                idx += 1
            if depth != 0:
                continue
            params_str = text[open_idx + 1 : idx - 1].strip()
            has_varargs = "..." in params_str
            cnt = _count_java_call_args(text, open_idx)
            if cnt is None:
                continue
            s, prev_var = arities.get(m_name, (set(), False))
            s.add(cnt)
            arities[m_name] = (s, prev_var or has_varargs)
        if arities:
            class_arities[cls_name] = arities
            is_jpa_repo[cls_name] = bool(
                re.search(r"\bextends\s+(?:JpaRepository|CrudRepository|PagingAndSortingRepository)\b", text)
            )

    if not class_arities:
        return []

    mismatches: list[str] = []
    seen: set[str] = set()
    call_re = re.compile(r"\b([a-z_]\w*)\.([a-z_]\w*)\s*\(")

    for p, content in sorted(java_files.items()):
        text = content or ""
        var_types: dict[str, str] = {}
        for tname in class_arities:
            for vname in re.findall(rf"\b{re.escape(tname)}\s+([a-z_]\w*)\s*(?:[=;,)\]])", text):
                var_types.setdefault(vname, tname)
        for m in call_re.finditer(text):
            vname, m_name = m.group(1), m.group(2)
            tname = var_types.get(vname)
            if not tname or m_name in _JAVA_STD_METHODS:
                continue
            if is_jpa_repo.get(tname) and m_name in _JPA_REPO_METHODS:
                continue
            info = class_arities[tname].get(m_name)
            if not info:
                continue
            valid_counts, has_varargs = info
            if has_varargs:
                continue
            passed = _count_java_call_args(text, m.end() - 1)
            if passed is None or passed in valid_counts:
                continue
            expected = "/".join(str(x) for x in sorted(valid_counts))
            key = f"{p}: {tname}.{m_name}(...) expects {expected} arg(s), got {passed}"
            if key not in seen:
                seen.add(key)
                mismatches.append(key)
    return mismatches


def _find_java_jpa_entity_key_issues(files: dict[str, str]) -> tuple[bool, list[str]]:
    """Returns (has_entities, issues) verifying every JPA @Entity has an @Id or @EmbeddedId."""
    java_files = {p: c for p, c in files.items() if p.endswith(".java") and "/test/" not in f"/{p.lower()}"}
    entities: dict[str, tuple[str, bool, Optional[str]]] = {}
    superclasses_with_id: set[str] = set()
    for p, content in sorted(java_files.items()):
        text = content or ""
        type_m = re.search(r"\b(?:public\s+)?(?:abstract\s+)?class\s+([A-Za-z_]\w*)(?:\s+extends\s+([A-Za-z_]\w*))?", text)
        if not type_m:
            continue
        cls_name, parent = type_m.group(1), type_m.group(2)
        has_id = bool(re.search(r"@(?:Id|EmbeddedId)\b", text))
        if has_id:
            superclasses_with_id.add(cls_name)
        if re.search(r"@Entity\b", text) and not re.search(r"@(?:Embeddable|MappedSuperclass)\b", text):
            entities[cls_name] = (p, has_id, parent)
    if not entities:
        return False, []
    issues: list[str] = []
    for cls_name, (p, has_id, parent) in sorted(entities.items()):
        if has_id or (parent and parent in superclasses_with_id):
            continue
        issues.append(f"{p}: JPA @Entity '{cls_name}' is missing @Id or @EmbeddedId")
    return True, issues


_SPRING_DATA_SUFFIXES = (
    "IsNotNull", "IsNull", "NotNull", "Null",
    "AllIgnoreCase", "IgnoreCase",
    "NotContaining", "Containing", "Contains",
    "StartingWith", "StartsWith", "EndingWith", "EndsWith",
    "NotLike", "Like", "Between", "NotIn", "In",
    "GreaterThanEqual", "GreaterThan", "LessThanEqual", "LessThan",
    "After", "Before", "NotEquals", "Equals",
    "NotEmpty", "Empty", "Regex", "Matches",
    "True", "False", "Not", "Is",
)


def _find_java_jpa_repository_field_issues(files: dict[str, str]) -> tuple[bool, list[str]]:
    """Returns (has_jpa_repos, issues) checking Spring Data derived query method names against entity fields."""
    java_files = {p: c for p, c in files.items() if p.endswith(".java") and "/test/" not in f"/{p.lower()}"}
    if not java_files:
        return False, []

    entity_fields: dict[str, set[str]] = {}
    entity_parents: dict[str, Optional[str]] = {}
    field_re = re.compile(
        r"^\s*(?:private|protected|public)\s+(?!static\b|final\b|class\b|interface\b|enum\b|record\b)"
        r"[A-Za-z0-9_<>,\[\]\.?]+\s+([a-z][A-Za-z0-9_]*)\s*(?:=|;)",
        re.MULTILINE,
    )
    for p, content in java_files.items():
        text = content or ""
        type_m = re.search(r"\b(?:public\s+)?(?:abstract\s+)?class\s+([A-Za-z_]\w*)(?:\s+extends\s+([A-Za-z_]\w*))?", text)
        if not type_m:
            continue
        cls_name, parent = type_m.group(1), type_m.group(2)
        if re.search(r"@(?:Entity|MappedSuperclass)\b", text):
            entity_fields[cls_name] = set(field_re.findall(text))
            entity_parents[cls_name] = parent

    def _all_fields(cls_name: str) -> set[str]:
        seen_c: set[str] = set()
        out: set[str] = set()
        cur: Optional[str] = cls_name
        while cur and cur not in seen_c:
            seen_c.add(cur)
            out |= entity_fields.get(cur, set())
            cur = entity_parents.get(cur)
        return out

    repo_re = re.compile(
        r"\binterface\s+([A-Za-z_]\w*)\s+extends\s+(?:JpaRepository|CrudRepository|PagingAndSortingRepository)\s*<\s*([A-Za-z_]\w*)\s*,"
    )
    has_repo = False
    issues: list[str] = []
    seen: set[str] = set()

    def _strip_suffix(tok: str) -> str:
        changed = True
        cur = tok
        while changed:
            changed = False
            for suf in _SPRING_DATA_SUFFIXES:
                if cur.endswith(suf) and len(cur) > len(suf):
                    cur = cur[: -len(suf)]
                    changed = True
                    break
        return cur

    def _field_matches(prop: str, fields: set[str]) -> bool:
        if not prop:
            return True
        low = prop[0].lower() + prop[1:]
        if low in fields:
            return True
        for f in fields:
            if low.startswith(f) and len(low) > len(f) and low[len(f)].isupper():
                return True
        return False

    for p, content in sorted(java_files.items()):
        text = content or ""
        rm = repo_re.search(text)
        if not rm:
            continue
        has_repo = True
        repo_name, entity_name = rm.group(1), rm.group(2)
        fields = _all_fields(entity_name)
        if not fields:
            continue
        for mm in re.finditer(
            r"([ \t]*@Query\b[^;\n]*\n\s*)?(?:\bdefault\s+)?[A-Za-z0-9_<>,\[\]\.?]+\s+"
            r"((?:find|exists|count|delete|read|get)(?:Distinct)?(?:Top\d*|First\d*)?By([A-Z][A-Za-z0-9_]*))\s*\(",
            text,
        ):
            # Check a short window before the match for @Query annotation
            pre = text[max(0, mm.start() - 120) : mm.start()]
            if mm.group(1) or "@Query" in pre:
                continue
            method_name, by_clause = mm.group(2), mm.group(3)
            main_part, _, order_part = by_clause.partition("OrderBy")
            parts = [pt for pt in re.split(r"And|Or", main_part) if pt]
            for pt in parts:
                prop = _strip_suffix(pt)
                if not _field_matches(prop, fields):
                    low_prop = prop[0].lower() + prop[1:] if prop else pt
                    msg = f"{p}: {repo_name}.{method_name}(...) references nonexistent field '{low_prop}' on entity '{entity_name}'"
                    if msg not in seen:
                        seen.add(msg)
                        issues.append(msg)
            if order_part:
                order_prop = re.sub(r"(?:Asc|Desc)$", "", order_part)
                if order_prop and not _field_matches(order_prop, fields):
                    low_prop = order_prop[0].lower() + order_prop[1:]
                    msg = f"{p}: {repo_name}.{method_name}(...) OrderBy references nonexistent field '{low_prop}' on entity '{entity_name}'"
                    if msg not in seen:
                        seen.add(msg)
                        issues.append(msg)
    return has_repo, issues


_RUNTIME_RESULT_MARKER = "__ASCEN_RUNTIME_RESULT__="
_WEB_BACKEND_FRAMEWORKS = frozenset({
    "fastapi", "flask", "django", "express", "spring-boot", "gin", "laravel", "rails",
})


def _requires_runtime_verification(profile: ProjectProfile, run_stages: list[SandboxStage]) -> bool:
    """Returns True when runtime HTTP startup verification is required for FULLY_VERIFIED."""
    if run_stages:
        return True
    if any(fw in _WEB_BACKEND_FRAMEWORKS for fw in (profile.backend_frameworks or [])):
        return True
    return profile.architecture in ("backend", "fullstack")


def _discover_runtime_probe_paths(files: dict[str, str], stack: str) -> list[str]:
    """Conservatively discovers HTTP GET probe paths without assuming every app exposes /health."""
    candidates: list[str] = []

    def _add(path: str) -> None:
        p = (path or "").strip()
        if not p.startswith("/"):
            p = "/" + p
        # Reject parameterized or wildcard routes and overly long paths
        if "{" in p or ":" in p or "*" in p or "<" in p or len(p) > 80:
            return
        if p not in candidates:
            candidates.append(p)

    all_text = "\n".join(files.values())
    if stack == "spring-boot":
        if re.search(r"spring-boot-starter-actuator|management\.endpoints", all_text, re.IGNORECASE):
            _add("/actuator/health")
        for p, content in sorted(files.items()):
            if not p.endswith(".java"):
                continue
            base_m = re.search(r"""@RequestMapping\s*\(\s*(?:value\s*=\s*|path\s*=\s*)?["']([^"']+)["']""", content or "")
            base = base_m.group(1).rstrip("/") if base_m else ""
            for gm in re.findall(r"""@GetMapping\s*\(\s*(?:value\s*=\s*|path\s*=\s*)?["']([^"']*)["']""", content or ""):
                _add(f"{base}/{gm.lstrip('/')}" if gm else (base or "/"))
            if re.search(r"@GetMapping\s*(?:\(\s*\))?\s*\n", content or "") and base:
                _add(base)
    elif stack == "fastapi":
        for p, content in sorted(files.items()):
            if not p.endswith(".py"):
                continue
            pref_m = re.search(r"""APIRouter\s*\([^)]*prefix\s*=\s*["']([^"']+)["']""", content or "")
            pref = pref_m.group(1).rstrip("/") if pref_m else ""
            for rm in re.findall(r"""@\w+\.get\s*\(\s*["']([^"']+)["']""", content or ""):
                if "health" in rm.lower():
                    _add(f"{pref}/{rm.lstrip('/')}" if pref and not rm.startswith(pref) else rm)
        _add("/openapi.json")
        for p, content in sorted(files.items()):
            if not p.endswith(".py"):
                continue
            pref_m = re.search(r"""APIRouter\s*\([^)]*prefix\s*=\s*["']([^"']+)["']""", content or "")
            pref = pref_m.group(1).rstrip("/") if pref_m else ""
            for rm in re.findall(r"""@\w+\.get\s*\(\s*["']([^"']+)["']""", content or ""):
                _add(f"{pref}/{rm.lstrip('/')}" if pref and not rm.startswith(pref) else rm)
    elif stack == "flask":
        for p, content in sorted(files.items()):
            if not p.endswith(".py"):
                continue
            for rm in re.findall(r"""@\w+\.(?:route|get)\s*\(\s*["']([^"']+)["']""", content or ""):
                if "health" in rm.lower():
                    _add(rm)
        for p, content in sorted(files.items()):
            if not p.endswith(".py"):
                continue
            for rm in re.findall(r"""@\w+\.(?:route|get)\s*\(\s*["']([^"']+)["']""", content or ""):
                _add(rm)
    else:  # express / node
        for p, content in sorted(files.items()):
            if Path(p).suffix.lower() not in (".js", ".ts", ".mjs", ".cjs"):
                continue
            for rm in re.findall(r"""\b(?:app|router)\.get\s*\(\s*["']([^"']+)["']""", content or ""):
                if "health" in rm.lower():
                    _add(rm)
        for p, content in sorted(files.items()):
            if Path(p).suffix.lower() not in (".js", ".ts", ".mjs", ".cjs"):
                continue
            for rm in re.findall(r"""\b(?:app|router)\.get\s*\(\s*["']([^"']+)["']""", content or ""):
                _add(rm)
    _add("/")
    # Cap probe list to keep container runtime verification fast and bounded
    return candidates[:6]


def _detect_python_runtime_entry(files: dict[str, str], subdir: str, framework: str) -> Optional[tuple[str, str]]:
    """Returns (module_import_path, relative_file_path) for FastAPI/Flask apps."""
    prefix = "" if subdir in ("", ".") else f"{subdir.strip('/')}/"
    marker = r"\bFastAPI\s*\(" if framework == "fastapi" else r"\bFlask\s*\("
    preferred = ("app/main.py", "src/main.py", "main.py", "app.py", "server.py", "run.py")
    for rel in preferred:
        full = f"{prefix}{rel}"
        if full in files and re.search(marker, files[full] or ""):
            return rel[:-3].replace("/", "."), full
    for full in sorted(files.keys()):
        if not full.endswith(".py") or (prefix and not full.startswith(prefix)):
            continue
        rel = full[len(prefix):] if prefix else full
        if re.search(marker, files[full] or ""):
            return rel[:-3].replace("/", "."), full
    return None


def _build_python_runtime_probe_command(
    *,
    subdir: str,
    entry_module: str,
    framework: str,
    probe_paths: list[str],
    timeout_seconds: int,
) -> str:
    """Builds an isolated, base64-encoded stdlib-only Python runtime probe command."""
    import base64

    probe_json = json.dumps(probe_paths)
    startup_cat = "asgi_uvicorn" if framework == "fastapi" else "wsgi_flask"
    # Strictly inside the isolated container (--network none, 127.0.0.1 ephemeral port)
    script = f"""import json, os, socket, subprocess, sys, time, urllib.error, urllib.request
t0 = time.monotonic()
paths = {probe_json}
framework = {framework!r}
entry = {entry_module!r}
deadline = t0 + max(5, {int(timeout_seconds) - 6})
with socket.socket() as s:
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
if framework == 'fastapi':
    cmd = [sys.executable, '-m', 'uvicorn', f'{{entry}}:app', '--host', '127.0.0.1', '--port', str(port)]
else:
    cmd = [sys.executable, '-m', 'flask', '--app', entry, 'run', '--host', '127.0.0.1', '--port', str(port), '--no-reload']
env = dict(os.environ)
env.setdefault('PORT', str(port))
proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
res = {{'stack': framework, 'startup_category': {startup_cat!r}, 'ready': False, 'http_status': None, 'probe_path': None, 'timed_out': False, 'duration_ms': 0, 'error': None}}
try:
    ready = False
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            out = (proc.stdout.read() or '')[-1500:] if proc.stdout else ''
            res['error'] = f'Server exited early (code {{rc}}): {{out.strip()[:400]}}'
            break
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{{port}}{{paths[0]}}', timeout=1.5) as r:
                ready = True
                break
        except urllib.error.HTTPError:
            ready = True
            break
        except Exception:
            time.sleep(0.25)
    if not ready and res['error'] is None:
        res['timed_out'] = True
        res['error'] = f'Readiness timed out after {int(timeout_seconds) - 6}s'
    if ready:
        res['ready'] = True
        last_status = None
        last_path = None
        for p in paths:
            last_path = p
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{{port}}{{p}}', timeout=2.0) as r:
                    last_status = int(r.status)
                    res['http_status'] = last_status
                    res['probe_path'] = p
                    if 200 <= last_status < 400:
                        break
            except urllib.error.HTTPError as e:
                last_status = int(e.code)
                res['http_status'] = last_status
                res['probe_path'] = p
                if 200 <= last_status < 400:
                    break
            except Exception as e:
                res['error'] = f'HTTP probe error on {{p}}: {{type(e).__name__}}'
        if res['http_status'] is not None and not (200 <= res['http_status'] < 400):
            if res['http_status'] == 404 and res['probe_path'] == '/':
                res['error'] = "HTTP 404 on '/' (generic 404 does not verify application routes)."
            else:
                res['error'] = f"HTTP {{res['http_status']}} on {{res['probe_path']}}"
finally:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
            proc.wait(timeout=2)
    res['duration_ms'] = int((time.monotonic() - t0) * 1000)
print('{_RUNTIME_RESULT_MARKER}' + json.dumps(res), flush=True)
ok = bool(res['ready'] and res['http_status'] is not None and 200 <= res['http_status'] < 400)
if not ok and res.get('error'):
    print(res['error'], file=sys.stderr, flush=True)
sys.exit(0 if ok else 1)
"""
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return f"cd {shlex.quote(subdir)} && python -c \"import base64; exec(base64.b64decode('{b64}').decode())\""


def _detect_node_runtime_entry(files: dict[str, str], pkg_path: str) -> Optional[tuple[str, str, str]]:
    """Returns (start_cmd, relative_entry_file, startup_category) for Express/Node servers."""
    from app.sandbox.docker_runner import validate_sandbox_command

    sd = str(Path(pkg_path).parent).replace("\\", "/") or "."
    prefix = "" if sd == "." else f"{sd}/"
    try:
        pkg = json.loads(files.get(pkg_path) or "{}")
    except Exception:
        pkg = {}
    scripts = pkg.get("scripts") or {}
    raw_start = str(scripts.get("start") or "").strip()
    if raw_start and not re.search(r"(?:nodemon|concurrently|vite|next\s+dev|react-scripts)", raw_start, re.IGNORECASE):
        try:
            safe_start = validate_sandbox_command(raw_start)
            return safe_start, pkg_path, "node_npm_start"
        except Exception:
            pass
    pkg_main = str(pkg.get("main") or "").strip().lstrip("./")
    for cand in (pkg_main, "src/server.js", "src/app.js", "src/index.js", "server.js", "app.js", "index.js"):
        if cand and f"{prefix}{cand}" in files:
            return f"node {shlex.quote(cand)}", f"{prefix}{cand}", "node_direct"
    return None


def _build_node_runtime_probe_command(
    *,
    subdir: str,
    start_cmd: str,
    probe_paths: list[str],
    timeout_seconds: int,
) -> str:
    """Builds an isolated, base64-encoded stdlib-only Node.js runtime probe command."""
    import base64

    probe_json = json.dumps(probe_paths)
    js_script = f"""const {{ spawn }} = require('child_process');
const http = require('http');
const net = require('net');
const t0 = Date.now();
const paths = {probe_json};
const startCmd = {json.dumps(start_cmd)};
const deadline = t0 + Math.max(5000, {int(timeout_seconds - 6) * 1000});
const res = {{ stack: 'express', startup_category: 'node_http', ready: false, http_status: null, probe_path: null, timed_out: false, duration_ms: 0, error: null }};
let logs = '';
function getFreePort() {{
  return new Promise((resolve, reject) => {{
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => {{ const p = s.address().port; s.close(() => resolve(p)); }});
    s.on('error', reject);
  }});
}}
function httpGet(port, path) {{
  return new Promise((resolve, reject) => {{
    const req = http.get({{ host: '127.0.0.1', port, path, timeout: 1500 }}, (r) => {{
      r.resume();
      resolve(r.statusCode || 0);
    }});
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
  }});
}}
(async () => {{
  const port = await getFreePort();
  const child = spawn('sh', ['-c', startCmd], {{
    env: Object.assign({{}}, process.env, {{ PORT: String(port), HOST: '127.0.0.1', NODE_ENV: 'test' }}),
    stdio: ['ignore', 'pipe', 'pipe'],
  }});
  let exited = false, exitCode = null;
  child.stdout.on('data', (d) => {{ logs = (logs + d.toString()).slice(-1500); }});
  child.stderr.on('data', (d) => {{ logs = (logs + d.toString()).slice(-1500); }});
  child.on('exit', (code) => {{ exited = true; exitCode = code; }});
  try {{
    let ready = false;
    while (Date.now() < deadline) {{
      if (exited) {{
        res.error = 'Server exited early (code ' + exitCode + '): ' + logs.trim().slice(0, 400);
        break;
      }}
      try {{
        await httpGet(port, paths[0]);
        ready = true;
        break;
      }} catch (_) {{
        await new Promise((r) => setTimeout(r, 250));
      }}
    }}
    if (!ready && !res.error) {{
      res.timed_out = true;
      res.error = 'Readiness timed out after {int(timeout_seconds) - 6}s';
    }}
    if (ready) {{
      res.ready = true;
      for (const p of paths) {{
        try {{
          const code = await httpGet(port, p);
          res.http_status = code;
          res.probe_path = p;
          if (code >= 200 && code < 400) break;
        }} catch (e) {{
          res.error = 'HTTP probe error on ' + p + ': ' + (e && e.message ? e.message : 'error');
        }}
      }}
      if (res.http_status !== null && !(res.http_status >= 200 && res.http_status < 400)) {{
        res.error = (res.http_status === 404 && res.probe_path === '/')
          ? "HTTP 404 on '/' (generic 404 does not verify application routes)."
          : ('HTTP ' + res.http_status + ' on ' + res.probe_path);
      }}
    }}
  }} finally {{
    try {{ if (!exited) child.kill('SIGTERM'); }} catch (_) {{}}
    res.duration_ms = Date.now() - t0;
  }}
  console.log('{_RUNTIME_RESULT_MARKER}' + JSON.stringify(res));
  const ok = Boolean(res.ready && res.http_status !== null && res.http_status >= 200 && res.http_status < 400);
  if (!ok && res.error) console.error(res.error);
  process.exit(ok ? 0 : 1);
}})().catch((e) => {{
  res.error = String(e && e.message ? e.message : e);
  res.duration_ms = Date.now() - t0;
  console.log('{_RUNTIME_RESULT_MARKER}' + JSON.stringify(res));
  console.error(res.error);
  process.exit(1);
}});
"""
    b64 = base64.b64encode(js_script.encode("utf-8")).decode("ascii")
    return f"cd {shlex.quote(subdir)} && node -e \"eval(Buffer.from('{b64}','base64').toString())\""


def _build_spring_runtime_probe_command(
    *,
    subdir: str,
    build_tool: str,
    probe_paths: list[str],
    timeout_seconds: int,
) -> str:
    """Builds a POSIX shell Spring Boot startup & HTTP probe script (JAR first, offline tool fallback)."""
    port = 18080
    max_wait = max(15, int(timeout_seconds) - 10)
    paths_sp = " ".join(shlex.quote(p) for p in probe_paths)
    if build_tool == "gradle":
        launch = (
            f'JAR=$(ls build/libs/*.jar 2>/dev/null | grep -v -- "-plain\\.jar" | head -n 1); '
            f'if [ -n "$JAR" ]; then java -jar "$JAR" --server.address=127.0.0.1 --server.port={port}; '
            f'else gradle bootRun --offline --no-daemon --args="--server.address=127.0.0.1 --server.port={port}"; fi'
        )
        cat = "spring_boot_gradle"
    else:
        launch = (
            f'JAR=$(ls target/*.jar 2>/dev/null | grep -v -- "sources\\|javadoc\\|original-" | head -n 1); '
            f'if [ -n "$JAR" ]; then java -jar "$JAR" --server.address=127.0.0.1 --server.port={port}; '
            f'else mvn -B -o spring-boot:run -Dspring-boot.run.arguments="--server.address=127.0.0.1 --server.port={port}"; fi'
        )
        cat = "spring_boot_maven"
    return (
        f"cd {shlex.quote(subdir)} && "
        f"LOG=/tmp/ascen-spring-runtime.log; : > \"$LOG\"; "
        f"({launch}) >\"$LOG\" 2>&1 & PID=$!; "
        f"trap 'kill $PID 2>/dev/null || true' EXIT INT TERM; "
        f"ELAPSED=0; READY=0; CODE=''; HIT=''; "
        f"FIRST_PATH={shlex.quote(probe_paths[0])}; "
        f"while [ $ELAPSED -lt {max_wait} ]; do "
        f"  if ! kill -0 $PID 2>/dev/null; then break; fi; "
        f"  C=$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 2 http://127.0.0.1:{port}$FIRST_PATH 2>/dev/null || true); "
        f"  if [ -n \"$C\" ] && [ \"$C\" != \"000\" ]; then READY=1; break; fi; "
        f"  sleep 1; ELAPSED=$((ELAPSED+1)); "
        f"done; "
        f"if [ $READY -eq 1 ]; then "
        f"  for P in {paths_sp}; do "
        f"    C=$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 3 http://127.0.0.1:{port}$P 2>/dev/null || true); "
        f"    if [ -n \"$C\" ] && [ \"$C\" != \"000\" ]; then CODE=$C; HIT=$P; "
        f"      if [ \"$C\" -ge 200 ] && [ \"$C\" -lt 400 ]; then break; fi; "
        f"    fi; "
        f"  done; "
        f"fi; "
        f"TIMED_OUT=false; ERR='null'; "
        f"if [ $READY -eq 0 ]; then "
        f"  if kill -0 $PID 2>/dev/null; then TIMED_OUT=true; ERR='\"Readiness timed out\"'; "
        f"  else ERR='\"Spring Boot exited before readiness\"'; fi; "
        f"elif [ -z \"$CODE\" ] || [ \"$CODE\" -lt 200 ] || [ \"$CODE\" -ge 400 ]; then "
        f"  ERR=\"\\\"HTTP ${{CODE:-none}} on ${{HIT:-$FIRST_PATH}}\\\"\"; "
        f"fi; "
        f"STATUS_JSON=${{CODE:-null}}; "
        f"READY_JSON=$([ $READY -eq 1 ] && echo true || echo false); "
        f"printf '%s{{\"stack\":\"spring-boot\",\"startup_category\":\"{cat}\",\"ready\":%s,\"http_status\":%s,\"probe_path\":\"%s\",\"timed_out\":%s,\"duration_ms\":%s,\"error\":%s}}\\n' "
        f"'{_RUNTIME_RESULT_MARKER}' \"$READY_JSON\" \"$STATUS_JSON\" \"$HIT\" \"$TIMED_OUT\" \"$((ELAPSED*1000))\" \"$ERR\"; "
        f"if [ $READY -eq 1 ] && [ -n \"$CODE\" ] && [ \"$CODE\" -ge 200 ] && [ \"$CODE\" -lt 400 ]; then exit 0; fi; "
        f"tail -n 60 \"$LOG\" >&2; exit 1"
    )


def _parse_runtime_probe_result(
    res: ExecutionResult,
    *,
    stage_item: SandboxStage,
) -> dict[str, Any]:
    """Builds a secret-redacted structured runtime verification result from a sandbox ExecutionResult."""
    from app.sandbox.docker_runner import redact_secrets

    parsed_marker: dict[str, Any] = {}
    for line in (res.stdout or "").splitlines():
        if line.startswith(_RUNTIME_RESULT_MARKER):
            raw_json = line[len(_RUNTIME_RESULT_MARKER):].strip()
            try:
                obj = json.loads(raw_json)
                if isinstance(obj, dict):
                    parsed_marker = obj
            except Exception:
                pass
    err_raw = (
        parsed_marker.get("error")
        or res.error_message
        or ((res.stderr or "").strip()[-400:] if res.status != "passed" else None)
    )
    err_clean = redact_secrets(str(err_raw))[:400] if err_raw else None
    http_status = parsed_marker.get("http_status")
    if isinstance(http_status, bool) or not isinstance(http_status, int):
        http_status = None
    timed_out = bool(parsed_marker.get("timed_out") or res.timed_out or res.status == "timeout")
    ready = bool(parsed_marker.get("ready"))
    duration_ms = parsed_marker.get("duration_ms")
    if not isinstance(duration_ms, int):
        duration_ms = int(res.duration_ms or 0)
    return {
        "status": STATUS_PASSED if res.status == "passed" else STATUS_FAILED,
        "stack": str(parsed_marker.get("stack") or stage_item.stack or stage_item.adapter),
        "startup_category": str(parsed_marker.get("startup_category") or stage_item.startup_category or "unknown"),
        "exit_code": res.exit_code,
        "ready": ready,
        "http_status": http_status,
        "probe_path": parsed_marker.get("probe_path"),
        "timed_out": timed_out,
        "timeout_seconds": int(stage_item.config.timeout_seconds),
        "duration_ms": duration_ms,
        "error_summary": err_clean,
        "relevant_files": list(stage_item.relevant_files),
    }


_API_RUNTIME_RESULT_MARKER = "__ASCEN_API_RUNTIME_RESULT__="
_SENSITIVE_JSON_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|api[_-]?key|auth|credential|cookie|jwt|private[_-]?key|email)"
)
_EXTERNAL_DB_NAMES = frozenset({"postgresql", "mysql", "mongodb", "redis"})


def _requires_api_runtime_verification(
    profile: ProjectProfile,
    api_stages: list[SandboxStage],
) -> bool:
    """Returns True for web/API backend projects that require live API verification for FULLY_VERIFIED."""
    if api_stages:
        return True
    if any(fw in _WEB_BACKEND_FRAMEWORKS for fw in (profile.backend_frameworks or [])):
        return True
    return profile.architecture in ("backend", "fullstack")


def _is_safe_isolated_test_db(files: dict[str, str], profile: ProjectProfile) -> tuple[bool, Optional[str]]:
    """Determines whether destructive CRUD API tests (POST/PUT/PATCH/DELETE) can run safely.

    Returns (is_safe, reason_if_unsafe). Never permits destructive requests against unknown,
    production, or host databases (including backend/data/ascen_engine.db).
    """
    all_text = "\n".join(files.values())
    low_text = all_text.lower()
    if "ascen_engine.db" in low_text or "backend/data/" in low_text:
        return False, "References ASCEN internal database path; destructive API tests skipped."
    has_in_memory_db = bool(
        re.search(
            r"sqlite:///:memory:|jdbc:h2:mem:|mongodb-memory-server|new\s+Map\s*\(|let\s+\w+\s*=\s*\[\s*\]|const\s+\w+\s*=\s*\[\s*\]",
            all_text,
            re.IGNORECASE,
        )
    )
    has_external_db = any(db in _EXTERNAL_DB_NAMES for db in (profile.databases or []))
    if has_external_db and not has_in_memory_db:
        ext_list = ", ".join(sorted(db for db in profile.databases if db in _EXTERNAL_DB_NAMES))
        return (
            False,
            f"External database ({ext_list}) detected without isolated ephemeral/in-memory test DB; "
            "destructive operations skipped.",
        )
    if re.search(r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://(?!.*(?:localhost|127\.0\.0\.1))", low_text):
        return False, "Remote database URL detected; destructive API tests skipped."
    if re.search(r"jdbc:(?:mysql|postgresql)://(?!.*\$\{)", low_text):
        return False, "Hardcoded external JDBC URL detected without isolated test override; destructive API tests skipped."
    return True, None


def _build_synthetic_payload(fields: set[str], run_tag: str) -> dict[str, Any]:
    """Builds a unique, non-secret synthetic JSON payload for safe CRUD testing."""
    payload: dict[str, Any] = {}
    for raw_f in sorted(fields):
        low = raw_f.lower()
        if low in ("id", "_id", "created_at", "updated_at", "createdat", "updatedat", "__v"):
            continue
        if any(k in low for k in ("password", "secret", "token", "hash", "salt")):
            continue
        if "email" in low:
            payload[raw_f] = f"ascen_{run_tag}@example.test"
        elif any(k in low for k in ("done", "completed", "active", "enabled", "verified")):
            payload[raw_f] = False
        elif any(k in low for k in ("age", "count", "qty", "quantity", "price", "amount", "score", "number", "rank")):
            payload[raw_f] = 1
        elif "date" in low:
            payload[raw_f] = "2026-01-01"
        else:
            payload[raw_f] = f"ascen-{run_tag}-{raw_f}"
    return payload


def _extract_auth_and_cors_flags(files: dict[str, str], stack: str) -> tuple[bool, bool, list[str]]:
    """Returns (has_auth_hint, has_cors, known_frontend_origins)."""
    all_text = "\n".join(files.values())
    has_auth = bool(
        re.search(
            r"OAuth2PasswordBearer|HTTPBearer|get_current_user|@login_required|@jwt_required|"
            r"requireAuth|verifyToken|authenticateToken|SecurityFilterChain|@PreAuthorize",
            all_text,
        )
    )
    has_cors = bool(
        re.search(
            r"CORSMiddleware|flask_cors|CORS\s*\(|@CrossOrigin|addCorsMappings|CorsConfigurationSource|"
            r"\bcors\s*\(|Access-Control-Allow-Origin",
            all_text,
        )
    )
    origins: list[str] = []
    for om in re.findall(r"""["'](https?://(?:localhost|127\.0\.0\.1)(?::\d+)?)["']""", all_text):
        if om not in origins:
            origins.append(om)
    if not origins and any(
        Path(p).name.lower() == "package.json" and "react" in (c or "").lower()
        for p, c in files.items()
    ):
        origins.append("http://localhost:5173")
    return has_auth, has_cors, origins[:2]


def _normalize_api_path(raw: str) -> str:
    p = (raw or "/").strip()
    if not p.startswith("/"):
        p = "/" + p
    p = re.sub(r"/+", "/", p)
    if len(p) > 1 and p.endswith("/"):
        p = p.rstrip("/")
    return p


def _match_entity_fields_for_path(
    path: str,
    entities: dict[str, dict[str, Any]],
) -> set[str]:
    """Matches a route like /api/tasks or /api/tasks/{id} to extracted entity fields."""
    segs = [s.lower() for s in path.strip("/").split("/") if s and not s.startswith("{") and not s.startswith(":") and s != "api"]
    if not segs:
        return set()
    last = segs[-1]
    candidates = [last]
    if last.endswith("ies") and len(last) > 3:
        candidates.append(last[:-3] + "y")
    elif last.endswith("es") and len(last) > 3:
        candidates.append(last[:-2])
    elif last.endswith("s") and len(last) > 2:
        candidates.append(last[:-1])
    for cand in candidates:
        ent = entities.get(cand)
        if ent and ent.get("fields"):
            return set(ent["fields"])
        for ek, ev in entities.items():
            if ek.startswith(cand) and ev.get("fields"):
                return set(ev["fields"])
    return set()


def _discover_api_endpoints(files: dict[str, str], stack: str) -> list[dict[str, Any]]:
    """Discovers actual backend endpoints and HTTP methods from source code (never invents routes)."""
    endpoints: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(
        method: str,
        path: str,
        source_file: str,
        *,
        expected_statuses: Optional[list[int]] = None,
        is_protected: bool = False,
    ) -> None:
        verb = method.upper()
        norm_p = _normalize_api_path(path)
        if verb not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            return
        if (verb, norm_p) in seen:
            return
        seen.add((verb, norm_p))
        if expected_statuses:
            exp = list(expected_statuses)
        elif verb == "POST":
            exp = [200, 201]
        elif verb == "DELETE":
            exp = [200, 204]
        else:
            exp = [200]
        endpoints.append({
            "method": verb,
            "path": norm_p,
            "source_file": source_file,
            "expected_statuses": exp,
            "is_protected": is_protected,
        })

    if stack == "fastapi":
        for rt in _resolve_fastapi_routes(files):
            _add(
                rt["method"],
                rt["path"],
                rt["source_file"],
                expected_statuses=rt["expected_statuses"],
                is_protected=rt["is_protected"],
            )
    elif stack == "flask":
        bp_prefixes: dict[str, str] = {}
        for p, c in files.items():
            if not p.endswith(".py"):
                continue
            for vname, pref in re.findall(r"""\b([A-Za-z_]\w*)\s*=\s*Blueprint\s*\([^)]*url_prefix\s*=\s*["']([^"']+)["']""", c or ""):
                bp_prefixes[vname] = pref.rstrip("/")
        for p, c in sorted(files.items()):
            if not p.endswith(".py"):
                continue
            src = c or ""
            for m in re.finditer(
                r"""@([A-Za-z_]\w*)\.route\s*\(\s*["']([^"']+)["']([^)]*)\)""",
                src,
            ):
                var_name, raw_path, tail = m.group(1), m.group(2), m.group(3) or ""
                pref = bp_prefixes.get(var_name, "")
                full_p = f"{pref}/{raw_path.lstrip('/')}" if pref and not raw_path.startswith(pref) else raw_path
                mm = re.search(r"methods\s*=\s*\[([^\]]+)\]", tail)
                verbs = re.findall(r"""["']([A-Za-z]+)["']""", mm.group(1)) if mm else ["GET"]
                fn_win = src[m.end() : m.end() + 200]
                is_prot = bool(re.search(r"@(?:login_required|jwt_required)", fn_win, re.IGNORECASE))
                for v in verbs:
                    _add(v, full_p, p, is_protected=is_prot)
            for m in re.finditer(r"""@([A-Za-z_]\w*)\.(get|post|put|patch|delete)\s*\(\s*["']([^"']+)["']""", src):
                var_name, verb, raw_path = m.group(1), m.group(2), m.group(3)
                pref = bp_prefixes.get(var_name, "")
                full_p = f"{pref}/{raw_path.lstrip('/')}" if pref and not raw_path.startswith(pref) else raw_path
                fn_win = src[m.end() : m.end() + 200]
                is_prot = bool(re.search(r"@(?:login_required|jwt_required)", fn_win, re.IGNORECASE))
                _add(verb, full_p, p, is_protected=is_prot)
    elif stack == "express":
        from app.agent.project_builder import _extract_express_mount_prefixes

        be_js = {
            p: c for p, c in files.items()
            if Path(p).suffix.lower() in (".js", ".ts", ".mjs", ".cjs")
        }
        mount_prefixes = _extract_express_mount_prefixes(be_js)
        for p, c in sorted(be_js.items()):
            src = c or ""
            raw_prefs = mount_prefixes.get(p)
            if isinstance(raw_prefs, str):
                prefs = [raw_prefs] if raw_prefs else [""]
            elif isinstance(raw_prefs, (list, tuple, set)):
                prefs = list(raw_prefs) or [""]
            else:
                prefs = [""]
            for m in re.finditer(
                r"""\b(?:app|router)\.(get|post|put|patch|delete)\s*\(\s*["']([^"']+)["']([^;\n]{0,160})""",
                src,
            ):
                verb, raw_path, tail = m.group(1), m.group(2), m.group(3) or ""
                is_prot = bool(re.search(r"\b(?:auth|authenticate|requireAuth|verifyToken|protect|jwt)\b", tail, re.IGNORECASE))
                for pref in prefs:
                    full_p = f"{pref.rstrip('/')}/{raw_path.lstrip('/')}" if pref else raw_path
                    _add(verb, full_p, p, is_protected=is_prot)
    elif stack == "spring-boot":
        for p, c in sorted(files.items()):
            if not p.endswith(".java"):
                continue
            src = c or ""
            base_m = re.search(
                r"""@RequestMapping\s*\(\s*(?:value\s*=\s*|path\s*=\s*)?["']([^"']+)["']""",
                src,
            )
            base = base_m.group(1).rstrip("/") if base_m else ""
            has_cls_auth = bool(re.search(r"@PreAuthorize|@Secured", src))
            for m in re.finditer(
                r"""@(Get|Post|Put|Patch|Delete)Mapping\s*(?:\(\s*(?:(?:value|path)\s*=\s*)?["']([^"']*)["'][^)]*\)|\(\s*\))?""",
                src,
            ):
                verb, sub = m.group(1).upper(), (m.group(2) or "")
                full_p = f"{base}/{sub.lstrip('/')}" if sub else (base or "/")
                win = src[max(0, m.start() - 120) : m.end() + 220]
                exp = [201] if "CREATED" in win else ([204] if "NO_CONTENT" in win else None)
                is_prot = has_cls_auth or bool(re.search(r"@PreAuthorize|@Secured", win))
                _add(verb, full_p, p, expected_statuses=exp, is_protected=is_prot)
    return endpoints


def _discover_api_verification_plan(
    files: dict[str, str],
    stack: str,
    profile: ProjectProfile,
) -> dict[str, Any]:
    """Builds a bounded, contract-grounded live API verification plan with isolated test data."""
    import uuid
    from app.agent.project_builder import _extract_backend_entity_fields

    run_tag = uuid.uuid4().hex[:8]
    endpoints = _discover_api_endpoints(files, stack)
    entities = _extract_backend_entity_fields(files)
    safe_db, unsafe_reason = _is_safe_isolated_test_db(files, profile)
    has_auth_hint, has_cors, cors_origins = _extract_auth_and_cors_flags(files, stack)

    checks: list[dict[str, Any]] = []
    skipped_checks: list[dict[str, Any]] = []

    def _is_param_path(p: str) -> bool:
        return bool(re.search(r"\{[^}]+\}|:[A-Za-z_]\w*|<[^>]+>", p))

    def _collection_base(p: str) -> Optional[str]:
        m = re.match(r"^(.*?)/(?:\{[^}]+\}|:[A-Za-z_]\w*|<[^>]+>)$", p)
        return m.group(1) or "/" if m else None

    def _fill_param(p: str, val: str) -> str:
        return re.sub(r"\{[^}]+\}|:[A-Za-z_]\w*|<[^>]+>", val, p, count=1)

    methods_by_path: dict[str, set[str]] = {}
    for ep in endpoints:
        methods_by_path.setdefault(ep["path"], set()).add(ep["method"])

    # 1. Public parameterless GET checks
    paramless_gets = [ep for ep in endpoints if ep["method"] == "GET" and not _is_param_path(ep["path"])]
    for ep in paramless_gets[:5]:
        if ep["is_protected"]:
            checks.append({
                "kind": "auth_unauthenticated",
                "method": "GET",
                "path": ep["path"],
                "expected_statuses": [401, 403],
                "expected_fields": [],
                "body": None,
                "origin": None,
            })
        else:
            exp_fields = sorted(_match_entity_fields_for_path(ep["path"], entities))[:10]
            checks.append({
                "kind": "endpoint_get",
                "method": "GET",
                "path": ep["path"],
                "expected_statuses": ep["expected_statuses"],
                "expected_fields": exp_fields,
                "body": None,
                "origin": None,
            })

    # 2. Protected route auth check (if not already added)
    if has_auth_hint and not any(c["kind"] == "auth_unauthenticated" for c in checks):
        prot = next((ep for ep in endpoints if ep["is_protected"] and not _is_param_path(ep["path"])), None)
        if prot:
            checks.append({
                "kind": "auth_unauthenticated",
                "method": prot["method"],
                "path": prot["path"],
                "expected_statuses": [401, 403],
                "expected_fields": [],
                "body": None,
                "origin": None,
            })

    # 3. Missing-resource GET check on first parameterized GET route
    param_get = next((ep for ep in endpoints if ep["method"] == "GET" and _is_param_path(ep["path"]) and not ep["is_protected"]), None)
    if param_get:
        checks.append({
            "kind": "missing_resource",
            "method": "GET",
            "path": _fill_param(param_get["path"], f"ascen-missing-{run_tag}"),
            "expected_statuses": [404, 400, 422],
            "expected_fields": [],
            "body": None,
            "origin": None,
        })

    # 4. Wrong HTTP method check on a public GET-only route
    get_only = next(
        (ep for ep in paramless_gets if not ep["is_protected"] and methods_by_path.get(ep["path"]) == {"GET"}),
        None,
    )
    if get_only:
        checks.append({
            "kind": "wrong_method",
            "method": "DELETE",
            "path": get_only["path"],
            "expected_statuses": [405, 404, 400],
            "expected_fields": [],
            "body": None,
            "origin": None,
        })

    # 5. CRUD lifecycle & invalid payload check (STRICT safety gate!)
    post_ep = next((ep for ep in endpoints if ep["method"] == "POST" and not _is_param_path(ep["path"]) and not ep["is_protected"]), None)
    if post_ep:
        col_path = post_ep["path"]
        item_gets = [ep for ep in endpoints if ep["method"] == "GET" and _collection_base(ep["path"]) == col_path]
        item_puts = [ep for ep in endpoints if ep["method"] in ("PUT", "PATCH") and _collection_base(ep["path"]) == col_path]
        item_dels = [ep for ep in endpoints if ep["method"] == "DELETE" and _collection_base(ep["path"]) == col_path]
        ent_fields = _match_entity_fields_for_path(col_path, entities)
        if not safe_db:
            for verb, cat in [("POST", "crud_create"), ("PUT", "crud_update"), ("DELETE", "crud_delete")]:
                skipped_checks.append({
                    "status": STATUS_NOT_EXECUTED,
                    "stack": stack,
                    "path": col_path,
                    "method": verb,
                    "category": cat,
                    "expected_status": None,
                    "actual_status": None,
                    "content_type": None,
                    "contract_valid": None,
                    "response_summary": None,
                    "duration_ms": 0,
                    "skip_reason": unsafe_reason,
                    "error_detail": None,
                })
        elif ent_fields:
            create_payload = _build_synthetic_payload(ent_fields, run_tag)
            update_payload = _build_synthetic_payload(ent_fields, f"{run_tag}-upd")
            if create_payload:
                checks.append({
                    "kind": "invalid_payload",
                    "method": "POST",
                    "path": col_path,
                    "expected_statuses": [400, 422],
                    "expected_fields": [],
                    "body": {},
                    "origin": None,
                })
                checks.append({
                    "kind": "crud_create",
                    "method": "POST",
                    "path": col_path,
                    "expected_statuses": post_ep["expected_statuses"],
                    "expected_fields": sorted(k for k in create_payload if k in ent_fields)[:6],
                    "body": create_payload,
                    "origin": None,
                })
                if item_gets:
                    checks.append({
                        "kind": "crud_read",
                        "method": "GET",
                        "path": item_gets[0]["path"],
                        "expected_statuses": item_gets[0]["expected_statuses"],
                        "expected_fields": sorted(k for k in create_payload if k in ent_fields)[:6],
                        "body": None,
                        "origin": None,
                    })
                if item_puts:
                    checks.append({
                        "kind": "crud_update",
                        "method": item_puts[0]["method"],
                        "path": item_puts[0]["path"],
                        "expected_statuses": item_puts[0]["expected_statuses"],
                        "expected_fields": sorted(k for k in update_payload if k in ent_fields)[:6],
                        "body": update_payload,
                        "origin": None,
                    })
                if item_dels:
                    checks.append({
                        "kind": "crud_delete",
                        "method": "DELETE",
                        "path": item_dels[0]["path"],
                        "expected_statuses": item_dels[0]["expected_statuses"],
                        "expected_fields": [],
                        "body": None,
                        "origin": None,
                    })
                    if item_gets:
                        checks.append({
                            "kind": "crud_verify_deleted",
                            "method": "GET",
                            "path": item_gets[0]["path"],
                            "expected_statuses": [404, 410],
                            "expected_fields": [],
                            "body": None,
                            "origin": None,
                        })
        else:
            skipped_checks.append({
                "status": STATUS_NOT_VERIFIABLE,
                "stack": stack,
                "path": col_path,
                "method": "POST",
                "category": "crud_create",
                "expected_status": post_ep["expected_statuses"],
                "actual_status": None,
                "content_type": None,
                "contract_valid": None,
                "response_summary": None,
                "duration_ms": 0,
                "skip_reason": "Request payload schema could not be statically determined for POST endpoint.",
                "error_detail": None,
            })

    # 6. Basic CORS preflight check when CORS and frontend origins are known
    if has_cors and cors_origins and paramless_gets:
        target_p = paramless_gets[0]["path"]
        checks.append({
            "kind": "cors_preflight",
            "method": "OPTIONS",
            "path": target_p,
            "expected_statuses": [200, 204],
            "expected_fields": [],
            "body": None,
            "origin": cors_origins[0],
        })

    return {
        "stack": stack,
        "run_tag": run_tag,
        "safe_for_crud": safe_db,
        "unsafe_reason": unsafe_reason,
        "endpoints": endpoints,
        "checks": checks[:16],
        "skipped_checks": skipped_checks,
    }


def _build_python_api_probe_command(
    *,
    subdir: str,
    entry_module: str,
    framework: str,
    plan: dict[str, Any],
    timeout_seconds: int,
) -> str:
    """Builds an isolated, stdlib-only Python live HTTP API & CRUD verifier command."""
    import base64

    plan_json = json.dumps(plan)
    script = f"""import json, os, re, socket, subprocess, sys, time, urllib.error, urllib.request
t0 = time.monotonic()
plan = json.loads({plan_json!r})
framework = {framework!r}
entry = {entry_module!r}
sens_re = re.compile(r'(?i)(password|passwd|secret|token|api[_-]?key|auth|credential|cookie|jwt|private[_-]?key|email)')
def sanitize(obj):
    if isinstance(obj, dict):
        return {{k: ('[REDACTED]' if sens_re.search(str(k)) else sanitize(v)) for k, v in list(obj.items())[:12]}}
    if isinstance(obj, list):
        return [sanitize(x) for x in obj[:3]]
    if isinstance(obj, str):
        return obj[:80]
    return obj
def req(port, method, path, body=None, origin=None):
    hdrs = {{}}
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        hdrs['Content-Type'] = 'application/json'
    if origin:
        hdrs['Origin'] = origin
        hdrs['Access-Control-Request-Method'] = 'GET'
    r = urllib.request.Request(f'http://127.0.0.1:{{port}}{{path}}', data=data, headers=hdrs, method=method)
    t1 = time.monotonic()
    try:
        with urllib.request.urlopen(r, timeout=3.0) as resp:
            raw = resp.read(2048).decode('utf-8', errors='replace')
            return int(resp.status), resp.headers.get('Content-Type', ''), dict(resp.headers.items()), raw, int((time.monotonic() - t1) * 1000)
    except urllib.error.HTTPError as e:
        raw = (e.read(2048) or b'').decode('utf-8', errors='replace')
        return int(e.code), e.headers.get('Content-Type', '') if e.headers else '', dict(e.headers.items()) if e.headers else {{}}, raw, int((time.monotonic() - t1) * 1000)
with socket.socket() as s:
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
cmd = ([sys.executable, '-m', 'uvicorn', f'{{entry}}:app', '--host', '127.0.0.1', '--port', str(port)]
       if framework == 'fastapi' else
       [sys.executable, '-m', 'flask', '--app', entry, 'run', '--host', '127.0.0.1', '--port', str(port), '--no-reload'])
proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env={{**os.environ, 'PORT': str(port)}})
results = list(plan.get('skipped_checks') or [])
overall_err = None
try:
    deadline = t0 + max(8, {int(timeout_seconds) - 12})
    ready = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = (proc.stdout.read() or '')[-1000:] if proc.stdout else ''
            overall_err = f'Server exited early (code {{proc.returncode}}): {{out.strip()[:300]}}'
            break
        try:
            req(port, 'GET', '/')
            ready = True
            break
        except Exception:
            time.sleep(0.25)
    if not ready and not overall_err:
        overall_err = 'Server readiness timed out before API verification.'
    created_id = None
    if ready:
        for chk in plan.get('checks') or []:
            kind = chk['kind']
            path = chk['path']
            if kind in ('crud_read', 'crud_update', 'crud_delete', 'crud_verify_deleted'):
                if created_id is None:
                    results.append({{'status': 'NOT EXECUTED', 'stack': framework, 'path': path, 'method': chk['method'], 'category': kind, 'expected_status': chk.get('expected_statuses'), 'actual_status': None, 'content_type': None, 'contract_valid': None, 'response_summary': None, 'duration_ms': 0, 'skip_reason': 'Skipped because crud_create did not return an identifier.', 'error_detail': None}})
                    continue
                path = re.sub(r'\\{{[^}}]+\\}}|:[A-Za-z_]\\w*|<[^>]+>', str(created_id), path, count=1)
            try:
                code, ctype, hdrs, raw, dur = req(port, chk['method'], path, chk.get('body'), chk.get('origin'))
                exp = chk.get('expected_statuses') or []
                ok = code in exp if exp else (200 <= code < 400)
                cvalid = True if ok else False
                summary = None
                err = None
                parsed_json = None
                if 'json' in (ctype or '').lower() and raw.strip().startswith(('{{', '[')):
                    try:
                        parsed_json = json.loads(raw)
                        summary = json.dumps(sanitize(parsed_json))[:220]
                    except Exception:
                        cvalid = False if ok else cvalid
                        err = 'Invalid JSON response body.'
                elif raw.strip():
                    summary = f'non-json ({{len(raw)}} bytes)'
                if kind == 'crud_create' and ok and isinstance(parsed_json, dict):
                    created_id = parsed_json.get('id') if parsed_json.get('id') is not None else parsed_json.get('_id')
                exp_fields = chk.get('expected_fields') or []
                if ok and exp_fields and isinstance(parsed_json, dict):
                    missing = [f for f in exp_fields if f not in parsed_json]
                    if missing:
                        cvalid = False
                        ok = False
                        err = f'Missing expected JSON field(s): {{missing}}'
                if kind == 'cors_preflight':
                    acao = next((v for k, v in hdrs.items() if k.lower() == 'access-control-allow-origin'), None)
                    if not acao:
                        ok = False
                        cvalid = False
                        err = 'Missing Access-Control-Allow-Origin header on CORS preflight.'
                if not ok and not err:
                    err = f'Expected HTTP {{exp}}, got {{code}}'
                results.append({{'status': 'PASSED' if ok else 'FAILED', 'stack': framework, 'path': path, 'method': chk['method'], 'category': kind, 'expected_status': exp, 'actual_status': code, 'content_type': (ctype or '').split(';', 1)[0] or None, 'contract_valid': cvalid, 'response_summary': summary, 'duration_ms': dur, 'skip_reason': None, 'error_detail': err}})
            except Exception as e:
                results.append({{'status': 'FAILED', 'stack': framework, 'path': path, 'method': chk['method'], 'category': kind, 'expected_status': chk.get('expected_statuses'), 'actual_status': None, 'content_type': None, 'contract_valid': False, 'response_summary': None, 'duration_ms': 0, 'skip_reason': None, 'error_detail': f'Request error: {{type(e).__name__}}'}})
finally:
    if proc.poll() is None:
        proc.terminate()
        try: proc.wait(timeout=3)
        except Exception: proc.kill()
failed_n = sum(1 for r in results if r['status'] == 'FAILED')
passed_n = sum(1 for r in results if r['status'] == 'PASSED')
overall = 'FAILED' if (overall_err or failed_n > 0) else ('PASSED' if passed_n > 0 else 'NOT VERIFIABLE')
payload = {{'status': overall, 'stack': framework, 'duration_ms': int((time.monotonic() - t0) * 1000), 'error_summary': overall_err, 'checks': results}}
print('{_API_RUNTIME_RESULT_MARKER}' + json.dumps(payload), flush=True)
if overall == 'FAILED' and overall_err:
    print(overall_err, file=sys.stderr, flush=True)
sys.exit(0 if overall in ('PASSED', 'NOT VERIFIABLE') else 1)
"""
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return f"cd {shlex.quote(subdir)} && python -c \"import base64; exec(base64.b64decode('{b64}').decode())\""


def _build_node_api_probe_command(
    *,
    subdir: str,
    start_cmd: str,
    plan: dict[str, Any],
    timeout_seconds: int,
) -> str:
    """Builds an isolated, built-in Node.js live HTTP API & CRUD verifier command."""
    import base64

    plan_json = json.dumps(plan)
    js_script = f"""const {{ spawn }} = require('child_process');
const http = require('http');
const net = require('net');
const t0 = Date.now();
const plan = JSON.parse({json.dumps(plan_json)});
const sensRe = /(password|passwd|secret|token|api[_-]?key|auth|credential|cookie|jwt|private[_-]?key|email)/i;
function sanitize(v) {{
  if (Array.isArray(v)) return v.slice(0, 3).map(sanitize);
  if (v && typeof v === 'object') {{
    const out = {{}};
    for (const k of Object.keys(v).slice(0, 12)) out[k] = sensRe.test(k) ? '[REDACTED]' : sanitize(v[k]);
    return out;
  }}
  if (typeof v === 'string') return v.slice(0, 80);
  return v;
}}
function getFreePort() {{
  return new Promise((res, rej) => {{
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => {{ const p = s.address().port; s.close(() => res(p)); }});
    s.on('error', rej);
  }});
}}
function doReq(port, method, path, body, origin) {{
  return new Promise((resolve, reject) => {{
    const headers = {{}};
    let payload = null;
    if (body !== null && body !== undefined) {{
      payload = JSON.stringify(body);
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = Buffer.byteLength(payload);
    }}
    if (origin) {{
      headers['Origin'] = origin;
      headers['Access-Control-Request-Method'] = 'GET';
    }}
    const ts = Date.now();
    const r = http.request({{ host: '127.0.0.1', port, path, method, headers, timeout: 3000 }}, (resp) => {{
      let raw = '';
      resp.on('data', (c) => {{ if (raw.length < 2048) raw += c.toString(); }});
      resp.on('end', () => resolve({{ code: resp.statusCode || 0, ctype: String(resp.headers['content-type'] || ''), headers: resp.headers, raw, dur: Date.now() - ts }}));
    }});
    r.on('timeout', () => r.destroy(new Error('timeout')));
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  }});
}}
(async () => {{
  const port = await getFreePort();
  let logs = '', exited = false, exitCode = null;
  const child = spawn('sh', ['-c', {json.dumps(start_cmd)}], {{
    env: Object.assign({{}}, process.env, {{ PORT: String(port), HOST: '127.0.0.1', NODE_ENV: 'test' }}),
    stdio: ['ignore', 'pipe', 'pipe'],
  }});
  child.stdout.on('data', (d) => {{ logs = (logs + d.toString()).slice(-1000); }});
  child.stderr.on('data', (d) => {{ logs = (logs + d.toString()).slice(-1000); }});
  child.on('exit', (c) => {{ exited = true; exitCode = c; }});
  const results = Array.isArray(plan.skipped_checks) ? [...plan.skipped_checks] : [];
  let overallErr = null;
  try {{
    const deadline = t0 + Math.max(8000, {int(timeout_seconds - 12) * 1000});
    let ready = false;
    while (Date.now() < deadline) {{
      if (exited) {{ overallErr = 'Server exited early (code ' + exitCode + '): ' + logs.trim().slice(0, 300); break; }}
      try {{ await doReq(port, 'GET', '/', null, null); ready = true; break; }} catch (_) {{ await new Promise((r) => setTimeout(r, 250)); }}
    }}
    if (!ready && !overallErr) overallErr = 'Server readiness timed out before API verification.';
    let createdId = null;
    if (ready) {{
      for (const chk of (plan.checks || [])) {{
        let path = chk.path;
        if (['crud_read', 'crud_update', 'crud_delete', 'crud_verify_deleted'].includes(chk.kind)) {{
          if (createdId === null) {{
            results.push({{ status: 'NOT EXECUTED', stack: 'express', path, method: chk.method, category: chk.kind, expected_status: chk.expected_statuses, actual_status: null, content_type: null, contract_valid: null, response_summary: null, duration_ms: 0, skip_reason: 'Skipped because crud_create did not return an identifier.', error_detail: null }});
            continue;
          }}
          path = path.replace(/\\{{[^}}]+\\}}|:[A-Za-z_]\\w*|<[^>]+>/, String(createdId));
        }}
        try {{
          const r = await doReq(port, chk.method, path, chk.body ?? null, chk.origin || null);
          const exp = chk.expected_statuses || [];
          let ok = exp.length ? exp.includes(r.code) : (r.code >= 200 && r.code < 400);
          let cvalid = ok, summary = null, err = null, parsed = null;
          if (r.ctype.toLowerCase().includes('json') && /^[\\{{\\[]/.test(r.raw.trim())) {{
            try {{ parsed = JSON.parse(r.raw); summary = JSON.stringify(sanitize(parsed)).slice(0, 220); }} catch (_) {{ if (ok) cvalid = false; err = 'Invalid JSON response body.'; }}
          }} else if (r.raw.trim()) {{
            summary = 'non-json (' + r.raw.length + ' bytes)';
          }}
          if (chk.kind === 'crud_create' && ok && parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {{
            createdId = parsed.id !== undefined ? parsed.id : (parsed._id !== undefined ? parsed._id : null);
          }}
          if (ok && Array.isArray(chk.expected_fields) && chk.expected_fields.length && parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {{
            const missing = chk.expected_fields.filter((f) => !(f in parsed));
            if (missing.length) {{ ok = false; cvalid = false; err = 'Missing expected JSON field(s): ' + missing.join(','); }}
          }}
          if (chk.kind === 'cors_preflight' && !r.headers['access-control-allow-origin']) {{
            ok = false; cvalid = false; err = 'Missing Access-Control-Allow-Origin header on CORS preflight.';
          }}
          if (!ok && !err) err = 'Expected HTTP [' + exp.join(',') + '], got ' + r.code;
          results.push({{ status: ok ? 'PASSED' : 'FAILED', stack: 'express', path, method: chk.method, category: chk.kind, expected_status: exp, actual_status: r.code, content_type: (r.ctype.split(';')[0] || null), contract_valid: cvalid, response_summary: summary, duration_ms: r.dur, skip_reason: null, error_detail: err }});
        }} catch (e) {{
          results.push({{ status: 'FAILED', stack: 'express', path, method: chk.method, category: chk.kind, expected_status: chk.expected_statuses, actual_status: null, content_type: null, contract_valid: false, response_summary: null, duration_ms: 0, skip_reason: null, error_detail: 'Request error: ' + (e && e.message ? e.message : 'error') }});
        }}
      }}
    }}
  }} finally {{
    try {{ if (!exited) child.kill('SIGTERM'); }} catch (_) {{}}
  }}
  const failedN = results.filter((x) => x.status === 'FAILED').length;
  const passedN = results.filter((x) => x.status === 'PASSED').length;
  const status = (overallErr || failedN > 0) ? 'FAILED' : (passedN > 0 ? 'PASSED' : 'NOT VERIFIABLE');
  const out = {{ status, stack: 'express', duration_ms: Date.now() - t0, error_summary: overallErr, checks: results }};
  console.log('{_API_RUNTIME_RESULT_MARKER}' + JSON.stringify(out));
  if (status === 'FAILED' && overallErr) console.error(overallErr);
  process.exit((status === 'PASSED' || status === 'NOT VERIFIABLE') ? 0 : 1);
}})();
"""
    b64 = base64.b64encode(js_script.encode("utf-8")).decode("ascii")
    return f"cd {shlex.quote(subdir)} && node -e \"eval(Buffer.from('{b64}','base64').toString())\""


def _build_spring_api_probe_command(
    *,
    subdir: str,
    build_tool: str,
    plan: dict[str, Any],
    timeout_seconds: int,
) -> str:
    """Builds a POSIX shell Spring Boot live API probe (reuses JAR or offline Maven/Gradle)."""
    port = 18081
    max_wait = max(15, int(timeout_seconds) - 15)
    launch = (
        f'JAR=$(ls build/libs/*.jar 2>/dev/null | grep -v -- "-plain\\.jar" | head -n 1); '
        f'if [ -n "$JAR" ]; then java -jar "$JAR" --server.address=127.0.0.1 --server.port={port}; '
        f'else gradle bootRun --offline --no-daemon --args="--server.address=127.0.0.1 --server.port={port}"; fi'
        if build_tool == "gradle"
        else
        f'JAR=$(ls target/*.jar 2>/dev/null | grep -v -- "sources\\|javadoc\\|original-" | head -n 1); '
        f'if [ -n "$JAR" ]; then java -jar "$JAR" --server.address=127.0.0.1 --server.port={port}; '
        f'else mvn -B -o spring-boot:run -Dspring-boot.run.arguments="--server.address=127.0.0.1 --server.port={port}"; fi'
    )
    # Run conservative non-destructive GET/wrong-method/CORS/missing-resource checks via curl
    # (CRUD mutations require safe JSON ID extraction; emitted honestly as NOT VERIFIABLE if skipped)
    check_cmds: list[str] = []
    for chk in (plan.get("checks") or [])[:8]:
        method = chk["method"]
        path = chk["path"]
        kind = chk["kind"]
        exp = chk.get("expected_statuses") or [200]
        if kind in ("crud_read", "crud_update", "crud_delete", "crud_verify_deleted"):
            check_cmds.append(
                f'ADD_CHK \'{{"status":"NOT VERIFIABLE","stack":"spring-boot","path":{json.dumps(path)},"method":"{method}","category":"{kind}","expected_status":{json.dumps(exp)},"actual_status":null,"content_type":null,"contract_valid":null,"response_summary":null,"duration_ms":0,"skip_reason":"Chained ID CRUD extraction requires JSON runtime parser in JVM container.","error_detail":null}}\''
            )
            continue
        data_flag = f"-H 'Content-Type: application/json' -d {shlex.quote(json.dumps(chk['body']))}" if chk.get("body") is not None else ""
        orig_flag = f"-H {shlex.quote('Origin: ' + chk['origin'])} -H 'Access-Control-Request-Method: GET'" if chk.get("origin") else ""
        exp_cond = " || ".join(f'[ "$C" = "{code}" ]' for code in exp)
        check_cmds.append(
            f'C=$(curl -sS -o /dev/null -w "%{{http_code}}" -X {method} {data_flag} {orig_flag} --max-time 4 http://127.0.0.1:{port}{shlex.quote(path)} 2>/dev/null || echo 000); '
            f'if {exp_cond}; then ST=PASSED; CV=true; ER=null; else ST=FAILED; CV=false; ER="\\"Expected {exp}, got $C\\""; FAILED=$((FAILED+1)); fi; '
            f'if [ "$ST" = "PASSED" ]; then PASSED=$((PASSED+1)); fi; '
            f'ADD_CHK "{{\\"status\\":\\"$ST\\",\\"stack\\":\\"spring-boot\\",\\"path\\":\\"{path}\\",\\"method\\":\\"{method}\\",\\"category\\":\\"{kind}\\",\\"expected_status\\":{json.dumps(exp)},\\"actual_status\\":${{C:-null}},\\"content_type\\":null,\\"contract_valid\\":$CV,\\"response_summary\\":null,\\"duration_ms\\":0,\\"skip_reason\\":null,\\"error_detail\\":$ER}}"'
        )
    body_cmds = "; ".join(check_cmds)
    return (
        f"cd {shlex.quote(subdir)} && "
        f"LOG=/tmp/ascen-spring-api.log; : > \"$LOG\"; "
        f"({launch}) >\"$LOG\" 2>&1 & PID=$!; "
        f"trap 'kill $PID 2>/dev/null || true' EXIT INT TERM; "
        f"ELAPSED=0; READY=0; "
        f"while [ $ELAPSED -lt {max_wait} ]; do "
        f"  if ! kill -0 $PID 2>/dev/null; then break; fi; "
        f"  C=$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 2 http://127.0.0.1:{port}/ 2>/dev/null || true); "
        f"  if [ -n \"$C\" ] && [ \"$C\" != \"000\" ]; then READY=1; break; fi; "
        f"  sleep 1; ELAPSED=$((ELAPSED+1)); "
        f"done; "
        f"PASSED=0; FAILED=0; CHKS=''; "
        f"ADD_CHK() {{ if [ -n \"$CHKS\" ]; then CHKS=\"$CHKS,$1\"; else CHKS=\"$1\"; fi; }}; "
        f"if [ $READY -eq 1 ]; then {body_cmds}; fi; "
        f"OVERALL='NOT VERIFIABLE'; OERR='null'; "
        f"if [ $READY -eq 0 ]; then OVERALL='FAILED'; OERR='\"Spring Boot server did not become ready for API verification\"'; "
        f"elif [ $FAILED -gt 0 ]; then OVERALL='FAILED'; "
        f"elif [ $PASSED -gt 0 ]; then OVERALL='PASSED'; fi; "
        f"printf '%s{{\"stack\":\"spring-boot\",\"status\":\"%s\",\"duration_ms\":%s,\"error_summary\":%s,\"checks\":[%s]}}\\n' "
        f"'{_API_RUNTIME_RESULT_MARKER}' \"$OVERALL\" \"$((ELAPSED*1000))\" \"$OERR\" \"$CHKS\"; "
        f"if [ \"$OVERALL\" = \"FAILED\" ]; then tail -n 50 \"$LOG\" >&2; exit 1; fi; exit 0"
    )


def _parse_api_runtime_probe_result(
    res: ExecutionResult,
    *,
    stage_item: SandboxStage,
) -> dict[str, Any]:
    """Parses and redacts structured api_runtime results; missing marker is honestly NOT VERIFIABLE."""
    from app.sandbox.docker_runner import redact_secrets

    parsed: Optional[dict[str, Any]] = None
    for line in (res.stdout or "").splitlines():
        if line.startswith(_API_RUNTIME_RESULT_MARKER):
            try:
                obj = json.loads(line[len(_API_RUNTIME_RESULT_MARKER):].strip())
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                pass
    if parsed is None:
        if res.status == "passed":
            return {
                "status": STATUS_NOT_VERIFIABLE,
                "stack": stage_item.stack or stage_item.adapter,
                "duration_ms": int(res.duration_ms or 0),
                "passed_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "not_verifiable_count": 1,
                "error_summary": "API verification probe completed without emitting structured results.",
                "checks": [],
            }
        err_msg = redact_secrets(str(res.error_message or (res.stderr or "")[-400:]))[:400]
        return {
            "status": STATUS_FAILED,
            "stack": stage_item.stack or stage_item.adapter,
            "duration_ms": int(res.duration_ms or 0),
            "passed_count": 0,
            "failed_count": 1,
            "skipped_count": 0,
            "not_verifiable_count": 0,
            "error_summary": err_msg or "API runtime verification failed.",
            "checks": [],
        }

    raw_checks = [c for c in (parsed.get("checks") or []) if isinstance(c, dict)]
    clean_checks: list[dict[str, Any]] = []
    for c in raw_checks:
        summary = c.get("response_summary")
        err_d = c.get("error_detail")
        clean_checks.append({
            "status": str(c.get("status") or STATUS_NOT_VERIFIABLE),
            "stack": str(c.get("stack") or stage_item.stack or stage_item.adapter),
            "path": str(c.get("path") or "/"),
            "method": str(c.get("method") or "GET"),
            "category": str(c.get("category") or "endpoint_check"),
            "expected_status": c.get("expected_status"),
            "actual_status": c.get("actual_status"),
            "content_type": c.get("content_type"),
            "contract_valid": c.get("contract_valid"),
            "response_summary": redact_secrets(str(summary))[:240] if summary else None,
            "duration_ms": int(c.get("duration_ms") or 0),
            "skip_reason": redact_secrets(str(c["skip_reason"]))[:240] if c.get("skip_reason") else None,
            "error_detail": redact_secrets(str(err_d))[:300] if err_d else None,
        })
    passed_n = sum(1 for c in clean_checks if c["status"] == STATUS_PASSED)
    failed_n = sum(1 for c in clean_checks if c["status"] == STATUS_FAILED)
    skipped_n = sum(1 for c in clean_checks if c["status"] == STATUS_NOT_EXECUTED)
    nv_n = sum(1 for c in clean_checks if c["status"] == STATUS_NOT_VERIFIABLE)
    raw_st = str(parsed.get("status") or "")
    if failed_n > 0 or res.status != "passed" or raw_st == STATUS_FAILED:
        status = STATUS_FAILED
    elif passed_n > 0 and raw_st == STATUS_PASSED:
        status = STATUS_PASSED
    else:
        status = STATUS_NOT_VERIFIABLE
    err_sum = parsed.get("error_summary")
    return {
        "status": status,
        "stack": str(parsed.get("stack") or stage_item.stack or stage_item.adapter),
        "duration_ms": int(parsed.get("duration_ms") or res.duration_ms or 0),
        "passed_count": passed_n,
        "failed_count": failed_n,
        "skipped_count": skipped_n,
        "not_verifiable_count": nv_n,
        "error_summary": redact_secrets(str(err_sum))[:400] if err_sum else None,
        "checks": clean_checks,
    }


def _parse_compose_services_and_deps(files: dict[str, str]) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]]]:
    """Minimal safe line parser for docker-compose/compose YAML services & depends_on edges."""
    services: dict[str, dict[str, Any]] = {}
    edges: list[tuple[str, str]] = []
    compose_files = [
        p for p in sorted(files.keys())
        if Path(p).name.lower() in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
    ]
    for cp in compose_files:
        text = files.get(cp) or ""
        in_services = False
        services_indent = -1
        cur_svc: Optional[str] = None
        cur_indent = -1
        in_depends = False
        dep_indent = -1
        for raw in text.splitlines():
            stripped = raw.split("#", 1)[0].rstrip()
            if not stripped.strip():
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            s = stripped.strip()
            if re.match(r"^services\s*:", s):
                in_services = True
                services_indent = indent
                cur_svc = None
                in_depends = False
                continue
            if in_services and indent <= services_indent and not s.startswith("-"):
                in_services = False
                cur_svc = None
                in_depends = False
                continue
            if not in_services:
                continue
            if cur_svc is None or (indent <= cur_indent and not s.startswith("-")):
                m_svc = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:$", s)
                if m_svc and indent > services_indent:
                    cur_svc = m_svc.group(1)
                    cur_indent = indent
                    in_depends = False
                    services.setdefault(cur_svc, {"image": None, "build": None, "source": cp})
                continue
            if in_depends:
                if indent <= dep_indent and not s.startswith("-"):
                    in_depends = False
                elif s.startswith("-"):
                    dep_name = s[1:].strip().strip("\"'")
                    if dep_name:
                        edges.append((cur_svc, dep_name))
                    continue
                else:
                    m_dep_map = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:", s)
                    if m_dep_map:
                        edges.append((cur_svc, m_dep_map.group(1)))
                    continue
            if re.match(r"^depends_on\s*:", s):
                in_depends = True
                dep_indent = indent
            elif re.match(r"^image\s*:\s*", s):
                services[cur_svc]["image"] = re.split(r"^image\s*:\s*", s, maxsplit=1)[1].strip().strip("\"'")
            elif re.match(r"^build\s*:", s):
                services[cur_svc]["build"] = True
    return services, edges


def build_service_dependency_graph(
    files: dict[str, str],
    profile: ProjectProfile,
) -> dict[str, Any]:
    """Builds a structured multi-service dependency graph with topological sort, cycle & missing-dep detection.

    Never invents services or dependencies; only derives nodes/edges from detected files,
    frameworks, databases, and compose manifests.
    """
    from app.sandbox.runtime_registry import get_database_runtime_spec, get_runtime_spec

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()

    def _add_node(
        svc_id: str,
        svc_name: str,
        svc_type: str,
        runtime_type: str,
        container_image: Optional[str],
        *,
        required: bool = True,
        subdir: str = ".",
        embedded: bool = False,
    ) -> None:
        if svc_id not in nodes:
            nodes[svc_id] = {
                "service_id": svc_id,
                "service_name": svc_name,
                "service_type": svc_type,
                "runtime_type": runtime_type,
                "container_image": container_image,
                "required": required,
                "subdir": subdir,
                "embedded": embedded,
            }

    def _add_edge(src: str, tgt: str, kind: str) -> None:
        if src == tgt:
            edges.append({"source": src, "target": tgt, "kind": kind})
            return
        if (src, tgt) not in seen_edges:
            seen_edges.add((src, tgt))
            edges.append({"source": src, "target": tgt, "kind": kind})

    # 1. Frontend service (if present)
    fe_pkgs = [
        p for p in sorted(files.keys())
        if Path(p).name.lower() == "package.json"
        and any(fw in (files[p] or "").lower() for fw in ("react", "vue", "svelte", "angular", "next", "vite"))
        and "express" not in (files[p] or "").lower()
    ]
    has_fe = bool(profile.frontend_frameworks and fe_pkgs)
    if has_fe:
        fe_dir = str(Path(fe_pkgs[0]).parent).replace("\\", "/") or "."
        fe_spec = get_runtime_spec("node")
        _add_node("frontend", "frontend", "frontend", "node", fe_spec.image, required=True, subdir=fe_dir)

    # 2. Backend service(s)
    backend_ids: list[str] = []
    if profile.backend_frameworks:
        be_manifests = sorted(
            p for p in files.keys()
            if (
                Path(p).name.lower() in ("requirements.txt", "pyproject.toml", "pom.xml", "build.gradle", "build.gradle.kts", "go.mod", "cargo.toml")
                or (Path(p).name.lower() == "package.json" and "express" in (files[p] or "").lower())
            )
        )
        # Group distinct backend roots (e.g. backend/, auth-service/, orders-service/)
        be_dirs: list[str] = []
        for mp in be_manifests:
            sd = str(Path(mp).parent).replace("\\", "/") or "."
            if fe_pkgs and sd == (str(Path(fe_pkgs[0]).parent).replace("\\", "/") or ".") and "express" not in (files[mp] or "").lower():
                continue
            if sd not in be_dirs:
                be_dirs.append(sd)
        if not be_dirs:
            be_dirs = ["."]
        for idx, sd in enumerate(be_dirs):
            if len(be_dirs) == 1:
                sid = "backend"
            else:
                clean_sd = re.sub(r"[^a-zA-Z0-9_-]", "-", Path(sd).name or f"backend-{idx}").strip("-").lower()
                sid = clean_sd or f"backend-{idx}"
            rt_key = (
                "java" if any(f in profile.backend_frameworks for f in ("spring-boot",))
                else ("node" if "express" in profile.backend_frameworks else ("python" if any(f in profile.backend_frameworks for f in ("fastapi", "flask", "django")) else (profile.languages[0] if profile.languages else "python")))
            )
            try:
                img = get_runtime_spec(rt_key).image
            except ValueError:
                img = None
            _add_node(sid, sid, "backend", rt_key, img, required=True, subdir=sd)
            backend_ids.append(sid)
            if has_fe:
                _add_edge("frontend", sid, "api_call")

    # 3. Database / cache services (only when detected in profile.databases)
    all_text_low = "\n".join(files.values()).lower()
    for db_name in sorted(profile.databases or []):
        if db_name == "h2":
            continue  # embedded JVM memory DB inside Spring Boot container
        spec = get_database_runtime_spec(db_name)
        if not spec:
            continue
        is_optional = (
            db_name == "redis"
            and not re.search(r"redis://|import\s+redis|require\(['\"]redis['\"]\)|ioredis|spring-boot-starter-data-redis", all_text_low)
        )
        sid = f"db-{db_name}"
        _add_node(
            sid,
            db_name,
            "cache" if db_name == "redis" else "database",
            db_name,
            spec.pinned_image,
            required=not is_optional,
            embedded=(db_name == "sqlite"),
        )
        for bid in backend_ids:
            _add_edge(bid, sid, "database" if db_name != "redis" else "cache")

    # 4. Compose-declared dependencies (supports cycles & missing services honestly)
    compose_svcs, compose_edges = _parse_compose_services_and_deps(files)
    if compose_svcs or compose_edges:
        for cname, cmeta in compose_svcs.items():
            # Avoid duplicating already-detected frontend/backend/db nodes with same name
            alias_id = cname.lower()
            if alias_id in nodes or f"db-{alias_id}" in nodes:
                continue
            if alias_id in ("postgres", "postgresql", "mysql", "mongo", "mongodb", "redis", "sqlite"):
                spec = get_database_runtime_spec(alias_id)
                _add_node(f"db-{alias_id}", alias_id, "cache" if alias_id == "redis" else "database", alias_id, spec.pinned_image if spec else cmeta.get("image"), required=True)
            else:
                _add_node(alias_id, cname, "backend", "compose", cmeta.get("image"), required=True)
        for src_raw, tgt_raw in compose_edges:
            src_id = src_raw.lower()
            tgt_id = tgt_raw.lower()
            if f"db-{src_id}" in nodes and src_id not in nodes:
                src_id = f"db-{src_id}"
            if f"db-{tgt_id}" in nodes and tgt_id not in nodes:
                tgt_id = f"db-{tgt_id}"
            _add_edge(src_id, tgt_id, "compose_depends_on")

    # 5. Missing dependencies
    missing_deps: list[str] = []
    valid_edges: list[dict[str, str]] = []
    for e in edges:
        if e["src" if "src" in e else "source"] not in nodes:
            continue
        tgt = e["target"]
        if tgt not in nodes:
            msg = f"{e['source']} -> {tgt} (missing required service '{tgt}')"
            if msg not in missing_deps:
                missing_deps.append(msg)
        else:
            valid_edges.append(e)

    # 6. Kahn's topological sort (dependencies start BEFORE dependents)
    dependents: dict[str, set[str]] = {nid: set() for nid in nodes}
    in_deg: dict[str, int] = {nid: 0 for nid in nodes}
    for e in valid_edges:
        src, tgt = e["source"], e["target"]
        if src == tgt:
            continue
        if src not in dependents[tgt]:
            dependents[tgt].add(src)
            in_deg[src] += 1

    queue = sorted(nid for nid, deg in in_deg.items() if deg == 0)
    startup_order: list[str] = []
    while queue:
        cur = queue.pop(0)
        startup_order.append(cur)
        for dep_of_cur in sorted(dependents[cur]):
            in_deg[dep_of_cur] -= 1
            if in_deg[dep_of_cur] == 0:
                queue.append(dep_of_cur)
        queue.sort()

    cyclic_nodes = sorted(nid for nid in nodes if nid not in startup_order)
    self_cycles = sorted(e["source"] for e in valid_edges if e["source"] == e["target"])
    circular_deps = sorted(set(cyclic_nodes + self_cycles))

    is_multi = len(nodes) >= 2 or bool(circular_deps) or bool(missing_deps)
    return {
        "is_multi_service": is_multi,
        "services": [nodes[k] for k in sorted(nodes.keys())],
        "edges": edges,
        "startup_order": startup_order,
        "circular_dependencies": circular_deps,
        "missing_dependencies": missing_deps,
    }


def _generate_ephemeral_db_credentials(db_type: str) -> dict[str, str]:
    """Generates isolated per-run ephemeral DB credentials (never logged or returned in reports)."""
    import secrets

    return {
        "db_name": f"ascen_ver_{secrets.token_hex(4)}",
        "db_user": f"ascen_u_{secrets.token_hex(3)}",
        "db_password": secrets.token_urlsafe(18),
        "db_type": db_type,
    }


def _verification_network_name(run_id: str) -> str:
    import hashlib

    digest = hashlib.sha256(f"ascen-ver-net:{run_id}".encode("utf-8")).hexdigest()[:16]
    return f"ascen-ver-{digest}"


# Stage 5.5 — Canonical database verification levels (never treated as equivalent)
DB_LEVEL_CONTAINER_VERIFIED = "DATABASE_CONTAINER_VERIFIED"
DB_LEVEL_CONNECTIVITY_VERIFIED = "DATABASE_CONNECTIVITY_VERIFIED"
DB_LEVEL_APP_OP_VERIFIED = "APPLICATION_DATABASE_OPERATION_VERIFIED"


def _build_redis_service_docker_args(
    *,
    container_name: str,
    network_name: str,
    network_alias: str,
) -> list[str]:
    """Builds hardened docker run args for an isolated, non-root, read-only Redis 7.2 container.

    Enforces: UID 65534:65534, --read-only, --cap-drop ALL, no-new-privileges,
    --ipc none, tmpfs /tmp only, zero published host ports, zero Docker socket,
    zero host secrets, and internal-only ascen-ver-* bridge network.
    """
    from app.sandbox.docker_runner import resolve_docker_binary
    from app.sandbox.runtime_registry import get_database_runtime_spec

    spec = get_database_runtime_spec("redis")
    if not spec or not spec.supports_hardened_non_root:
        raise ValueError("Redis hardened non-root runtime spec is unavailable.")
    if not re.fullmatch(r"ascen-ver-[a-f0-9]{12,24}", str(network_name or "")):
        raise ValueError(f"Invalid internal verification network name: {network_name!r}")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}", str(network_alias or "")):
        raise ValueError(f"Invalid Redis network alias: {network_alias!r}")

    docker_bin = resolve_docker_binary() or "docker"
    args = [
        docker_bin, "run", "-d", "--rm",
        "--name", container_name,
        "--cpus", "0.5",
        "--memory", spec.memory_limit,
        "--memory-swap", spec.memory_limit,
        "--pids-limit", str(int(spec.pids_limit)),
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "--ipc", "none",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "--network", network_name,
        "--network-alias", network_alias,
        spec.pinned_image,
        "redis-server",
        "--bind", "0.0.0.0",
        "--port", str(spec.default_port),
        "--protected-mode", "no",
        "--dir", "/tmp",
        "--appendonly", "no",
        "--save", "",
        "--daemonize", "no",
    ]
    if any("docker.sock" in str(a).lower() for a in args):
        raise ValueError("Docker socket exposure is strictly forbidden.")
    return args


def _build_redis_client_probe_command(
    *,
    host: str,
    port: int = 6379,
    timeout_seconds: int = 15,
) -> str:
    """Pure stdlib Python RESP2 probe verifying PING, SET, GET, DEL, and cleanup."""
    import base64

    script = f"""import socket, time, uuid
host = {host!r}
port = {int(port)}
deadline = time.monotonic() + max(3, {int(timeout_seconds)})
key = f"ascen_ver_{{uuid.uuid4().hex[:8]}}"
val = f"v_{{uuid.uuid4().hex[:8]}}"

def enc(*parts):
    out = [f"*{{len(parts)}}\\r\\n".encode()]
    for p in parts:
        b = str(p).encode()
        out.append(f"${{len(b)}}\\r\\n".encode() + b + b"\\r\\n")
    return b"".join(out)

def recv_line(sock):
    buf = b""
    while not buf.endswith(b"\\r\\n"):
        ch = sock.recv(1)
        if not ch:
            raise ConnectionError("EOF from redis")
        buf += ch
    return buf[:-2]

def cmd(sock, *parts):
    sock.sendall(enc(*parts))
    hdr = recv_line(sock)
    if hdr.startswith(b"+") or hdr.startswith(b":"):
        return hdr.decode(errors="replace")
    if hdr.startswith(b"$"):
        n = int(hdr[1:])
        if n < 0:
            return None
        data = b""
        while len(data) < n + 2:
            chunk = sock.recv(n + 2 - len(data))
            if not chunk:
                raise ConnectionError("Truncated bulk reply")
            data += chunk
        return data[:n].decode(errors="replace")
    raise RuntimeError(f"Redis error reply: {{hdr.decode(errors='replace')}}")

last_err = None
while time.monotonic() < deadline:
    try:
        with socket.create_connection((host, port), timeout=2.0) as s:
            s.settimeout(3.0)
            assert cmd(s, "PING") == "+PONG", "PING failed"
            assert cmd(s, "SET", key, val) == "+OK", "SET failed"
            assert cmd(s, "GET", key) == val, "GET mismatch"
            assert cmd(s, "DEL", key) == ":1", "DEL failed"
            assert cmd(s, "GET", key) is None, "Key still present after DEL"
            print("REDIS_OK")
            raise SystemExit(0)
    except SystemExit:
        raise
    except Exception as exc:
        last_err = exc
        time.sleep(0.25)
raise SystemExit(f"Redis probe failed: {{last_err}}")
"""
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return f"python -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""


class MultiServiceVerificationOrchestrator:
    """Coordinates isolated, dependency-ordered multi-service & database verification.

    Reuses DockerSandboxRunner & existing Stage 4.1/4.2 results. Never weakens Docker
    security invariants or touches the interactive service_manager approval workflow.
    """

    def __init__(self, runner: Optional[DockerSandboxRunner] = None) -> None:
        self.runner = runner or docker_runner

    async def _create_internal_network(self, network_name: str, run_id: str) -> bool:
        from app.sandbox.docker_runner import create_subprocess_compat, get_docker_semaphore, minimal_docker_env, resolve_docker_binary, run_process_bounded

        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return False
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "network", "create", "--driver", "bridge", "--internal",
                    "--label", "ascen.managed=true",
                    "--label", "ascen.purpose=verification",
                    "--label", f"ascen.run_id={run_id}",
                    network_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                await run_process_bounded(proc, timeout_seconds=12)
                return proc.returncode == 0
            except Exception:
                return False

    async def _remove_internal_network(self, network_name: str) -> bool:
        from app.sandbox.docker_runner import create_subprocess_compat, get_docker_semaphore, minimal_docker_env, resolve_docker_binary, run_process_bounded

        docker_bin = resolve_docker_binary()
        if not docker_bin or not network_name:
            return False
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "network", "rm", network_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                await run_process_bounded(proc, timeout_seconds=10)
                return proc.returncode == 0
            except Exception:
                return False

    async def _run_redis_container_harness(
        self,
        *,
        user_id: str,
        workspace_dir: Path,
        network_name: str,
        run_id: str,
        service_alias: str,
        timeout_seconds: int = 25,
    ) -> dict[str, Any]:
        """Starts hardened non-root Redis over internal network, runs RESP probe, and cleans up."""
        import time
        from app.sandbox.docker_runner import create_subprocess_compat, get_docker_semaphore, minimal_docker_env, redact_secrets, resolve_docker_binary, run_process_bounded

        t0 = time.monotonic()
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return {
                "ok": False,
                "container_started": False,
                "db_verification_level": None,
                "exit_code": None,
                "duration_ms": 0,
                "error_summary": "Docker CLI unavailable for Redis harness.",
                "cleanup_status": "not_needed",
            }
        container_name = f"ascen-redis-{run_id}"
        started = False
        cleaned = True
        try:
            start_args = _build_redis_service_docker_args(
                container_name=container_name,
                network_name=network_name,
                network_alias=service_alias,
            )
            async with get_docker_semaphore():
                proc = await create_subprocess_compat(
                    *start_args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                _, err_b = await run_process_bounded(proc, timeout_seconds=15)
                if proc.returncode != 0:
                    return {
                        "ok": False,
                        "container_started": False,
                        "db_verification_level": None,
                        "exit_code": proc.returncode,
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "error_summary": redact_secrets(err_b.decode("utf-8", errors="replace"))[:300] or "Redis container failed to start.",
                        "cleanup_status": "not_needed",
                    }
            started = True
            probe_cmd = _build_redis_client_probe_command(
                host=service_alias, port=6379, timeout_seconds=max(5, timeout_seconds - 8)
            )
            res = await self.runner.execute_in_sandbox(
                user_id=user_id,
                workspace_dir=workspace_dir,
                config=SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", probe_cmd],
                    allow_network=False,
                    read_only_root=True,
                    memory_limit="256m",
                    pids_limit=32,
                    timeout_seconds=timeout_seconds,
                    internal_network_name=network_name,
                    network_alias=f"probe-{run_id[:8]}",
                ),
            )
            ok = res.status == "passed" and "REDIS_OK" in (res.stdout or "")
            return {
                "ok": ok,
                "container_started": True,
                "db_verification_level": DB_LEVEL_CONNECTIVITY_VERIFIED if ok else DB_LEVEL_CONTAINER_VERIFIED,
                "exit_code": res.exit_code,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "error_summary": None if ok else redact_secrets(
                    str(res.stderr or "").strip() or str(res.error_message or "").strip() or "Redis RESP probe failed."
                )[:300],
                "cleanup_status": "cleaned",
            }
        except Exception as exc:
            return {
                "ok": False,
                "container_started": started,
                "db_verification_level": DB_LEVEL_CONTAINER_VERIFIED if started else None,
                "exit_code": None,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "error_summary": redact_secrets(str(exc))[:300],
                "cleanup_status": "failed" if started else "not_needed",
            }
        finally:
            if started:
                try:
                    async with get_docker_semaphore():
                        rm_p = await create_subprocess_compat(
                            docker_bin, "rm", "-f", container_name,
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.DEVNULL,
                            env=minimal_docker_env(),
                        )
                        await run_process_bounded(rm_p, timeout_seconds=10)
                        cleaned = rm_p.returncode == 0
                except Exception:
                    cleaned = False

    def _list_local_images(self) -> set[str]:
        fn = getattr(self.runner, "list_local_images", None)
        if callable(fn):
            res = fn()
            if isinstance(res, set):
                return res
        return set()

    async def verify_services(
        self,
        *,
        user_id: str,
        files: dict[str, str],
        profile: ProjectProfile,
        workspace_dir: Optional[Path],
        runtime_stage_status: str,
        api_stage_status: str,
        build_stage_status: str,
        docker_ok: bool,
    ) -> dict[str, Any]:
        import uuid
        from app.sandbox.docker_runner import redact_secrets
        from app.sandbox.runtime_registry import get_database_runtime_spec

        graph = build_service_dependency_graph(files, profile)
        if not graph["is_multi_service"]:
            return {
                "status": STATUS_NOT_APPLICABLE,
                "is_multi_service": False,
                "internal_network": None,
                "network_cleaned_up": True,
                "startup_order": list(graph["startup_order"]),
                "circular_dependencies": [],
                "missing_dependencies": [],
                "services": [],
                "edges": [],
                "error_summary": None,
            }

        svc_by_id = {s["service_id"]: s for s in graph["services"]}
        deps_by_id: dict[str, list[str]] = {sid: [] for sid in svc_by_id}
        for e in graph["edges"]:
            if e["source"] in deps_by_id and e["target"] in svc_by_id:
                deps_by_id[e["source"]].append(e["target"])

        # Structural dependency graph defects fail immediately without starting containers
        if graph["circular_dependencies"] or graph["missing_dependencies"]:
            errs = []
            if graph["circular_dependencies"]:
                errs.append(f"Circular service dependency detected: {', '.join(graph['circular_dependencies'])}")
            if graph["missing_dependencies"]:
                errs.append(f"Missing required service dependency: {'; '.join(graph['missing_dependencies'])}")
            return {
                "status": STATUS_FAILED,
                "is_multi_service": True,
                "internal_network": None,
                "network_cleaned_up": True,
                "startup_order": list(graph["startup_order"]),
                "circular_dependencies": list(graph["circular_dependencies"]),
                "missing_dependencies": list(graph["missing_dependencies"]),
                "services": [
                    {
                        "service_id": s["service_id"],
                        "service_name": s["service_name"],
                        "service_type": s["service_type"],
                        "runtime_type": s["runtime_type"],
                        "container_image": s["container_image"],
                        "required": bool(s["required"]),
                        "dependencies": sorted(deps_by_id.get(s["service_id"], [])),
                        "startup_order": idx,
                        "startup_status": STATUS_NOT_EXECUTED,
                        "readiness_status": STATUS_NOT_EXECUTED,
                        "health_check_result": STATUS_NOT_EXECUTED,
                        "db_connection_status": STATUS_NOT_APPLICABLE,
                        "inter_service_status": STATUS_NOT_EXECUTED,
                        "exit_code": None,
                        "duration_ms": 0,
                        "error_summary": "; ".join(errs),
                        "cleanup_status": "not_needed",
                        "skip_reason": "Skipped due to invalid service dependency graph.",
                    }
                    for idx, s in enumerate(graph["services"])
                ],
                "edges": list(graph["edges"]),
                "error_summary": "; ".join(errs)[:400],
            }

        if not docker_ok or workspace_dir is None:
            reason = (
                "Docker sandbox unavailable; multi-service verification was NOT executed on the host."
                if not docker_ok
                else "No isolated workspace directory mounted for multi-service verification."
            )
            return {
                "status": STATUS_NOT_EXECUTED,
                "is_multi_service": True,
                "internal_network": None,
                "network_cleaned_up": True,
                "startup_order": list(graph["startup_order"]),
                "circular_dependencies": [],
                "missing_dependencies": [],
                "services": [
                    {
                        "service_id": svc_by_id[sid]["service_id"],
                        "service_name": svc_by_id[sid]["service_name"],
                        "service_type": svc_by_id[sid]["service_type"],
                        "runtime_type": svc_by_id[sid]["runtime_type"],
                        "container_image": svc_by_id[sid]["container_image"],
                        "required": bool(svc_by_id[sid]["required"]),
                        "dependencies": sorted(deps_by_id.get(sid, [])),
                        "startup_order": idx,
                        "startup_status": STATUS_NOT_EXECUTED,
                        "readiness_status": STATUS_NOT_EXECUTED,
                        "health_check_result": STATUS_NOT_EXECUTED,
                        "db_connection_status": STATUS_NOT_EXECUTED if svc_by_id[sid]["service_type"] in ("database", "cache") else STATUS_NOT_APPLICABLE,
                        "inter_service_status": STATUS_NOT_EXECUTED,
                        "exit_code": None,
                        "duration_ms": 0,
                        "error_summary": reason,
                        "cleanup_status": "not_needed",
                        "skip_reason": reason,
                    }
                    for idx, sid in enumerate(graph["startup_order"])
                ],
                "edges": list(graph["edges"]),
                "error_summary": reason,
            }

        run_id = uuid.uuid4().hex[:12]
        local_images = self._list_local_images()
        needs_internal_net = any(
            svc_by_id[sid]["service_type"] in ("database", "cache")
            and not svc_by_id[sid].get("embedded")
            and (get_database_runtime_spec(svc_by_id[sid]["runtime_type"]) or type("_", (), {"supports_hardened_non_root": False})()).supports_hardened_non_root
            and svc_by_id[sid]["container_image"] in local_images
            for sid in graph["startup_order"]
        )
        internal_net: Optional[str] = None
        net_created = False
        net_cleaned = True
        svc_results: list[dict[str, Any]] = []
        status_by_id: dict[str, str] = {}

        try:
            if needs_internal_net:
                cand_net = _verification_network_name(run_id)
                net_created = await self._create_internal_network(cand_net, run_id)
                if net_created:
                    internal_net = cand_net

            for idx, sid in enumerate(graph["startup_order"]):
                svc = svc_by_id[sid]
                deps = sorted(deps_by_id.get(sid, []))
                req_failed_dep = next(
                    (
                        d for d in deps
                        if svc_by_id[d]["required"]
                        and status_by_id.get(d) in (STATUS_FAILED,)
                    ),
                    None,
                )
                req_skipped_dep = next(
                    (
                        d for d in deps
                        if svc_by_id[d]["required"]
                        and status_by_id.get(d) in (STATUS_NOT_EXECUTED, STATUS_NOT_VERIFIABLE)
                    ),
                    None,
                )
                if req_failed_dep:
                    reason = f"Blocked because required dependency '{req_failed_dep}' failed."
                    status_by_id[sid] = STATUS_NOT_EXECUTED
                    svc_results.append({
                        "service_id": sid,
                        "service_name": svc["service_name"],
                        "service_type": svc["service_type"],
                        "runtime_type": svc["runtime_type"],
                        "container_image": svc["container_image"],
                        "required": bool(svc["required"]),
                        "dependencies": deps,
                        "startup_order": idx,
                        "startup_status": STATUS_NOT_EXECUTED,
                        "readiness_status": STATUS_NOT_EXECUTED,
                        "health_check_result": STATUS_NOT_EXECUTED,
                        "db_connection_status": STATUS_NOT_EXECUTED if svc["service_type"] in ("database", "cache") else STATUS_NOT_APPLICABLE,
                        "inter_service_status": STATUS_NOT_EXECUTED,
                        "exit_code": None,
                        "duration_ms": 0,
                        "error_summary": reason,
                        "cleanup_status": "not_needed",
                        "skip_reason": reason,
                    })
                    continue

                if svc["service_type"] in ("database", "cache"):
                    db_spec = get_database_runtime_spec(svc["runtime_type"])
                    _ = _generate_ephemeral_db_credentials(svc["runtime_type"])
                    if svc["runtime_type"] == "sqlite":
                        # Isolated ephemeral SQLite DB creation, table, CRUD, transaction rollback, and cleanup
                        # NOTE: Use newline-separated statements (never ';' before 'try:') so `python -c` parses cleanly.
                        probe_script = (
                            "import os, sqlite3, tempfile\n"
                            "fd, p = tempfile.mkstemp(prefix='ascen_sq_', suffix='.db', dir='/tmp')\n"
                            "os.close(fd)\n"
                            "c = None\n"
                            "try:\n"
                            "    c = sqlite3.connect(p)\n"
                            "    c.execute('CREATE TABLE _ascen_t(id INTEGER PRIMARY KEY, v TEXT)')\n"
                            "    c.execute('INSERT INTO _ascen_t(v) VALUES (?)', ('ok',))\n"
                            "    c.commit()\n"
                            "    assert c.execute('SELECT v FROM _ascen_t').fetchone()[0] == 'ok'\n"
                            "    c.execute('UPDATE _ascen_t SET v=? WHERE id=1', ('updated',))\n"
                            "    c.commit()\n"
                            "    assert c.execute('SELECT v FROM _ascen_t').fetchone()[0] == 'updated'\n"
                            "    c.execute('INSERT INTO _ascen_t(v) VALUES (?)', ('rollback_me',))\n"
                            "    c.rollback()\n"
                            "    assert c.execute('SELECT COUNT(*) FROM _ascen_t').fetchone()[0] == 1\n"
                            "    c.execute('DELETE FROM _ascen_t WHERE id=1')\n"
                            "    c.commit()\n"
                            "    assert c.execute('SELECT COUNT(*) FROM _ascen_t').fetchone()[0] == 0\n"
                            "    print('SQLITE_OK')\n"
                            "    print('SQLITE_FULL_CRUD_ROLLBACK_OK')\n"
                            "finally:\n"
                            "    if c is not None:\n"
                            "        c.close()\n"
                            "    if os.path.exists(p):\n"
                            "        os.unlink(p)\n"
                        )
                        probe_cmd = f'python -c "{probe_script}"'
                        res = await self.runner.execute_in_sandbox(
                            user_id=user_id,
                            workspace_dir=workspace_dir,
                            config=SandboxConfig(
                                image="python:3.12-slim",
                                command=["sh", "-c", probe_cmd],
                                allow_network=False,
                                read_only_root=True,
                                memory_limit="256m",
                                pids_limit=32,
                                timeout_seconds=30,
                            ),
                        )
                        ok = res.status == "passed"
                        st = STATUS_PASSED if ok else STATUS_FAILED
                        status_by_id[sid] = st
                        svc_results.append({
                            "service_id": sid,
                            "service_name": svc["service_name"],
                            "service_type": svc["service_type"],
                            "runtime_type": svc["runtime_type"],
                            "container_image": "python:3.12-slim",
                            "required": bool(svc["required"]),
                            "dependencies": deps,
                            "startup_order": idx,
                            "startup_status": st,
                            "readiness_status": st,
                            "health_check_result": st,
                            "db_connection_status": st,
                            "db_verification_level": DB_LEVEL_CONNECTIVITY_VERIFIED if ok else None,
                            "inter_service_status": STATUS_NOT_APPLICABLE,
                            "exit_code": res.exit_code,
                            "duration_ms": int(res.duration_ms or 0),
                            "error_summary": None if ok else redact_secrets(
                                str(res.stderr or "").strip() or str(res.error_message or "").strip()
                            )[:300],
                            "cleanup_status": "cleaned",
                            "skip_reason": None,
                        })
                    elif not db_spec or not db_spec.supports_hardened_non_root:
                        reason = (
                            db_spec.limitation_reason
                            if db_spec and db_spec.limitation_reason
                            else f"Database '{svc['runtime_type']}' cannot run under hardened non-root/read-only restrictions."
                        )
                        status_by_id[sid] = STATUS_NOT_EXECUTED
                        svc_results.append({
                            "service_id": sid,
                            "service_name": svc["service_name"],
                            "service_type": svc["service_type"],
                            "runtime_type": svc["runtime_type"],
                            "container_image": svc["container_image"],
                            "required": bool(svc["required"]),
                            "dependencies": deps,
                            "startup_order": idx,
                            "startup_status": STATUS_NOT_EXECUTED,
                            "readiness_status": STATUS_NOT_EXECUTED,
                            "health_check_result": STATUS_NOT_EXECUTED,
                            "db_connection_status": STATUS_NOT_EXECUTED,
                            "db_verification_level": None,
                            "inter_service_status": STATUS_NOT_EXECUTED,
                            "exit_code": None,
                            "duration_ms": 0,
                            "error_summary": reason,
                            "cleanup_status": "not_needed",
                            "skip_reason": reason,
                        })
                    elif svc["container_image"] not in local_images or not internal_net:
                        reason = (
                            f"Pinned database image '{svc['container_image']}' is not present locally (no auto-pull)."
                            if svc["container_image"] not in local_images
                            else f"Isolated internal verification network could not be created for '{svc['service_name']}'."
                        )
                        status_by_id[sid] = STATUS_NOT_EXECUTED
                        svc_results.append({
                            "service_id": sid,
                            "service_name": svc["service_name"],
                            "service_type": svc["service_type"],
                            "runtime_type": svc["runtime_type"],
                            "container_image": svc["container_image"],
                            "required": bool(svc["required"]),
                            "dependencies": deps,
                            "startup_order": idx,
                            "startup_status": STATUS_NOT_EXECUTED,
                            "readiness_status": STATUS_NOT_EXECUTED,
                            "health_check_result": STATUS_NOT_EXECUTED,
                            "db_connection_status": STATUS_NOT_EXECUTED,
                            "db_verification_level": None,
                            "inter_service_status": STATUS_NOT_EXECUTED,
                            "exit_code": None,
                            "duration_ms": 0,
                            "error_summary": reason,
                            "cleanup_status": "not_needed",
                            "skip_reason": reason,
                        })
                    elif svc["runtime_type"] == "redis" and "python:3.12-slim" in local_images:
                        # Real hardened non-root Redis container harness over internal-only network
                        r_res = await self._run_redis_container_harness(
                            user_id=user_id,
                            workspace_dir=workspace_dir,
                            network_name=internal_net,
                            run_id=run_id,
                            service_alias=re.sub(r"[^a-zA-Z0-9_-]", "-", str(svc["service_name"] or "redis"))[:32] or "redis",
                        )
                        st = STATUS_PASSED if r_res["ok"] else STATUS_FAILED
                        status_by_id[sid] = st
                        svc_results.append({
                            "service_id": sid,
                            "service_name": svc["service_name"],
                            "service_type": svc["service_type"],
                            "runtime_type": svc["runtime_type"],
                            "container_image": svc["container_image"],
                            "required": bool(svc["required"]),
                            "dependencies": deps,
                            "startup_order": idx,
                            "startup_status": STATUS_PASSED if r_res.get("container_started") else STATUS_FAILED,
                            "readiness_status": st,
                            "health_check_result": st,
                            "db_connection_status": st,
                            "db_verification_level": r_res.get("db_verification_level"),
                            "inter_service_status": st,
                            "exit_code": r_res.get("exit_code"),
                            "duration_ms": int(r_res.get("duration_ms") or 0),
                            "error_summary": r_res.get("error_summary"),
                            "cleanup_status": r_res.get("cleanup_status", "cleaned"),
                            "skip_reason": None,
                        })
                    else:
                        # Redis client image missing locally (no auto-pull)
                        status_by_id[sid] = STATUS_NOT_EXECUTED
                        reason = f"'{svc['service_name']}' harness requires local 'python:3.12-slim' RESP probe image (no auto-pull)."
                        svc_results.append({
                            "service_id": sid,
                            "service_name": svc["service_name"],
                            "service_type": svc["service_type"],
                            "runtime_type": svc["runtime_type"],
                            "container_image": svc["container_image"],
                            "required": bool(svc["required"]),
                            "dependencies": deps,
                            "startup_order": idx,
                            "startup_status": STATUS_NOT_EXECUTED,
                            "readiness_status": STATUS_NOT_EXECUTED,
                            "health_check_result": STATUS_NOT_EXECUTED,
                            "db_connection_status": STATUS_NOT_EXECUTED,
                            "db_verification_level": None,
                            "inter_service_status": STATUS_NOT_EXECUTED,
                            "exit_code": None,
                            "duration_ms": 0,
                            "error_summary": reason,
                            "cleanup_status": "cleaned",
                            "skip_reason": reason,
                        })
                elif svc["service_type"] == "backend":
                    # Reuse Stage 4.1 runtime_stage_status & Stage 4.2 api_stage_status
                    if runtime_stage_status == STATUS_PASSED and api_stage_status == STATUS_PASSED:
                        st = STATUS_PASSED
                    elif STATUS_FAILED in (runtime_stage_status, api_stage_status):
                        st = STATUS_FAILED
                    else:
                        st = STATUS_NOT_EXECUTED
                    db_deps = [d for d in deps if svc_by_id[d]["service_type"] in ("database", "cache") and svc_by_id[d]["required"]]
                    if db_deps:
                        db_conn = (
                            STATUS_PASSED if all(status_by_id.get(d) == STATUS_PASSED for d in db_deps)
                            else (STATUS_FAILED if any(status_by_id.get(d) == STATUS_FAILED for d in db_deps) else STATUS_NOT_EXECUTED)
                        )
                        app_db_level = (
                            DB_LEVEL_APP_OP_VERIFIED
                            if (db_conn == STATUS_PASSED and runtime_stage_status == STATUS_PASSED and api_stage_status == STATUS_PASSED)
                            else (DB_LEVEL_CONNECTIVITY_VERIFIED if db_conn == STATUS_PASSED else None)
                        )
                    else:
                        db_conn = STATUS_NOT_APPLICABLE
                        app_db_level = None
                    inter_st = (
                        STATUS_PASSED if st == STATUS_PASSED and not req_skipped_dep
                        else (STATUS_FAILED if st == STATUS_FAILED else STATUS_NOT_EXECUTED)
                    )
                    status_by_id[sid] = st
                    err_sum = (
                        "Backend runtime/API verification failed." if st == STATUS_FAILED
                        else (f"Dependent DB/service '{req_skipped_dep}' was not executed." if req_skipped_dep else None)
                    )
                    svc_results.append({
                        "service_id": sid,
                        "service_name": svc["service_name"],
                        "service_type": svc["service_type"],
                        "runtime_type": svc["runtime_type"],
                        "container_image": svc["container_image"],
                        "required": bool(svc["required"]),
                        "dependencies": deps,
                        "startup_order": idx,
                        "startup_status": runtime_stage_status,
                        "readiness_status": runtime_stage_status,
                        "health_check_result": api_stage_status,
                        "db_connection_status": db_conn,
                        "db_verification_level": app_db_level,
                        "inter_service_status": inter_st,
                        "exit_code": None,
                        "duration_ms": 0,
                        "error_summary": err_sum,
                        "cleanup_status": "cleaned",
                        "skip_reason": err_sum if st == STATUS_NOT_EXECUTED else None,
                    })
                else:  # frontend
                    fe_st = build_stage_status if build_stage_status in (STATUS_PASSED, STATUS_FAILED) else STATUS_NOT_EXECUTED
                    inter_st = (
                        STATUS_PASSED if fe_st == STATUS_PASSED and not req_skipped_dep and not req_failed_dep
                        else (STATUS_FAILED if fe_st == STATUS_FAILED else STATUS_NOT_EXECUTED)
                    )
                    status_by_id[sid] = fe_st
                    svc_results.append({
                        "service_id": sid,
                        "service_name": svc["service_name"],
                        "service_type": svc["service_type"],
                        "runtime_type": svc["runtime_type"],
                        "container_image": svc["container_image"],
                        "required": bool(svc["required"]),
                        "dependencies": deps,
                        "startup_order": idx,
                        "startup_status": fe_st,
                        "readiness_status": fe_st,
                        "health_check_result": fe_st,
                        "db_connection_status": STATUS_NOT_APPLICABLE,
                        "inter_service_status": inter_st,
                        "exit_code": None,
                        "duration_ms": 0,
                        "error_summary": "Frontend build failed." if fe_st == STATUS_FAILED else None,
                        "cleanup_status": "cleaned",
                        "skip_reason": (f"Upstream service '{req_skipped_dep}' not verified." if req_skipped_dep else None),
                    })
        finally:
            if net_created and internal_net:
                net_cleaned = await self._remove_internal_network(internal_net)

        req_results = [r for r in svc_results if r["required"]]
        req_failed = [r for r in req_results if r["startup_status"] == STATUS_FAILED or r["db_connection_status"] == STATUS_FAILED]
        req_not_exec = [r for r in req_results if r["startup_status"] == STATUS_NOT_EXECUTED or r["db_connection_status"] == STATUS_NOT_EXECUTED or r["inter_service_status"] == STATUS_NOT_EXECUTED]
        if req_failed:
            overall = STATUS_FAILED
            err_summary = "; ".join(f"{r['service_name']}: {r['error_summary'] or 'failed'}" for r in req_failed[:4])
        elif req_not_exec:
            overall = STATUS_NOT_EXECUTED
            err_summary = "; ".join(f"{r['service_name']}: {r['skip_reason'] or r['error_summary'] or 'not executed'}" for r in req_not_exec[:4])
        else:
            overall = STATUS_PASSED
            err_summary = None

        return {
            "status": overall,
            "is_multi_service": True,
            "internal_network": internal_net,
            "network_cleaned_up": net_cleaned,
            "startup_order": list(graph["startup_order"]),
            "circular_dependencies": [],
            "missing_dependencies": [],
            "services": svc_results,
            "edges": list(graph["edges"]),
            "error_summary": redact_secrets(err_summary)[:400] if err_summary else None,
        }


class BaseVerificationAdapter(ABC):
    """Plugin interface for language/framework verification adapters."""

    name: str = "base"

    @abstractmethod
    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        """Return True if this adapter applies to the detected project."""

    @abstractmethod
    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        """Return static verification check results (non-executing)."""

    def dependency_stages(self, profile: ProjectProfile, files: dict[str, str], *, allow_network: bool) -> list[SandboxStage]:
        return []

    def build_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        return []

    def test_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        return []

    def runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        return []

    def api_runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        return []


class PythonAdapter(BaseVerificationAdapter):
    name = "python"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "python" in profile.languages or any(p.endswith(".py") for p in files)

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        py_files = {p: c for p, c in files.items() if p.endswith(".py")}
        bad_syntax = []
        for p, c in py_files.items():
            try:
                ast.parse(c, filename=p)
            except SyntaxError as exc:
                bad_syntax.append(f"{p}:{exc.lineno} ({exc.msg})")
        checks.append({
            "adapter": self.name,
            "name": "python_syntax",
            "status": STATUS_FAILED if bad_syntax else STATUS_PASSED,
            "passed": not bad_syntax,
            "required": True,
            "detail": f"Parsed {len(py_files)} Python file(s)" if not bad_syntax else f"Syntax errors: {', '.join(bad_syntax[:4])}",
        })
        has_deps = any(Path(p).name.lower() in ("requirements.txt", "pyproject.toml", "pipfile") for p in files)
        missing_py_deps = _find_missing_python_deps(files, allow_without_manifest=True)
        require_py_manifest = bool(profile.backend_frameworks or missing_py_deps)
        checks.append({
            "adapter": self.name,
            "name": "python_dependencies",
            "status": STATUS_PASSED if has_deps else STATUS_FAILED,
            "passed": has_deps,
            "required": require_py_manifest,
            "detail": "Dependency manifest declared" if has_deps else "Missing requirements.txt or pyproject.toml",
        })
        py_compat_issues = _find_python_framework_compat_issues(files)
        if py_compat_issues:
            checks.append({
                "adapter": self.name,
                "name": "python_framework_compatibility",
                "status": STATUS_FAILED,
                "passed": False,
                "required": False,
                "detail": f"Python/FastAPI compatibility issue(s): {'; '.join(py_compat_issues[:8])}",
            })
        if "fastapi" in profile.backend_frameworks:
            has_fa_app = any(re.search(r"\bFastAPI\s*\(", c or "") for c in py_files.values())
            checks.append({
                "adapter": self.name,
                "name": "fastapi_entrypoint",
                "status": STATUS_PASSED if has_fa_app else STATUS_FAILED,
                "passed": has_fa_app,
                "required": True,
                "detail": (
                    "FastAPI application entry point detected"
                    if has_fa_app
                    else "Missing FastAPI application entry point (no file instantiates FastAPI(...), e.g. main.py)"
                ),
            })
            fa_dup_prefixes = _find_fastapi_double_prefixes(files)
            checks.append({
                "adapter": self.name,
                "name": "fastapi_route_prefixes",
                "status": STATUS_FAILED if fa_dup_prefixes else STATUS_PASSED,
                "passed": not fa_dup_prefixes,
                "required": True,
                "detail": (
                    "All FastAPI router prefixes resolve cleanly without duplication"
                    if not fa_dup_prefixes
                    else f"Doubled FastAPI route prefix(es): {'; '.join(fa_dup_prefixes[:8])}"
                ),
            })
        if "flask" in profile.backend_frameworks:
            has_fl_app = any(re.search(r"\bFlask\s*\(", c or "") for c in py_files.values())
            checks.append({
                "adapter": self.name,
                "name": "flask_entrypoint",
                "status": STATUS_PASSED if has_fl_app else STATUS_FAILED,
                "passed": has_fl_app,
                "required": True,
                "detail": (
                    "Flask application entry point detected"
                    if has_fl_app
                    else "Missing Flask application entry point (no file instantiates Flask(...))"
                ),
            })
        if has_deps or missing_py_deps:
            checks.append({
                "adapter": self.name,
                "name": "python_declared_dependencies",
                "status": STATUS_FAILED if missing_py_deps else STATUS_PASSED,
                "passed": not missing_py_deps,
                "required": True,
                "detail": (
                    "All imported third-party Python packages are declared"
                    if not missing_py_deps
                    else f"Missing Python dependencies: {', '.join(missing_py_deps[:8])}"
                ),
            })
        unresolved_py = _find_unresolved_python_local_imports(files)
        checks.append({
            "adapter": self.name,
            "name": "python_local_imports_resolve",
            "status": STATUS_FAILED if unresolved_py else STATUS_PASSED,
            "passed": not unresolved_py,
            "required": True,
            "detail": (
                "All local Python imports resolve"
                if not unresolved_py
                else f"Unresolved local Python imports: {', '.join(unresolved_py[:10])}"
            ),
        })
        py_undefined = _find_python_undefined_names(files)
        checks.append({
            "adapter": self.name,
            "name": "python_undefined_names",
            "status": STATUS_FAILED if py_undefined else STATUS_PASSED,
            "passed": not py_undefined,
            "required": True,
            "detail": (
                "No undefined Python names detected"
                if not py_undefined
                else f"Undefined Python name(s): {'; '.join(py_undefined[:10])}"
            ),
        })
        py_cross_ref_issues = _find_python_cross_file_mismatches(files)
        checks.append({
            "adapter": self.name,
            "name": "python_cross_file_references",
            "status": STATUS_FAILED if py_cross_ref_issues else STATUS_PASSED,
            "passed": not py_cross_ref_issues,
            "required": True,
            "detail": (
                "All cross-file Python module/class calls match declared symbols"
                if not py_cross_ref_issues
                else f"Missing Python symbol(s): {'; '.join(py_cross_ref_issues[:8])}"
            ),
        })
        has_sa_models, sa_issues = _find_python_sqlalchemy_issues(files)
        if has_sa_models:
            checks.append({
                "adapter": self.name,
                "name": "python_sqlalchemy_model_fields",
                "status": STATUS_FAILED if sa_issues else STATUS_PASSED,
                "passed": not sa_issues,
                "required": True,
                "detail": (
                    "All SQLAlchemy ORM keys, foreign keys, and filter_by fields match model definitions"
                    if not sa_issues
                    else f"SQLAlchemy contract mismatch: {'; '.join(sa_issues[:8])}"
                ),
            })
        # Advisory: detect service modules not imported by any route/controller/entry file
        if profile.backend_frameworks:
            unwired_services: list[str] = []
            for p in sorted(py_files.keys()):
                low_p = p.lower().replace("\\", "/")
                if "/services/" not in f"/{low_p}" or Path(low_p).name == "__init__.py":
                    continue
                stem = Path(p).stem
                if not stem.endswith("_service"):
                    continue
                used = any(
                    other_p != p and stem in (other_c or "")
                    for other_p, other_c in py_files.items()
                )
                if not used:
                    unwired_services.append(p)
            if unwired_services:
                checks.append({
                    "adapter": self.name,
                    "name": "python_service_integration",
                    "status": STATUS_FAILED,
                    "passed": False,
                    "required": False,
                    "detail": f"Service module(s) without route/controller integration: {', '.join(unwired_services[:6])}",
                })
            if profile.databases:
                has_py_db_cfg = any(
                    re.search(
                        r"\b(?:create_engine|create_async_engine|DATABASE_URL|SQLALCHEMY_DATABASE_URI|sqlite3\.connect|MongoClient|AsyncIOMotorClient|psycopg|redis\.Redis)\b",
                        c or "",
                    )
                    for c in py_files.values()
                )
                checks.append({
                    "adapter": self.name,
                    "name": "python_database_config",
                    "status": STATUS_PASSED if has_py_db_cfg else STATUS_FAILED,
                    "passed": has_py_db_cfg,
                    "required": False,
                    "detail": (
                        "Database connection configuration detected for Python backend"
                        if has_py_db_cfg
                        else f"Detected database stack ({', '.join(profile.databases)}) without explicit connection configuration"
                    ),
                })
        py_compat_issues = _find_python_framework_compat_issues(files)
        if py_compat_issues:
            checks.append({
                "adapter": self.name,
                "name": "python_framework_compatibility",
                "status": STATUS_FAILED,
                "passed": False,
                "required": False,
                "detail": f"Python/FastAPI compatibility issue(s): {'; '.join(py_compat_issues[:8])}",
            })
        if "fastapi" in profile.backend_frameworks:
            has_pydantic = any(re.search(r"\bBaseModel\b", c or "") for c in py_files.values())
            has_err = any(re.search(r"\b(?:HTTPException|exception_handler)\b", c or "") for c in py_files.values())
            ok_fa = has_pydantic and has_err
            missing_parts = []
            if not has_pydantic:
                missing_parts.append("Pydantic BaseModel schemas")
            if not has_err:
                missing_parts.append("HTTPException/exception_handler error handling")
            checks.append({
                "adapter": self.name,
                "name": "fastapi_validation_and_error_handling",
                "status": STATUS_PASSED if ok_fa else STATUS_FAILED,
                "passed": ok_fa,
                "required": False,
                "detail": (
                    "FastAPI request/response validation and error handling detected"
                    if ok_fa
                    else f"Missing advisory FastAPI contracts: {', '.join(missing_parts)}"
                ),
            })
        return checks

    def _subdir(self, files: dict[str, str]) -> str:
        if any(p.startswith("backend/") and p.endswith(".py") for p in files):
            return "backend"
        return "."

    def dependency_stages(self, profile: ProjectProfile, files: dict[str, str], *, allow_network: bool) -> list[SandboxStage]:
        if not allow_network:
            return []
        sd = shlex.quote(self._subdir(files))
        spec = get_runtime_spec("python")
        req_path = "backend/requirements.txt" if self._subdir(files) == "backend" else "requirements.txt"
        if req_path not in files:
            return []
        return [
            SandboxStage(
                stage="dependencies",
                adapter=self.name,
                label="Install Python dependencies",
                config=SandboxConfig(
                    image=spec.image or "python:3.12-slim",
                    command=["sh", "-c", f"cd {sd} && pip install --no-cache-dir -r requirements.txt"],
                    allow_network=True,
                    writable_mount=True,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=120,
                ),
            )
        ]

    def build_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        sd = shlex.quote(self._subdir(files))
        spec = get_runtime_spec("python")
        return [
            SandboxStage(
                stage="build",
                adapter=self.name,
                label="Compile Python bytecode",
                config=SandboxConfig(
                    image=spec.image or "python:3.12-slim",
                    command=["sh", "-c", f"cd {sd} && PYTHONPYCACHEPREFIX=/tmp/pycache python -m compileall -q ."],
                    allow_network=False,
                    extra_env={**dict(spec.cache_env), "PYTHONPYCACHEPREFIX": "/tmp/pycache"},
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=60,
                ),
            )
        ]

    def test_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        sd = shlex.quote(self._subdir(files))
        spec = get_runtime_spec("python")
        has_tests = any("test" in Path(p).name.lower() and p.endswith(".py") for p in files)
        if not has_tests:
            return []
        cmd = "python -m pytest -q" if "pytest" in profile.test_frameworks else "python -m unittest discover -q"
        return [
            SandboxStage(
                stage="tests",
                adapter=self.name,
                label=f"Run Python tests ({cmd})",
                config=SandboxConfig(
                    image=spec.image or "python:3.12-slim",
                    command=["sh", "-c", f"cd {sd} && {cmd}"],
                    allow_network=False,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=90,
                ),
            )
        ]

    def runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        framework = (
            "fastapi" if "fastapi" in profile.backend_frameworks
            else ("flask" if "flask" in profile.backend_frameworks else None)
        )
        if not framework:
            return []
        subdir = self._subdir(files)
        entry = _detect_python_runtime_entry(files, subdir, framework)
        if not entry:
            return []
        entry_mod, entry_file = entry
        probe_paths = _discover_runtime_probe_paths(files, framework)
        timeout_s = 45
        cmd = _build_python_runtime_probe_command(
            subdir=subdir,
            entry_module=entry_mod,
            framework=framework,
            probe_paths=probe_paths,
            timeout_seconds=timeout_s,
        )
        spec = get_runtime_spec("python")
        label = (
            "FastAPI runtime startup & HTTP probe"
            if framework == "fastapi"
            else "Flask runtime startup & HTTP probe"
        )
        startup_cat = "asgi_uvicorn" if framework == "fastapi" else "wsgi_flask"
        return [
            SandboxStage(
                stage="runtime",
                adapter=self.name,
                label=label,
                config=SandboxConfig(
                    image=spec.image or "python:3.12-slim",
                    command=["sh", "-c", cmd],
                    allow_network=False,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=timeout_s,
                ),
                stack=framework,
                startup_category=startup_cat,
                relevant_files=(entry_file,),
                probe_paths=tuple(probe_paths),
            )
        ]

    def api_runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        framework = (
            "fastapi" if "fastapi" in profile.backend_frameworks
            else ("flask" if "flask" in profile.backend_frameworks else None)
        )
        if not framework:
            return []
        subdir = self._subdir(files)
        entry = _detect_python_runtime_entry(files, subdir, framework)
        if not entry:
            return []
        entry_mod, entry_file = entry
        plan = _discover_api_verification_plan(files, framework, profile)
        if not plan["checks"] and not plan["skipped_checks"]:
            return []
        timeout_s = 60
        cmd = _build_python_api_probe_command(
            subdir=subdir,
            entry_module=entry_mod,
            framework=framework,
            plan=plan,
            timeout_seconds=timeout_s,
        )
        spec = get_runtime_spec("python")
        return [
            SandboxStage(
                stage="api_runtime",
                adapter=self.name,
                label=f"{'FastAPI' if framework == 'fastapi' else 'Flask'} live API verification",
                config=SandboxConfig(
                    image=spec.image or "python:3.12-slim",
                    command=["sh", "-c", cmd],
                    allow_network=False,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=timeout_s,
                ),
                stack=framework,
                startup_category="asgi_uvicorn" if framework == "fastapi" else "wsgi_flask",
                relevant_files=(entry_file,),
            )
        ]


class JavaScriptNodeAdapter(BaseVerificationAdapter):
    name = "javascript"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return (
            "javascript" in profile.languages
            or "typescript" in profile.languages
            or any(
                Path(p).name.lower() == "package.json"
                or Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
                for p in files
            )
        )

    def _pkg_paths(self, files: dict[str, str]) -> list[str]:
        return sorted(p for p in files if Path(p).name.lower() == "package.json")

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        file_set = set(files.keys())
        _INVALID_NPM_DEPS = frozenset({"metadata", "viewport", "searchparams", "next-metadata"})
        for pkg_p in self._pkg_paths(files):
            try:
                pkg = json.loads(files[pkg_p])
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                bad_deps = sorted(k for k in deps if k.lower() in _INVALID_NPM_DEPS)
                if bad_deps:
                    ok = False
                    detail = f"Invalid/hallucinated npm package(s) in {pkg_p}: {', '.join(bad_deps)} (remove from dependencies)"
                else:
                    ok = len(deps) > 0
                    detail = f"Valid JSON ({len(deps)} dependencies)" if ok else "No dependencies declared"
            except json.JSONDecodeError as exc:
                ok = False
                detail = f"Invalid JSON: {exc.msg}"
            checks.append({
                "adapter": self.name,
                "name": f"package_json:{pkg_p}",
                "status": STATUS_PASSED if ok else STATUS_FAILED,
                "passed": ok,
                "required": True,
                "detail": detail,
            })

        if "tsconfig.json" in file_set or any(Path(p).name.lower() == "tsconfig.json" for p in files):
            ts_files = [p for p in files if Path(p).name.lower() == "tsconfig.json"]
            ts_bad = []
            for tp in ts_files:
                try:
                    json.loads(re.sub(r"//.*$", "", files[tp], flags=re.MULTILINE))
                except json.JSONDecodeError as exc:
                    ts_bad.append(f"{tp} ({exc.msg})")
            checks.append({
                "adapter": self.name,
                "name": "typescript_config",
                "status": STATUS_FAILED if ts_bad else STATUS_PASSED,
                "passed": not ts_bad,
                "required": True,
                "detail": f"Validated {len(ts_files)} tsconfig.json file(s)" if not ts_bad else f"Invalid tsconfig: {', '.join(ts_bad)}",
            })

        if "angular" in profile.frontend_frameworks:
            ng_file = next((p for p in files if Path(p).name.lower() == "angular.json"), None)
            ng_ok = True
            ng_detail = "angular.json present and valid" if ng_file else "Angular declared in package.json (angular.json missing)"
            if ng_file:
                try:
                    json.loads(files[ng_file])
                except json.JSONDecodeError as exc:
                    ng_ok = False
                    ng_detail = f"Invalid angular.json: {exc.msg}"
            checks.append({
                "adapter": self.name,
                "name": "angular_config",
                "status": STATUS_PASSED if (ng_ok and ng_file) else STATUS_FAILED,
                "passed": bool(ng_ok and ng_file),
                "required": bool(ng_file),
                "detail": ng_detail,
            })

        if "vue" in profile.frontend_frameworks:
            has_vue_cfg = any(Path(p).name.lower() in ("vue.config.js", "vite.config.js", "vite.config.ts") for p in files)
            checks.append({
                "adapter": self.name,
                "name": "vue_config",
                "status": STATUS_PASSED if has_vue_cfg else STATUS_FAILED,
                "passed": has_vue_cfg,
                "required": False,
                "detail": "Vue build configuration detected" if has_vue_cfg else "Missing vue.config.js or vite.config.js/ts",
            })

        cdn_hits = [
            p for p, c in files.items()
            if p.endswith((".html", ".js", ".jsx", ".ts", ".tsx"))
            and any(pat.search(c) for pat in _CDN_REACT_PATTERNS)
        ]
        if profile.frontend_frameworks:
            checks.append({
                "adapter": self.name,
                "name": "no_cdn_react_imports",
                "status": STATUS_FAILED if cdn_hits else STATUS_PASSED,
                "passed": not cdn_hits,
                "required": True,
                "detail": "No CDN React/Babel imports" if not cdn_hits else f"CDN imports in: {', '.join(cdn_hits)}",
            })

        broken = []
        for p, c in files.items():
            if Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
                for imp in _REL_JS_IMPORT_RE.findall(c):
                    if not _resolve_relative_js_import(p, imp, file_set):
                        broken.append(f"{p} -> {imp}")
        checks.append({
            "adapter": self.name,
            "name": "js_imports_resolve",
            "status": STATUS_FAILED if broken else STATUS_PASSED,
            "passed": not broken,
            "required": True,
            "detail": "All relative JS/TS/JSX imports resolve" if not broken else f"Unresolved: {', '.join(broken[:5])}",
        })
        if "express" in profile.backend_frameworks:
            js_files = {
                p: c for p, c in files.items()
                if Path(p).suffix.lower() in (".js", ".ts", ".mjs", ".cjs")
            }
            has_ex_app = any(re.search(r"\bexpress\s*\(", c or "") for c in js_files.values())
            if not has_ex_app:
                for pkg_p in self._pkg_paths(files):
                    try:
                        start_cmd = str((json.loads(files[pkg_p]).get("scripts") or {}).get("start") or "")
                    except Exception:
                        continue
                    m_entry = re.search(r"\bnode\s+([^\s&;]+)", start_cmd)
                    if m_entry:
                        pkg_dir = str(Path(pkg_p).parent).replace("\\", "/")
                        rel_entry = m_entry.group(1).lstrip("./")
                        full_entry = rel_entry if pkg_dir in ("", ".") else f"{pkg_dir}/{rel_entry}"
                        if full_entry in js_files and re.search(
                            r"""require\s*\(\s*["']express["']\)|from\s+["']express["']""",
                            js_files[full_entry] or "",
                        ):
                            has_ex_app = True
                            break
            checks.append({
                "adapter": self.name,
                "name": "express_entrypoint",
                "status": STATUS_PASSED if has_ex_app else STATUS_FAILED,
                "passed": has_ex_app,
                "required": True,
                "detail": (
                    "Express application entry point detected"
                    if has_ex_app
                    else "Missing Express application entry point (no file calls express())"
                ),
            })
        pkg_paths = self._pkg_paths(files)
        if not pkg_paths and (
            profile.frontend_frameworks
            or "express" in profile.backend_frameworks
            or any(Path(p).suffix.lower() in (".jsx", ".tsx") for p in files)
        ):
            checks.append({
                "adapter": self.name,
                "name": "package_json_present",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": "Missing package.json for JavaScript/React/Node application",
            })
        missing_js_deps = (
            _find_missing_js_deps(files, pkg_paths)
            if pkg_paths
            else _find_missing_js_deps_without_manifest(files)
        )
        if missing_js_deps:
            checks.append({
                "adapter": self.name,
                "name": "js_declared_dependencies",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"Missing npm dependencies: {', '.join(missing_js_deps[:8])}",
            })
        elif pkg_paths:
            checks.append({
                "adapter": self.name,
                "name": "js_declared_dependencies",
                "status": STATUS_PASSED,
                "passed": True,
                "required": True,
                "detail": "All imported npm packages are declared in package.json",
            })
        missing_react_ns = sorted(
            p for p, c in files.items()
            if Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx")
            and _REACT_NS_USAGE_RE.search(c or "")
            and not _REACT_NS_IMPORT_RE.search(c or "")
        )
        if missing_react_ns:
            checks.append({
                "adapter": self.name,
                "name": "js_react_namespace_import",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"Uses React.* without importing React: {', '.join(missing_react_ns[:6])}",
            })
        bad_named_exports = _find_missing_js_named_exports(files)
        if bad_named_exports:
            checks.append({
                "adapter": self.name,
                "name": "js_named_exports_match",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"Mismatched named JS exports: {'; '.join(bad_named_exports[:6])}",
            })
        missing_default_exports = _find_missing_js_default_exports(files)
        if missing_default_exports:
            checks.append({
                "adapter": self.name,
                "name": "js_default_export_present",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"Missing default JS export: {'; '.join(missing_default_exports[:6])}",
            })
        bad_service_contracts = _find_js_service_contract_issues(files)
        if bad_service_contracts:
            checks.append({
                "adapter": self.name,
                "name": "js_service_contracts",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"JS service/export contract mismatch: {'; '.join(bad_service_contracts[:6])}",
            })
        bad_react_props = _find_react_component_prop_mismatches(files)
        if bad_react_props:
            checks.append({
                "adapter": self.name,
                "name": "react_component_props",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"React component prop mismatch: {'; '.join(bad_react_props[:6])}",
            })
        fe_contract_issues = _find_frontend_contract_issues(files)
        if fe_contract_issues:
            checks.append({
                "adapter": self.name,
                "name": "frontend_contract_integrity",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"Frontend contract issue(s): {'; '.join(fe_contract_issues[:6])}",
            })
        css_syntax_issues = _find_css_syntax_issues(files)
        if css_syntax_issues:
            checks.append({
                "adapter": self.name,
                "name": "css_syntax",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"CSS syntax error(s): {'; '.join(css_syntax_issues[:6])}",
            })
        has_mongoose, bad_mongoose_fields = _find_mongoose_query_field_mismatches(files)
        if has_mongoose:
            checks.append({
                "adapter": self.name,
                "name": "js_mongoose_query_fields",
                "status": STATUS_FAILED if bad_mongoose_fields else STATUS_PASSED,
                "passed": not bad_mongoose_fields,
                "required": True,
                "detail": (
                    "All Mongoose query/update keys match declared schema fields"
                    if not bad_mongoose_fields
                    else f"Mongoose schema field mismatch: {'; '.join(bad_mongoose_fields[:8])}"
                ),
            })
        if "express" in profile.backend_frameworks:
            ex_js_files = {
                p: c for p, c in files.items()
                if Path(p).suffix.lower() in (".js", ".ts", ".mjs", ".cjs")
            }
            has_ex_err = any(
                re.search(r"\(\s*err(?:or)?\s*,\s*req\s*,\s*res\s*,\s*next\s*\)", c or "")
                for c in ex_js_files.values()
            )
            checks.append({
                "adapter": self.name,
                "name": "express_error_handling",
                "status": STATUS_PASSED if has_ex_err else STATUS_FAILED,
                "passed": has_ex_err,
                "required": False,
                "detail": (
                    "Express error-handling middleware (err, req, res, next) detected"
                    if has_ex_err
                    else "No Express 4-argument error-handling middleware detected"
                ),
            })
            has_ex_val = any(
                re.search(r"\b(?:express-validator|zod|joi|yup|ajv|validationResult)\b", c or "")
                for c in ex_js_files.values()
            )
            checks.append({
                "adapter": self.name,
                "name": "express_validation",
                "status": STATUS_PASSED if has_ex_val else STATUS_FAILED,
                "passed": has_ex_val,
                "required": False,
                "detail": (
                    "Express request validation library detected"
                    if has_ex_val
                    else "No Express schema validation library (zod/joi/yup/express-validator/ajv) detected"
                ),
            })
            if profile.databases:
                has_ex_db_cfg = any(
                    re.search(
                        r"\b(?:mongoose\.connect|new\s+Pool|createPool|new\s+Sequelize|PrismaClient|sqlite3|better-sqlite3|DATABASE_URL|MONGO(?:DB)?_URI)\b",
                        c or "",
                    )
                    for c in ex_js_files.values()
                )
                checks.append({
                    "adapter": self.name,
                    "name": "express_database_config",
                    "status": STATUS_PASSED if has_ex_db_cfg else STATUS_FAILED,
                    "passed": has_ex_db_cfg,
                    "required": False,
                    "detail": (
                        "Express database connection configuration detected"
                        if has_ex_db_cfg
                        else f"Detected database stack ({', '.join(profile.databases)}) without explicit DB connection config"
                    ),
                })
        # P0-4: React Router, CSS/Tailwind, Auth UI & Navigation runtime checks
        from app.agent.project_builder import validate_frontend_runtime_and_styling
        fe_val = validate_frontend_runtime_and_styling(files)
        for item in fe_val.get("results") or []:
            st = item["status"]
            is_pass = st == "PASS"
            checks.append({
                "adapter": self.name,
                "name": item["check"],
                "status": STATUS_PASSED if is_pass else (STATUS_NOT_EXECUTED if st == "NOT_VERIFIABLE" else STATUS_FAILED),
                "passed": is_pass,
                "required": True,
                "category": item["category"],
                "source_files": list(item.get("source_files") or []),
                "detail": item["reason"],
            })
        return checks

    def _detect_pkg_mgr(self, sd: str, files: dict[str, str]) -> str:
        prefix = "" if sd == "." else f"{sd}/"
        sub_names = {Path(p).name.lower() for p in files if (sd == "." or p.startswith(prefix))}
        if "pnpm-lock.yaml" in sub_names:
            return "pnpm"
        if "yarn.lock" in sub_names:
            return "yarn"
        if "bun.lockb" in sub_names or "bun.lock" in sub_names:
            return "bun"
        return "npm"

    def dependency_stages(self, profile: ProjectProfile, files: dict[str, str], *, allow_network: bool) -> list[SandboxStage]:
        if not allow_network:
            return []
        spec = get_runtime_spec("node")
        stages: list[SandboxStage] = []
        for pkg_p in self._pkg_paths(files):
            sd = str(Path(pkg_p).parent).replace("\\", "/") or "."
            pm = self._detect_pkg_mgr(sd, files)
            install_cmd = (
                "npm install --no-audit --no-fund" if pm == "npm"
                else ("pnpm install" if pm == "pnpm" else ("yarn install" if pm == "yarn" else "bun install"))
            )
            stages.append(
                SandboxStage(
                    stage="dependencies",
                    adapter=self.name,
                    label=f"Install JS dependencies ({pm} in {sd})",
                    config=SandboxConfig(
                        image=spec.image or "node:20-alpine",
                        command=["sh", "-c", f"cd {shlex.quote(sd)} && {install_cmd}"],
                        allow_network=True,
                        writable_mount=True,
                        extra_env=dict(spec.cache_env),
                        tmpfs_size=spec.default_tmpfs_size,
                        timeout_seconds=120,
                    ),
                )
            )
        return stages

    def build_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        spec = get_runtime_spec("node")
        stages: list[SandboxStage] = []
        for pkg_p in self._pkg_paths(files):
            try:
                scripts = (json.loads(files[pkg_p]).get("scripts") or {})
            except Exception:
                continue
            if "build" in scripts:
                sd = str(Path(pkg_p).parent).replace("\\", "/") or "."
                pm = self._detect_pkg_mgr(sd, files)
                stages.append(
                    SandboxStage(
                        stage="build",
                        adapter=self.name,
                        label=f"Build JS project ({pm} in {sd})",
                        config=SandboxConfig(
                            image=spec.image or "node:20-alpine",
                            command=["sh", "-c", f"cd {shlex.quote(sd)} && {pm} run build"],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            timeout_seconds=120,
                        ),
                    )
                )
        return stages

    def test_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        spec = get_runtime_spec("node")
        stages: list[SandboxStage] = []
        for pkg_p in self._pkg_paths(files):
            try:
                scripts = (json.loads(files[pkg_p]).get("scripts") or {})
            except Exception:
                continue
            test_cmd = str(scripts.get("test") or "").strip()
            # Never run npm's default failing placeholder script
            if test_cmd and "no test specified" not in test_cmd.lower():
                sd = str(Path(pkg_p).parent).replace("\\", "/") or "."
                pm = self._detect_pkg_mgr(sd, files)
                run_test = f"{pm} test" if pm in ("npm", "yarn", "bun") else "pnpm run test"
                stages.append(
                    SandboxStage(
                        stage="tests",
                        adapter=self.name,
                        label=f"Run JS tests ({pm} in {sd})",
                        config=SandboxConfig(
                            image=spec.image or "node:20-alpine",
                            command=["sh", "-c", f"cd {shlex.quote(sd)} && {run_test}"],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            timeout_seconds=90,
                        ),
                    )
                )
        return stages

    def runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        if "express" not in profile.backend_frameworks:
            return []
        spec = get_runtime_spec("node")
        probe_paths = _discover_runtime_probe_paths(files, "express")
        stages: list[SandboxStage] = []
        for pkg_p in self._pkg_paths(files):
            try:
                pkg_txt = files[pkg_p]
            except Exception:
                continue
            sd = str(Path(pkg_p).parent).replace("\\", "/") or "."
            # Skip frontend-only packages that don't depend on express
            if "express" not in (pkg_txt or "").lower():
                continue
            entry = _detect_node_runtime_entry(files, pkg_p)
            if not entry:
                continue
            start_cmd, entry_file, startup_cat = entry
            timeout_s = 45
            cmd = _build_node_runtime_probe_command(
                subdir=sd,
                start_cmd=start_cmd,
                probe_paths=probe_paths,
                timeout_seconds=timeout_s,
            )
            stages.append(
                SandboxStage(
                    stage="runtime",
                    adapter=self.name,
                    label=f"Node.js/Express runtime startup & HTTP probe ({sd})",
                    config=SandboxConfig(
                        image=spec.image or "node:20-alpine",
                        command=["sh", "-c", cmd],
                        allow_network=False,
                        writable_mount=False,
                        extra_env=dict(spec.cache_env),
                        tmpfs_size=spec.default_tmpfs_size,
                        timeout_seconds=timeout_s,
                    ),
                    stack="express",
                    startup_category=startup_cat,
                    relevant_files=(entry_file,),
                    probe_paths=tuple(probe_paths),
                )
            )
        return stages

    def api_runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        if "express" not in profile.backend_frameworks:
            return []
        spec = get_runtime_spec("node")
        stages: list[SandboxStage] = []
        for pkg_p in self._pkg_paths(files):
            if "express" not in (files.get(pkg_p) or "").lower():
                continue
            sd = str(Path(pkg_p).parent).replace("\\", "/") or "."
            entry = _detect_node_runtime_entry(files, pkg_p)
            if not entry:
                continue
            start_cmd, entry_file, startup_cat = entry
            plan = _discover_api_verification_plan(files, "express", profile)
            if not plan["checks"] and not plan["skipped_checks"]:
                continue
            timeout_s = 60
            cmd = _build_node_api_probe_command(
                subdir=sd,
                start_cmd=start_cmd,
                plan=plan,
                timeout_seconds=timeout_s,
            )
            stages.append(
                SandboxStage(
                    stage="api_runtime",
                    adapter=self.name,
                    label=f"Node.js/Express live API verification ({sd})",
                    config=SandboxConfig(
                        image=spec.image or "node:20-alpine",
                        command=["sh", "-c", cmd],
                        allow_network=False,
                        writable_mount=False,
                        extra_env=dict(spec.cache_env),
                        tmpfs_size=spec.default_tmpfs_size,
                        timeout_seconds=timeout_s,
                    ),
                    stack="express",
                    startup_category=startup_cat,
                    relevant_files=(entry_file,),
                )
            )
        return stages


_MISSING_OFFLINE_DEP_PATTERNS = (
    re.compile(r"offline mode", re.IGNORECASE),
    re.compile(r"has not been downloaded from it before", re.IGNORECASE),
    re.compile(r"cannot access\b.{0,120}\bin offline\b", re.IGNORECASE),
    re.compile(r"could not resolve dependencies", re.IGNORECASE),
    re.compile(r"no cached version of\b", re.IGNORECASE),
    re.compile(r"available for offline mode", re.IGNORECASE),
    re.compile(r"unable to load dependency", re.IGNORECASE),
    re.compile(r"\benotcached\b|\beoffline\b", re.IGNORECASE),
    re.compile(r"cannot find artifact|missing artifact", re.IGNORECASE),
)


def _is_missing_offline_dep_error(res: ExecutionResult) -> bool:
    """Returns True when an offline command failed because dependencies were not cached locally."""
    text = f"{res.stderr or ''}\n{res.stdout or ''}\n{res.error_message or ''}"
    # If the compiler/test runner explicitly reported code errors, treat as genuine FAILED
    if re.search(
        r"COMPILATION ERROR|cannot find symbol|AssertionError|TEST_FAILURE|Tests run:.*Failures:\s*[1-9]|FAILED\s+\S+",
        text,
    ):
        return False
    return any(p.search(text) for p in _MISSING_OFFLINE_DEP_PATTERNS)


def detect_offline_dependency_cache(
    tool: str,
    *,
    workspace_dir: Optional[Path] = None,
    subdir: str = ".",
    cache_root: Optional[Path] = None,
) -> dict[str, Any]:
    """Verifies whether a real, non-empty offline cache (or node_modules) exists.

    Never assumes a cache exists, never probes arbitrary host secrets/.env files,
    and never enables network access.
    """
    from app.core.config import get_settings

    t = (tool or "").strip().lower()
    if t == "npm":
        # 1. Check workspace-local node_modules first (non-empty directory with >= 1 entry)
        if workspace_dir is not None:
            nm_dir = (workspace_dir / subdir / "node_modules") if subdir not in ("", ".") else (workspace_dir / "node_modules")
            try:
                if nm_dir.exists() and nm_dir.is_dir() and any(nm_dir.iterdir()):
                    return {
                        "available": True,
                        "source": "workspace_node_modules",
                        "cache_path": nm_dir.resolve(),
                        "mount_target": None,
                        "reason": "node_modules directory present in workspace.",
                    }
            except OSError:
                pass
        base = cache_root if cache_root is not None else (get_settings().storage_path / "_offline_caches")
        cand = base / "npm"
        try:
            if cand.exists() and cand.is_dir():
                has_cacache = (cand / "_cacache").is_dir() and any((cand / "_cacache").rglob("*"))
                has_tgz = any(cand.rglob("*.tgz"))
                if has_cacache or has_tgz:
                    return {
                        "available": True,
                        "source": "prewarmed_cache",
                        "cache_path": cand.resolve(),
                        "mount_target": get_runtime_spec("node").cache_mount_path,
                        "reason": "Pre-warmed read-only npm cache verified.",
                    }
        except OSError:
            pass
        return {
            "available": False,
            "source": None,
            "cache_path": None,
            "mount_target": None,
            "reason": "No local node_modules or pre-warmed npm cache available offline.",
        }

    if t == "maven":
        base = cache_root if cache_root is not None else (get_settings().storage_path / "_offline_caches")
        cand = base / "maven"
        try:
            repo_dir = cand / "repository"
            if repo_dir.exists() and repo_dir.is_dir() and (
                any(repo_dir.rglob("*.jar")) or any(repo_dir.rglob("*.pom"))
            ):
                return {
                    "available": True,
                    "source": "prewarmed_cache",
                    "cache_path": cand.resolve(),
                    "mount_target": get_runtime_spec("java").cache_mount_path,
                    "reason": "Pre-warmed read-only Maven repository cache verified.",
                }
        except OSError:
            pass
        return {
            "available": False,
            "source": None,
            "cache_path": None,
            "mount_target": None,
            "reason": "No pre-warmed Maven offline cache available (expected cached repository/*.jar or *.pom).",
        }

    if t == "gradle":
        base = cache_root if cache_root is not None else (get_settings().storage_path / "_offline_caches")
        cand = base / "gradle"
        try:
            caches_dir = cand / "caches"
            if caches_dir.exists() and caches_dir.is_dir() and (
                any(caches_dir.rglob("*.jar"))
                or any(caches_dir.rglob("*.pom"))
                or any(caches_dir.rglob("*.module"))
            ):
                return {
                    "available": True,
                    "source": "prewarmed_cache",
                    "cache_path": cand.resolve(),
                    "mount_target": get_runtime_spec("gradle").cache_mount_path,
                    "reason": "Pre-warmed read-only Gradle cache verified.",
                }
        except OSError:
            pass
        return {
            "available": False,
            "source": None,
            "cache_path": None,
            "mount_target": None,
            "reason": "No pre-warmed Gradle offline cache available (expected cached caches/**/*.{jar,pom,module}).",
        }

    return {
        "available": False,
        "source": None,
        "cache_path": None,
        "mount_target": None,
        "reason": f"Offline cache detection is not configured for '{t}'.",
    }


class JavaSpringAdapter(BaseVerificationAdapter):
    name = "java"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "java" in profile.languages or any(
            Path(p).name.lower() in (
                "pom.xml",
                "build.gradle",
                "build.gradle.kts",
                "settings.gradle",
                "settings.gradle.kts",
            )
            for p in files
        )

    def _gradle_dirs(self, files: dict[str, str]) -> list[str]:
        dirs: set[str] = set()
        for p in files:
            if Path(p).name.lower() in (
                "build.gradle",
                "build.gradle.kts",
                "settings.gradle",
                "settings.gradle.kts",
            ):
                sd = str(Path(p).parent).replace("\\", "/") or "."
                dirs.add(sd)
        # Only return directories that actually contain a build.gradle or build.gradle.kts
        build_dirs = {
            str(Path(p).parent).replace("\\", "/") or "."
            for p in files
            if Path(p).name.lower() in ("build.gradle", "build.gradle.kts")
        }
        return sorted(build_dirs) if build_dirs else sorted(dirs)

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        pom_paths = [p for p in files if Path(p).name.lower() == "pom.xml"]
        for p in pom_paths:
            try:
                ET.fromstring(files[p])
                ok, detail = True, "Valid Maven XML"
            except ET.ParseError as exc:
                ok, detail = False, f"Invalid XML: {exc}"
            checks.append({
                "adapter": self.name,
                "name": f"maven_xml:{p}",
                "status": STATUS_PASSED if ok else STATUS_FAILED,
                "passed": ok,
                "required": True,
                "detail": detail,
            })
        if "spring-boot" in profile.backend_frameworks:
            has_props = any(Path(p).name.lower() in ("application.properties", "application.yml", "application.yaml") for p in files)
            has_ctrl = any(p.endswith(".java") and "@RestController" in c for p, c in files.items())
            ok = has_props and has_ctrl
            checks.append({
                "adapter": self.name,
                "name": "spring_boot_layout",
                "status": STATUS_PASSED if ok else STATUS_FAILED,
                "passed": ok,
                "required": True,
                "detail": "Controller & application config present" if ok else "Missing @RestController or application.properties/yml",
            })
            java_missing_imports = _find_missing_java_local_imports(files)
            checks.append({
                "adapter": self.name,
                "name": "java_local_imports_resolve",
                "status": STATUS_FAILED if java_missing_imports else STATUS_PASSED,
                "passed": not java_missing_imports,
                "required": True,
                "detail": (
                    "All local Java imports resolve to generated classes"
                    if not java_missing_imports
                    else f"Missing Java local import(s): {'; '.join(java_missing_imports[:8])}"
                ),
            })
            java_opt_mismatches = _find_java_optional_mismatches(files)
            if java_opt_mismatches:
                checks.append({
                    "adapter": self.name,
                    "name": "java_optional_usage",
                    "status": STATUS_FAILED,
                    "passed": False,
                    "required": True,
                    "detail": f"Invalid Optional method usage: {'; '.join(java_opt_mismatches[:8])}",
                })
            else:
                checks.append({
                    "adapter": self.name,
                    "name": "java_optional_usage",
                    "status": STATUS_PASSED,
                    "passed": True,
                    "required": True,
                    "detail": "No invalid Optional method chaining detected",
                })
            cors_issues = _find_spring_cors_issues(files)
            checks.append({
                "adapter": self.name,
                "name": "spring_boot_cors",
                "status": STATUS_FAILED if cors_issues else STATUS_PASSED,
                "passed": not cors_issues,
                "required": False,
                "detail": (
                    "CORS configured globally or on all @RestController classes"
                    if not cors_issues
                    else f"Incomplete CORS configuration: {'; '.join(cors_issues[:8])}"
                ),
            })
            java_mismatches = _find_java_cross_file_mismatches(files)
            checks.append({
                "adapter": self.name,
                "name": "java_cross_file_references",
                "status": STATUS_FAILED if java_mismatches else STATUS_PASSED,
                "passed": not java_mismatches,
                "required": True,
                "detail": (
                    "All cross-file Java method/field calls match declared signatures"
                    if not java_mismatches
                    else f"Missing Java symbol(s): {'; '.join(java_mismatches[:8])}"
                ),
            })
            java_arity_issues = _find_java_signature_arity_mismatches(files)
            checks.append({
                "adapter": self.name,
                "name": "java_signature_arity",
                "status": STATUS_FAILED if java_arity_issues else STATUS_PASSED,
                "passed": not java_arity_issues,
                "required": True,
                "detail": (
                    "All cross-file Java method call argument counts match declared signatures"
                    if not java_arity_issues
                    else f"Java method arity mismatch: {'; '.join(java_arity_issues[:8])}"
                ),
            })
            has_jpa_entities, jpa_key_issues = _find_java_jpa_entity_key_issues(files)
            if has_jpa_entities:
                checks.append({
                    "adapter": self.name,
                    "name": "java_jpa_entity_keys",
                    "status": STATUS_FAILED if jpa_key_issues else STATUS_PASSED,
                    "passed": not jpa_key_issues,
                    "required": True,
                    "detail": (
                        "All JPA @Entity classes declare @Id or @EmbeddedId"
                        if not jpa_key_issues
                        else f"Missing JPA primary key: {'; '.join(jpa_key_issues[:8])}"
                    ),
                })
            has_jpa_repos, jpa_repo_issues = _find_java_jpa_repository_field_issues(files)
            if has_jpa_repos:
                checks.append({
                    "adapter": self.name,
                    "name": "java_jpa_repository_fields",
                    "status": STATUS_FAILED if jpa_repo_issues else STATUS_PASSED,
                    "passed": not jpa_repo_issues,
                    "required": True,
                    "detail": (
                        "All Spring Data derived repository query methods match entity fields"
                        if not jpa_repo_issues
                        else f"JPA repository field mismatch: {'; '.join(jpa_repo_issues[:8])}"
                    ),
                })
            java_src_files = [
                c for p, c in files.items()
                if p.endswith(".java") and "/test/" not in f"/{p.lower()}"
            ]
            has_java_val = any(
                re.search(r"@(?:Valid|NotNull|NotBlank|NotEmpty|Size|Email|Min|Max|Pattern)\b", c or "")
                for c in java_src_files
            )
            has_java_err = any(
                re.search(r"@(?:RestControllerAdvice|ControllerAdvice|ExceptionHandler)\b", c or "")
                for c in java_src_files
            )
            ok_java_adv = has_java_val and has_java_err
            missing_j = []
            if not has_java_val:
                missing_j.append("validation annotations (@Valid/@NotNull/@NotBlank)")
            if not has_java_err:
                missing_j.append("global error handling (@RestControllerAdvice/@ExceptionHandler)")
            checks.append({
                "adapter": self.name,
                "name": "java_dto_validation_and_errors",
                "status": STATUS_PASSED if ok_java_adv else STATUS_FAILED,
                "passed": ok_java_adv,
                "required": False,
                "detail": (
                    "Spring Boot DTO validation and exception handling detected"
                    if ok_java_adv
                    else f"Missing advisory Spring Boot contracts: {', '.join(missing_j)}"
                ),
            })
            # P0-5: required Spring Boot datasource validation (only executes for Spring Boot projects)
            props_files = [
                p for p in files
                if Path(p).name.lower() in ("application.properties", "application.yml", "application.yaml")
            ]
            hardcoded_db = [
                p for p in props_files
                if re.search(r"jdbc:(?:mysql|postgresql)://localhost\b", files[p] or "", re.IGNORECASE)
                and "${" not in (files[p] or "")
            ]
            uses_jpa_or_sqlite = any(
                re.search(r"spring-boot-starter-data-jpa|sqlite-jdbc|@Entity\b", c or "", re.IGNORECASE)
                for p, c in files.items()
                if p.endswith((".xml", ".gradle", ".kts", ".java"))
            )
            missing_ds = bool(
                uses_jpa_or_sqlite
                and (
                    not props_files
                    or not any(
                        re.search(r"(?:spring\.datasource\.url|datasource:\s*\n[\s\S]{0,120}url:)", files[p] or "", re.IGNORECASE)
                        for p in props_files
                    )
                )
            )
            if hardcoded_db:
                checks.append({
                    "adapter": self.name,
                    "name": "spring_datasource_config",
                    "status": STATUS_FAILED,
                    "passed": False,
                    "required": True,
                    "detail": (
                        f"Hardcoded localhost JDBC URL in {', '.join(hardcoded_db)} without env-var fallback "
                        "(use ${SPRING_DATASOURCE_URL:...} or H2 fallback for standalone startup)."
                    ),
                })
            elif missing_ds:
                checks.append({
                    "adapter": self.name,
                    "name": "spring_datasource_config",
                    "status": STATUS_FAILED,
                    "passed": False,
                    "required": True,
                    "detail": (
                        "Spring Boot JPA/SQLite project is missing spring.datasource.url configuration "
                        "in application.properties / application.yml."
                    ),
                })
            elif props_files and uses_jpa_or_sqlite:
                checks.append({
                    "adapter": self.name,
                    "name": "spring_datasource_config",
                    "status": STATUS_PASSED,
                    "passed": True,
                    "required": True,
                    "detail": f"Datasource configuration found in {', '.join(props_files[:3])}.",
                })
        return checks

    def build_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        stages: list[SandboxStage] = []
        pems = sorted(p for p in files if Path(p).name.lower() == "pom.xml")
        if pems:
            spec = get_runtime_spec("java")
            for pom in pems:
                sd = str(Path(pom).parent).replace("\\", "/") or "."
                stages.append(
                    SandboxStage(
                        stage="build",
                        adapter=self.name,
                        label=f"Maven compile offline ({sd})",
                        config=SandboxConfig(
                            image=spec.image or "maven:3.9-eclipse-temurin-17",
                            command=["sh", "-c", f"cd {shlex.quote(sd)} && mvn -B -o -q test-compile"],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            memory_limit=spec.default_memory_limit,
                            pids_limit=spec.default_pids_limit,
                            timeout_seconds=150,
                        ),
                    )
                )
        gradles = self._gradle_dirs(files)
        if gradles:
            spec = get_runtime_spec("gradle")
            for sd in gradles:
                stages.append(
                    SandboxStage(
                        stage="build",
                        adapter="gradle",
                        label=f"Gradle compile offline ({sd})",
                        config=SandboxConfig(
                            image=spec.image or "gradle:8-jdk17",
                            command=["sh", "-c", f"cd {shlex.quote(sd)} && gradle compileJava --offline --no-daemon"],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            memory_limit=spec.default_memory_limit,
                            pids_limit=spec.default_pids_limit,
                            timeout_seconds=150,
                        ),
                    )
                )
        return stages

    def test_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        stages: list[SandboxStage] = []
        pems = sorted(p for p in files if Path(p).name.lower() == "pom.xml")
        if pems:
            spec = get_runtime_spec("java")
            for pom in pems:
                sd = str(Path(pom).parent).replace("\\", "/") or "."
                stages.append(
                    SandboxStage(
                        stage="tests",
                        adapter=self.name,
                        label=f"Maven tests offline ({sd})",
                        config=SandboxConfig(
                            image=spec.image or "maven:3.9-eclipse-temurin-17",
                            command=["sh", "-c", f"cd {shlex.quote(sd)} && mvn -B -o test"],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            memory_limit=spec.default_memory_limit,
                            pids_limit=spec.default_pids_limit,
                            timeout_seconds=150,
                        ),
                    )
                )
        gradles = self._gradle_dirs(files)
        if gradles:
            spec = get_runtime_spec("gradle")
            for sd in gradles:
                stages.append(
                    SandboxStage(
                        stage="tests",
                        adapter="gradle",
                        label=f"Gradle tests offline ({sd})",
                        config=SandboxConfig(
                            image=spec.image or "gradle:8-jdk17",
                            command=["sh", "-c", f"cd {shlex.quote(sd)} && gradle test --offline --no-daemon"],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            memory_limit=spec.default_memory_limit,
                            pids_limit=spec.default_pids_limit,
                            timeout_seconds=150,
                        ),
                    )
                )
        return stages

    def runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        if "spring-boot" not in profile.backend_frameworks:
            return []
        probe_paths = _discover_runtime_probe_paths(files, "spring-boot")
        stages: list[SandboxStage] = []
        pems = sorted(p for p in files if Path(p).name.lower() == "pom.xml")
        if pems:
            spec = get_runtime_spec("java")
            for pom in pems:
                sd = str(Path(pom).parent).replace("\\", "/") or "."
                timeout_s = 120
                cmd = _build_spring_runtime_probe_command(
                    subdir=sd,
                    build_tool="maven",
                    probe_paths=probe_paths,
                    timeout_seconds=timeout_s,
                )
                stages.append(
                    SandboxStage(
                        stage="runtime",
                        adapter=self.name,
                        label=f"Spring Boot runtime startup & HTTP probe (Maven in {sd})",
                        config=SandboxConfig(
                            image=spec.image or "maven:3.9-eclipse-temurin-17",
                            command=["sh", "-c", cmd],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            memory_limit=spec.default_memory_limit,
                            pids_limit=spec.default_pids_limit,
                            timeout_seconds=timeout_s,
                        ),
                        stack="spring-boot",
                        startup_category="spring_boot_maven",
                        relevant_files=(pom,),
                        probe_paths=tuple(probe_paths),
                    )
                )
        else:
            gradles = self._gradle_dirs(files)
            if gradles:
                spec = get_runtime_spec("gradle")
                for sd in gradles:
                    timeout_s = 120
                    cmd = _build_spring_runtime_probe_command(
                        subdir=sd,
                        build_tool="gradle",
                        probe_paths=probe_paths,
                        timeout_seconds=timeout_s,
                    )
                    rel_gradle = f"{sd}/build.gradle" if sd != "." else "build.gradle"
                    stages.append(
                        SandboxStage(
                            stage="runtime",
                            adapter="gradle",
                            label=f"Spring Boot runtime startup & HTTP probe (Gradle in {sd})",
                            config=SandboxConfig(
                                image=spec.image or "gradle:8-jdk17",
                                command=["sh", "-c", cmd],
                                allow_network=False,
                                writable_mount=True,
                                extra_env=dict(spec.cache_env),
                                tmpfs_size=spec.default_tmpfs_size,
                                memory_limit=spec.default_memory_limit,
                                pids_limit=spec.default_pids_limit,
                                timeout_seconds=timeout_s,
                            ),
                            stack="spring-boot",
                            startup_category="spring_boot_gradle",
                            relevant_files=(rel_gradle,),
                            probe_paths=tuple(probe_paths),
                        )
                    )
        return stages

    def api_runtime_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        if "spring-boot" not in profile.backend_frameworks:
            return []
        plan = _discover_api_verification_plan(files, "spring-boot", profile)
        if not plan["checks"] and not plan["skipped_checks"]:
            return []
        stages: list[SandboxStage] = []
        pems = sorted(p for p in files if Path(p).name.lower() == "pom.xml")
        if pems:
            spec = get_runtime_spec("java")
            for pom in pems:
                sd = str(Path(pom).parent).replace("\\", "/") or "."
                timeout_s = 120
                cmd = _build_spring_api_probe_command(
                    subdir=sd,
                    build_tool="maven",
                    plan=plan,
                    timeout_seconds=timeout_s,
                )
                stages.append(
                    SandboxStage(
                        stage="api_runtime",
                        adapter=self.name,
                        label=f"Spring Boot live API verification (Maven in {sd})",
                        config=SandboxConfig(
                            image=spec.image or "maven:3.9-eclipse-temurin-17",
                            command=["sh", "-c", cmd],
                            allow_network=False,
                            writable_mount=True,
                            extra_env=dict(spec.cache_env),
                            tmpfs_size=spec.default_tmpfs_size,
                            memory_limit=spec.default_memory_limit,
                            pids_limit=spec.default_pids_limit,
                            timeout_seconds=timeout_s,
                        ),
                        stack="spring-boot",
                        startup_category="spring_boot_maven",
                        relevant_files=(pom,),
                    )
                )
        else:
            gradles = self._gradle_dirs(files)
            if gradles:
                spec = get_runtime_spec("gradle")
                for sd in gradles:
                    timeout_s = 120
                    cmd = _build_spring_api_probe_command(
                        subdir=sd,
                        build_tool="gradle",
                        plan=plan,
                        timeout_seconds=timeout_s,
                    )
                    rel_gradle = f"{sd}/build.gradle" if sd != "." else "build.gradle"
                    stages.append(
                        SandboxStage(
                            stage="api_runtime",
                            adapter="gradle",
                            label=f"Spring Boot live API verification (Gradle in {sd})",
                            config=SandboxConfig(
                                image=spec.image or "gradle:8-jdk17",
                                command=["sh", "-c", cmd],
                                allow_network=False,
                                writable_mount=True,
                                extra_env=dict(spec.cache_env),
                                tmpfs_size=spec.default_tmpfs_size,
                                memory_limit=spec.default_memory_limit,
                                pids_limit=spec.default_pids_limit,
                                timeout_seconds=timeout_s,
                            ),
                            stack="spring-boot",
                            startup_category="spring_boot_gradle",
                            relevant_files=(rel_gradle,),
                        )
                    )
        return stages


class GoAdapter(BaseVerificationAdapter):
    name = "go"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "go" in profile.languages or any(Path(p).name.lower() == "go.mod" for p in files)

    def _go_dirs(self, files: dict[str, str]) -> list[str]:
        mods = sorted(p for p in files if Path(p).name.lower() == "go.mod")
        if not mods:
            return ["."]
        return sorted({str(Path(m).parent).replace("\\", "/") or "." for m in mods})

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        has_mod = any(Path(p).name.lower() == "go.mod" for p in files)
        return [{
            "adapter": self.name,
            "name": "go_mod_present",
            "status": STATUS_PASSED if has_mod else STATUS_FAILED,
            "passed": has_mod,
            "required": True,
            "detail": "go.mod present" if has_mod else "Missing go.mod",
        }]

    def build_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        spec = get_runtime_spec("go")
        return [
            SandboxStage(
                "build",
                self.name,
                f"Go build ({sd})",
                SandboxConfig(
                    image=spec.image or "golang:1.22-alpine",
                    command=["sh", "-c", f"cd {shlex.quote(sd)} && go build ./..."],
                    writable_mount=True,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=120,
                ),
            )
            for sd in self._go_dirs(files)
        ]

    def test_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        spec = get_runtime_spec("go")
        return [
            SandboxStage(
                "tests",
                self.name,
                f"Go tests ({sd})",
                SandboxConfig(
                    image=spec.image or "golang:1.22-alpine",
                    command=["sh", "-c", f"cd {shlex.quote(sd)} && go test ./..."],
                    writable_mount=True,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=90,
                ),
            )
            for sd in self._go_dirs(files)
        ]


class RustAdapter(BaseVerificationAdapter):
    name = "rust"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "rust" in profile.languages or any(Path(p).name.lower() == "cargo.toml" for p in files)

    def _cargo_dirs(self, files: dict[str, str]) -> list[str]:
        tomls = sorted(p for p in files if Path(p).name.lower() == "cargo.toml")
        if not tomls:
            return ["."]
        return sorted({str(Path(t).parent).replace("\\", "/") or "." for t in tomls})

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        has_toml = any(Path(p).name.lower() == "cargo.toml" for p in files)
        return [{
            "adapter": self.name,
            "name": "cargo_toml_present",
            "status": STATUS_PASSED if has_toml else STATUS_FAILED,
            "passed": has_toml,
            "required": True,
            "detail": "Cargo.toml present" if has_toml else "Missing Cargo.toml",
        }]

    def build_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        spec = get_runtime_spec("rust")
        return [
            SandboxStage(
                "build",
                self.name,
                f"Cargo check ({sd})",
                SandboxConfig(
                    image=spec.image or "rust:1.80-slim",
                    command=["sh", "-c", f"cd {shlex.quote(sd)} && cargo check --offline"],
                    writable_mount=True,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    memory_limit=spec.default_memory_limit,
                    pids_limit=spec.default_pids_limit,
                    timeout_seconds=150,
                ),
            )
            for sd in self._cargo_dirs(files)
        ]


class CCppAdapter(BaseVerificationAdapter):
    name = "c_cpp"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "c" in profile.languages or "cpp" in profile.languages

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        src = [p for p in files if p.endswith((".c", ".cpp", ".h", ".hpp"))]
        return [{
            "adapter": self.name,
            "name": "c_cpp_sources",
            "status": STATUS_PASSED if src else STATUS_FAILED,
            "passed": bool(src),
            "required": True,
            "detail": f"{len(src)} C/C++ file(s) present",
        }]

    def build_stages(self, profile: ProjectProfile, files: dict[str, str]) -> list[SandboxStage]:
        spec = get_runtime_spec("c_cpp")
        stages: list[SandboxStage] = []
        cmake_files = sorted(p for p in files if Path(p).name.lower() == "cmakelists.txt")
        make_files = sorted(p for p in files if Path(p).name.lower() == "makefile")
        for cf in cmake_files:
            sd = str(Path(cf).parent).replace("\\", "/") or "."
            stages.append(
                SandboxStage(
                    "build",
                    self.name,
                    f"CMake build ({sd})",
                    SandboxConfig(
                        image=spec.image or "gcc:14",
                        command=["sh", "-c", f"cd {shlex.quote(sd)} && cmake -B build && cmake --build build"],
                        writable_mount=True,
                        extra_env=dict(spec.cache_env),
                        tmpfs_size=spec.default_tmpfs_size,
                        timeout_seconds=120,
                    ),
                )
            )
        cmake_dirs = {str(Path(c).parent).replace("\\", "/") or "." for c in cmake_files}
        for mf in make_files:
            sd = str(Path(mf).parent).replace("\\", "/") or "."
            if sd in cmake_dirs:
                continue
            stages.append(
                SandboxStage(
                    "build",
                    self.name,
                    f"Make build ({sd})",
                    SandboxConfig(
                        image=spec.image or "gcc:14",
                        command=["sh", "-c", f"cd {shlex.quote(sd)} && make"],
                        writable_mount=True,
                        extra_env=dict(spec.cache_env),
                        tmpfs_size=spec.default_tmpfs_size,
                        timeout_seconds=120,
                    ),
                )
            )
        return stages


class PhpAdapter(BaseVerificationAdapter):
    name = "php"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "php" in profile.languages or any(Path(p).name.lower() == "composer.json" for p in files)

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        comp = next((p for p in files if Path(p).name.lower() == "composer.json"), None)
        if not comp:
            return [{"adapter": self.name, "name": "composer_json", "status": STATUS_FAILED, "passed": False, "required": True, "detail": "Missing composer.json"}]
        try:
            json.loads(files[comp])
            return [{"adapter": self.name, "name": "composer_json", "status": STATUS_PASSED, "passed": True, "required": True, "detail": "Valid composer.json"}]
        except json.JSONDecodeError as exc:
            return [{"adapter": self.name, "name": "composer_json", "status": STATUS_FAILED, "passed": False, "required": True, "detail": f"Invalid JSON: {exc.msg}"}]


class FullStackIntegrationAdapter(BaseVerificationAdapter):
    name = "fullstack"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return profile.architecture == "fullstack"

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        be_text = "\n".join(c for p, c in files.items() if p.startswith("backend/"))
        fe_text = "\n".join(c for p, c in files.items() if p.startswith("frontend/"))
        has_cors = bool(re.search(r"cors|CrossOrigin|addCorsMappings|CORSMiddleware", be_text, re.IGNORECASE))
        checks.append({
            "adapter": self.name,
            "name": "cors_configured",
            "status": STATUS_PASSED if has_cors else STATUS_FAILED,
            "passed": has_cors,
            "required": True,
            "detail": "CORS configured in backend" if has_cors else "No CORS configuration detected",
        })
        be_routes = set(re.findall(r"""["'](/api/[a-zA-Z0-9_-]+)""", be_text))
        if be_routes:
            matched = [r for r in be_routes if r in fe_text or r.replace("/api/", "/") in fe_text]
            ok = bool(matched)
            checks.append({
                "adapter": self.name,
                "name": "api_route_consistency",
                "status": STATUS_PASSED if ok else STATUS_FAILED,
                "passed": ok,
                "required": True,
                "detail": f"Matched routes: {', '.join(sorted(matched)[:5])}" if ok else "Backend routes not referenced in frontend",
            })
        # Advisory cross-stack check reusing project_intelligence.build_api_map()
        try:
            from app.services.project_intelligence import build_api_map
            api_map = build_api_map(files)
            fe_calls = api_map.get("frontend_calls") or []
            links = api_map.get("links") or []
            if fe_calls and api_map.get("endpoints"):
                linked_paths = {lnk.get("frontend_path") for lnk in links}
                unmatched = sorted({
                    str(c.get("path"))
                    for c in fe_calls
                    if c.get("path") and c.get("path") not in linked_paths and "/api/" in str(c.get("path"))
                })
                if unmatched:
                    checks.append({
                        "adapter": self.name,
                        "name": "api_unmatched_frontend_calls",
                        "status": STATUS_FAILED,
                        "passed": False,
                        "required": False,
                        "detail": f"Frontend API call(s) without matching backend endpoint: {', '.join(unmatched[:6])}",
                    })
        except Exception:
            pass
        return checks


class DotNetAdapter(BaseVerificationAdapter):
    name = "dotnet"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "csharp" in profile.languages or any(
            Path(p).name.lower().endswith((".csproj", ".sln")) for p in files
        )

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        proj_files = [p for p in files if Path(p).name.lower().endswith(".csproj")]
        if not proj_files:
            return [{"adapter": self.name, "name": "dotnet_project", "status": STATUS_PASSED, "passed": True, "required": False, "detail": "C# source files present (.csproj missing)"}]
        checks: list[dict[str, Any]] = []
        for p in proj_files:
            try:
                ET.fromstring(files[p])
                ok, detail = True, "Valid .csproj XML"
            except ET.ParseError as exc:
                ok, detail = False, f"Invalid XML: {exc}"
            checks.append({"adapter": self.name, "name": f"csproj_xml:{p}", "status": STATUS_PASSED if ok else STATUS_FAILED, "passed": ok, "required": True, "detail": detail})
        return checks


class RubyAdapter(BaseVerificationAdapter):
    name = "ruby"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "ruby" in profile.languages or any(Path(p).name.lower() == "gemfile" for p in files)

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        has_gf = any(Path(p).name.lower() == "gemfile" for p in files)
        return [{"adapter": self.name, "name": "gemfile_present", "status": STATUS_PASSED if has_gf else STATUS_FAILED, "passed": has_gf, "required": False, "detail": "Gemfile present" if has_gf else "No Gemfile"}]


class FlutterAdapter(BaseVerificationAdapter):
    name = "flutter"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "dart" in profile.languages or any(Path(p).name.lower() == "pubspec.yaml" for p in files)

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        has_ps = any(Path(p).name.lower() == "pubspec.yaml" for p in files)
        return [{"adapter": self.name, "name": "pubspec_yaml", "status": STATUS_PASSED if has_ps else STATUS_FAILED, "passed": has_ps, "required": True, "detail": "pubspec.yaml present (runtime execution not bundled)" if has_ps else "Missing pubspec.yaml"}]


class NotebookAdapter(BaseVerificationAdapter):
    name = "notebook"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return any(p.lower().endswith(".ipynb") for p in files)

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        nbs = [p for p in files if p.lower().endswith(".ipynb")]
        bad: list[str] = []
        for p in nbs:
            try:
                nb = json.loads(files[p])
                if not isinstance(nb.get("cells"), list):
                    bad.append(f"{p} (missing cells array)")
            except json.JSONDecodeError as exc:
                bad.append(f"{p} ({exc.msg})")
        return [{
            "adapter": self.name,
            "name": "jupyter_notebooks_valid",
            "status": STATUS_FAILED if bad else STATUS_PASSED,
            "passed": not bad,
            "required": True,
            "detail": f"Validated {len(nbs)} notebook(s)" if not bad else f"Invalid notebook(s): {', '.join(bad[:4])}",
        }]


class VerificationAdapterRegistry:
    """Extensible plugin registry so new languages/frameworks require zero core edits."""

    def __init__(self) -> None:
        self._adapters: list[BaseVerificationAdapter] = [
            PythonAdapter(),
            JavaScriptNodeAdapter(),
            JavaSpringAdapter(),
            GoAdapter(),
            RustAdapter(),
            CCppAdapter(),
            PhpAdapter(),
            DotNetAdapter(),
            RubyAdapter(),
            FlutterAdapter(),
            NotebookAdapter(),
            FullStackIntegrationAdapter(),
        ]

    def register(self, adapter: BaseVerificationAdapter) -> None:
        self._adapters.append(adapter)

    def matching(self, profile: ProjectProfile, files: dict[str, str]) -> list[BaseVerificationAdapter]:
        return [a for a in self._adapters if a.matches(profile, files)]


adapter_registry = VerificationAdapterRegistry()


class UniversalVerificationEngine:
    """Runs universal static, dependency, build, test, and runtime verification
    using extensible language adapters and isolated Docker sandboxes only.
    """

    def __init__(
        self,
        registry: Optional[VerificationAdapterRegistry] = None,
        runner: Optional[DockerSandboxRunner] = None,
    ) -> None:
        self.registry = registry or adapter_registry
        self.runner = runner or docker_runner

    def _run_security_and_placeholder_checks(self, files: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        from app.sandbox.project_verifier import run_static_security_scan
        sec = run_static_security_scan(files)
        placeholders: list[str] = []
        for p, c in sorted(files.items()):
            low = p.lower()
            if low.endswith(".md"):
                continue
            body = c or ""
            hit = any(pat.search(body) for pat in _PLACEHOLDER_PATTERNS)
            if not hit and low.endswith(".java") and ("service" in low or "controller" in low):
                if _RETURN_NULL_STUB_RE.search(body):
                    hit = True
            if hit:
                placeholders.append(p)
        checks = [
            {
                "adapter": "universal",
                "name": "security_scan",
                "status": STATUS_PASSED if sec["passed"] else STATUS_FAILED,
                "passed": sec["passed"],
                "required": True,
                "detail": "No high-severity hardcoded secrets or .env files" if sec["passed"] else f"{sec['high_severity_count']} high-severity finding(s)",
            },
            {
                "adapter": "universal",
                "name": "no_placeholders",
                "status": STATUS_PASSED if not placeholders else STATUS_FAILED,
                "passed": not placeholders,
                "required": True,
                "detail": "No TODO/placeholder/dummy-token/stub code detected" if not placeholders else f"Placeholders or stubs in: {', '.join(placeholders[:6])}",
            },
        ]
        # P0-5: Auth route integration & unused logout detection (when auth UI exists)
        fe_js = {
            p: (c or "") for p, c in files.items()
            if Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx")
            and not p.lower().startswith("backend/")
        }
        if fe_js:
            auth_ctx = [p for p in fe_js if "authcontext" in Path(p).stem.lower() or "authprovider" in fe_js[p].lower()]
            if auth_ctx:
                ctx_txt = "\n".join(fe_js[p] for p in auth_ctx)
                if re.search(r"\blogout\b", ctx_txt):
                    non_ctx_txt = "\n".join(c for p, c in fe_js.items() if p not in auth_ctx)
                    logout_used = bool(re.search(r"\blogout\s*\(", non_ctx_txt))
                    checks.append({
                        "adapter": "universal",
                        "name": "auth_logout_used_in_ui",
                        "status": STATUS_PASSED if logout_used else STATUS_FAILED,
                        "passed": logout_used,
                        "required": True,
                        "detail": (
                            "logout() is invoked by UI component(s)."
                            if logout_used
                            else f"logout() is defined in {', '.join(auth_ctx)} but never called by any UI component/page."
                        ),
                    })

            app_routes_files = [
                p for p in fe_js
                if Path(p).name.lower() in ("app.jsx", "app.tsx") and re.search(r"<\s*Route\b", fe_js[p])
            ]
            has_auth_pages = any(re.search(r"login|authcontext", p, re.IGNORECASE) for p in fe_js)
            if app_routes_files and has_auth_pages:
                app_txt = "\n".join(fe_js[p] for p in app_routes_files)
                public_paths = {"/", "/login", "/register", "/signup", "/home", "/about", "/contact", "/services", "*"}
                unprotected_private: list[str] = []
                for m_rt in re.finditer(r"<\s*Route\b([^>]*?)(?:/>|></\s*Route\s*>)", app_txt, re.DOTALL):
                    attrs = m_rt.group(1)
                    path_m = re.search(r"""path\s*=\s*["']([^"']+)["']""", attrs)
                    if not path_m:
                        continue
                    r_path = path_m.group(1).strip().lower()
                    if r_path in public_paths:
                        continue
                    if not re.search(r"\b(?:ProtectedRoute|PrivateRoute|RequireAuth)\b", attrs):
                        unprotected_private.append(r_path)
                if unprotected_private:
                    checks.append({
                        "adapter": "universal",
                        "name": "auth_private_routes_protected",
                        "status": STATUS_FAILED,
                        "passed": False,
                        "required": True,
                        "detail": (
                            f"Private route(s) not wrapped in ProtectedRoute/PrivateRoute/RequireAuth "
                            f"in {', '.join(app_routes_files)}: {', '.join(unprotected_private[:8])}"
                        ),
                    })
                else:
                    checks.append({
                        "adapter": "universal",
                        "name": "auth_private_routes_protected",
                        "status": STATUS_PASSED,
                        "passed": True,
                        "required": True,
                        "detail": "All private routes are wrapped in an auth route guard.",
                    })
        return checks, sec

    async def verify(
        self,
        *,
        user_id: str,
        files: dict[str, str],
        project_name: str = "generated-project",
        workspace_dir: Optional[Path] = None,
        allow_network: bool = False,
        required_files: Optional[list[str]] = None,
        cache_root: Optional[Path] = None,
        enable_browser_e2e: bool = False,
        require_browser_e2e: bool = False,
        frontend_url: Optional[str] = None,
        backend_url: Optional[str] = None,
        enable_full_app_integration: bool = False,
        require_full_app_integration: bool = False,
        environment_result: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        profile = detect_project_profile(files, project_name=project_name)
        adapters = self.registry.matching(profile, files)

        all_checks: list[dict[str, Any]] = [
            {
                "adapter": "universal",
                "name": "files_generated",
                "status": STATUS_PASSED if files else STATUS_FAILED,
                "passed": bool(files),
                "required": True,
                "detail": f"{len(files)} file(s) generated",
            }
        ]
        missing_required: list[str] = []
        if required_files:
            for req in required_files:
                norm_req = str(req or "").replace("\\", "/").lstrip("/")
                if not norm_req:
                    continue
                if norm_req not in files or not (files[norm_req] or "").strip():
                    missing_required.append(norm_req)
            all_checks.append({
                "adapter": "universal",
                "name": "required_files_present",
                "status": STATUS_FAILED if missing_required else STATUS_PASSED,
                "passed": not missing_required,
                "required": True,
                "detail": (
                    f"All {len(required_files)} required blueprint file(s) present"
                    if not missing_required
                    else f"Missing or empty required file(s): {', '.join(missing_required[:10])}"
                ),
            })

        empty_code_files = sorted(
            p for p, c in files.items()
            if Path(p).suffix.lower() in (".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".json", ".toml", ".xml")
            and Path(p).name.lower() != "__init__.py"
            and not (c or "").strip()
        )
        if empty_code_files:
            all_checks.append({
                "adapter": "universal",
                "name": "no_empty_essential_files",
                "status": STATUS_FAILED,
                "passed": False,
                "required": True,
                "detail": f"Empty essential file(s): {', '.join(empty_code_files[:8])}",
            })

        for ad in adapters:
            all_checks.extend(ad.static_checks(files, profile))

        univ_checks, security_scan = self._run_security_and_placeholder_checks(files)
        all_checks.extend(univ_checks)

        # Reuse Phase 1 project-intelligence integration checker (advisory warnings only)
        integration_warnings: list[dict[str, Any]] = []
        if files:
            try:
                from app.services.project_intelligence import check_staged_integration
                integration_warnings = check_staged_integration(
                    files,
                    created_paths=list(files.keys()),
                    base_files={},
                    entry_points=None,
                )
            except Exception:
                integration_warnings = []

        static_ok = all(c["passed"] for c in all_checks if c.get("required", True))
        stages: dict[str, str] = {
            "generated": STATUS_PASSED if files else STATUS_FAILED,
            "static": STATUS_PASSED if static_ok else STATUS_FAILED,
            "dependencies": STATUS_NOT_APPLICABLE,
            "build": STATUS_NOT_APPLICABLE,
            "tests": STATUS_NOT_APPLICABLE,
            "runtime": STATUS_NOT_APPLICABLE,
            "api_runtime": STATUS_NOT_APPLICABLE,
            "multi_service": STATUS_NOT_APPLICABLE,
            "browser_e2e": STATUS_NOT_APPLICABLE,
            "integration": STATUS_NOT_APPLICABLE,
        }
        integration_required = bool(require_full_app_integration)
        integration_verification: dict[str, Any] = {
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
            "skip_reason": None,
        }
        browser_e2e_required = bool(require_browser_e2e)
        browser_e2e_verification: dict[str, Any] = {
            "status": STATUS_NOT_APPLICABLE,
            "browser_startup_status": STATUS_NOT_APPLICABLE,
            "frontend_readiness": STATUS_NOT_APPLICABLE,
            "page_rendering": STATUS_NOT_APPLICABLE,
            "console_errors": [],
            "unhandled_exceptions": [],
            "failed_requests": [],
            "navigation_checks": [],
            "form_checks": [],
            "loading_error_empty_states": {},
            "backend_request_checks": [],
            "cors_status": STATUS_NOT_APPLICABLE,
            "auth_flow_status": STATUS_NOT_APPLICABLE,
            "crud_checks": [],
            "artifact_refs": [],
            "timed_out": False,
            "timeout_seconds": 90,
            "duration_ms": 0,
            "cleanup_status": "not_needed",
            "skip_reason": None,
            "error_summary": None,
        }
        not_executed_reasons: list[str] = []
        execution_logs: list[dict[str, Any]] = []
        runtime_verifications: list[dict[str, Any]] = []
        api_runtime_verifications: list[dict[str, Any]] = []
        multi_service_graph = build_service_dependency_graph(files, profile)
        multi_service_required = bool(multi_service_graph["is_multi_service"])
        multi_service_verification: dict[str, Any] = {
            "status": STATUS_NOT_APPLICABLE,
            "is_multi_service": multi_service_required,
            "internal_network": None,
            "network_cleaned_up": True,
            "startup_order": list(multi_service_graph["startup_order"]),
            "circular_dependencies": list(multi_service_graph["circular_dependencies"]),
            "missing_dependencies": list(multi_service_graph["missing_dependencies"]),
            "services": [],
            "edges": list(multi_service_graph["edges"]),
            "error_summary": None,
        }

        # Collect applicable isolated execution stages across matching adapters
        dep_stages: list[SandboxStage] = []
        bld_stages: list[SandboxStage] = []
        tst_stages: list[SandboxStage] = []
        run_stages: list[SandboxStage] = []
        api_stages: list[SandboxStage] = []
        for ad in adapters:
            dep_stages.extend(ad.dependency_stages(profile, files, allow_network=allow_network))
            bld_stages.extend(ad.build_stages(profile, files))
            tst_stages.extend(ad.test_stages(profile, files))
            run_stages.extend(ad.runtime_stages(profile, files))
            api_stages.extend(ad.api_runtime_stages(profile, files))
        runtime_required = _requires_runtime_verification(profile, run_stages)
        api_runtime_required = _requires_api_runtime_verification(profile, api_stages)

        docker_status = self.runner.detect_availability()
        docker_ok = bool(docker_status.get("available"))

        if not docker_ok or workspace_dir is None:
            reason = (
                f"{docker_status.get('reason', 'Docker sandbox unavailable.')} "
                "Generated code was NOT executed on the host for security."
                if not docker_ok
                else "No isolated workspace directory mounted for container execution."
            )
            if dep_stages or (profile.package_managers and not allow_network):
                stages["dependencies"] = STATUS_NOT_EXECUTED
            if bld_stages:
                stages["build"] = STATUS_NOT_EXECUTED
            if tst_stages:
                stages["tests"] = STATUS_NOT_EXECUTED
            if run_stages:
                stages["runtime"] = STATUS_NOT_EXECUTED
                for rs in run_stages:
                    runtime_verifications.append({
                        "status": STATUS_NOT_EXECUTED,
                        "stack": rs.stack or rs.adapter,
                        "startup_category": rs.startup_category or "unknown",
                        "exit_code": None,
                        "ready": False,
                        "http_status": None,
                        "probe_path": None,
                        "timed_out": False,
                        "timeout_seconds": int(rs.config.timeout_seconds),
                        "duration_ms": 0,
                        "error_summary": reason,
                        "relevant_files": list(rs.relevant_files),
                    })
            if api_stages:
                stages["api_runtime"] = STATUS_NOT_EXECUTED
                for aps in api_stages:
                    api_runtime_verifications.append({
                        "status": STATUS_NOT_EXECUTED,
                        "stack": aps.stack or aps.adapter,
                        "duration_ms": 0,
                        "passed_count": 0,
                        "failed_count": 0,
                        "skipped_count": 0,
                        "not_verifiable_count": 0,
                        "error_summary": reason,
                        "checks": [],
                    })
            not_executed_reasons.append(reason)
            execution_logs.append({
                "stage": "sandbox_check",
                "status": "sandbox_unavailable" if not docker_ok else "no_workspace",
                "isolated": False,
                "error_message": reason,
            })
        else:
            # Verify optional pre-warmed offline caches BEFORE deciding whether to run or skip
            maven_cache = detect_offline_dependency_cache("maven", workspace_dir=workspace_dir, cache_root=cache_root)
            gradle_cache = detect_offline_dependency_cache("gradle", workspace_dir=workspace_dir, cache_root=cache_root)
            npm_cache_global = detect_offline_dependency_cache("npm", workspace_dir=workspace_dir, cache_root=cache_root)

            def _cache_for_stage(st: SandboxStage) -> dict[str, Any]:
                if st.adapter == "gradle":
                    return gradle_cache
                if st.adapter == "java":
                    return maven_cache
                if st.adapter == "javascript":
                    # Per-subdir node_modules takes precedence over shared pre-warmed cache
                    m_sd = re.search(r"in\s+([^)]+)\)", st.label)
                    sd = m_sd.group(1).strip() if m_sd else "."
                    return detect_offline_dependency_cache("npm", workspace_dir=workspace_dir, subdir=sd, cache_root=cache_root)
                return {"available": False, "cache_path": None, "mount_target": None, "source": None, "reason": ""}

            def _with_ro_cache_mount(st: SandboxStage, cache_info: dict[str, Any]) -> SandboxStage:
                cpath = cache_info.get("cache_path")
                mtgt = cache_info.get("mount_target")
                if not (cpath and mtgt and st.config.allow_network is False):
                    return st
                new_mounts = tuple(st.config.read_only_cache_mounts) + ((str(cpath), str(mtgt)),)
                new_cfg = SandboxConfig(
                    image=st.config.image,
                    command=list(st.config.command),
                    cpu_limit=st.config.cpu_limit,
                    memory_limit=st.config.memory_limit,
                    pids_limit=st.config.pids_limit,
                    timeout_seconds=st.config.timeout_seconds,
                    allow_network=False,
                    read_only_root=st.config.read_only_root,
                    workdir=st.config.workdir,
                    writable_mount=st.config.writable_mount,
                    extra_env=dict(st.config.extra_env),
                    tmpfs_size=st.config.tmpfs_size,
                    stdin_data=st.config.stdin_data,
                    entrypoint=st.config.entrypoint,
                    max_output_bytes=st.config.max_output_bytes,
                    read_only_cache_mounts=new_mounts,
                )
                return SandboxStage(
                    stage=st.stage,
                    adapter=st.adapter,
                    label=st.label,
                    config=new_cfg,
                    stack=st.stack,
                    startup_category=st.startup_category,
                    relevant_files=st.relevant_files,
                    probe_paths=st.probe_paths,
                )

            async def _run_stage_list(stage_name: str, items: list[SandboxStage]) -> tuple[str, bool]:
                """Returns (status, saw_missing_offline_dep)."""
                if not items:
                    return STATUS_NOT_APPLICABLE, False
                ok = True
                saw_missing_dep = False
                for item in items:
                    res: ExecutionResult = await self.runner.execute_in_sandbox(
                        user_id=user_id,
                        workspace_dir=workspace_dir,
                        config=item.config,
                    )
                    if res.status != "passed" and (not item.config.allow_network) and _is_missing_offline_dep_error(res):
                        saw_missing_dep = True
                        reason = f"{item.label} skipped because required dependencies are missing from the offline cache."
                        not_executed_reasons.append(reason)
                        if stage_name == "runtime":
                            rt_info = {
                                "status": STATUS_NOT_EXECUTED,
                                "stack": item.stack or item.adapter,
                                "startup_category": item.startup_category or "unknown",
                                "exit_code": res.exit_code,
                                "ready": False,
                                "http_status": None,
                                "probe_path": None,
                                "timed_out": False,
                                "timeout_seconds": int(item.config.timeout_seconds),
                                "duration_ms": int(res.duration_ms or 0),
                                "error_summary": reason,
                                "relevant_files": list(item.relevant_files),
                            }
                            runtime_verifications.append(rt_info)
                        elif stage_name == "api_runtime":
                            api_runtime_verifications.append({
                                "status": STATUS_NOT_EXECUTED,
                                "stack": item.stack or item.adapter,
                                "duration_ms": int(res.duration_ms or 0),
                                "passed_count": 0,
                                "failed_count": 0,
                                "skipped_count": 0,
                                "not_verifiable_count": 0,
                                "error_summary": reason,
                                "checks": [],
                            })
                        execution_logs.append({
                            "stage": stage_name,
                            "label": item.label,
                            "status": "skipped_missing_offline_cache",
                            "isolated": res.isolated,
                            "exit_code": res.exit_code,
                            "error_message": reason,
                            "stderr": res.stderr,
                        })
                        continue
                    log_entry = {"stage": stage_name, "label": item.label, **res.to_dict()}
                    if stage_name == "runtime":
                        rt_info = _parse_runtime_probe_result(res, stage_item=item)
                        runtime_verifications.append(rt_info)
                        log_entry["runtime_verification"] = rt_info
                        if rt_info.get("error_summary") and not log_entry.get("error_message"):
                            log_entry["error_message"] = rt_info["error_summary"]
                        elif rt_info.get("error_summary") and res.status != "passed":
                            log_entry["error_message"] = rt_info["error_summary"]
                    elif stage_name == "api_runtime":
                        api_info = _parse_api_runtime_probe_result(res, stage_item=item)
                        api_runtime_verifications.append(api_info)
                        log_entry["api_runtime_verification"] = api_info
                        if api_info.get("error_summary") and (res.status != "passed" or not log_entry.get("error_message")):
                            log_entry["error_message"] = api_info["error_summary"]
                        if api_info["status"] == STATUS_FAILED:
                            ok = False
                            log_entry["status"] = "failed"
                        elif api_info["status"] == STATUS_NOT_VERIFIABLE:
                            saw_missing_dep = True
                            log_entry["status"] = "not_verifiable"
                    execution_logs.append(log_entry)
                    if res.status != "passed":
                        ok = False
                if not ok:
                    return STATUS_FAILED, saw_missing_dep
                if saw_missing_dep:
                    return STATUS_NOT_EXECUTED, True
                return STATUS_PASSED, False

            if dep_stages:
                stages["dependencies"], _ = await _run_stage_list("dependencies", dep_stages)
            elif profile.package_managers and not allow_network:
                # Check if ALL declared offline package caches for this project exist
                needed_caches: list[dict[str, Any]] = []
                if "maven" in profile.package_managers:
                    needed_caches.append(maven_cache)
                if "gradle" in profile.package_managers:
                    needed_caches.append(gradle_cache)
                if any(pm in profile.package_managers for pm in ("npm", "pnpm", "yarn", "bun")):
                    needed_caches.append(npm_cache_global)
                if needed_caches and all(c["available"] for c in needed_caches):
                    stages["dependencies"] = STATUS_PASSED
                    execution_logs.append({
                        "stage": "dependencies",
                        "label": "Pre-warmed offline cache verification",
                        "status": "passed",
                        "isolated": False,
                        "detail": "; ".join(c["reason"] for c in needed_caches),
                    })
                else:
                    stages["dependencies"] = STATUS_NOT_EXECUTED
            else:
                stages["dependencies"] = STATUS_NOT_APPLICABLE

            deps_skipped_no_network = (
                stages["dependencies"] == STATUS_NOT_EXECUTED and not allow_network
            )
            if deps_skipped_no_network:
                not_executed_reasons.append("Dependency installation skipped because network access is disabled by default.")

            has_node_modules = any(
                p.startswith("node_modules/") or "/node_modules/" in p for p in files
            )
            if not has_node_modules and workspace_dir is not None:
                try:
                    ws_p = Path(workspace_dir)
                    if (ws_p / "node_modules").is_dir():
                        has_node_modules = True
                    elif ws_p.is_dir():
                        has_node_modules = any(
                            (child / "node_modules").is_dir()
                            for child in ws_p.iterdir()
                            if child.is_dir() and child.name not in ("node_modules", ".git", ".next")
                        )
                except OSError:
                    pass
            runnable_bld_stages: list[SandboxStage] = []
            skipped_bld_stages: list[SandboxStage] = []
            for st in bld_stages:
                if deps_skipped_no_network and st.adapter in ("java", "gradle", "javascript", "go", "rust"):
                    c_info = _cache_for_stage(st)
                    if st.adapter == "javascript" and (has_node_modules or c_info.get("source") == "workspace_node_modules"):
                        runnable_bld_stages.append(st)
                    elif st.adapter in ("java", "gradle") and c_info.get("available"):
                        runnable_bld_stages.append(_with_ro_cache_mount(st, c_info))
                    else:
                        skipped_bld_stages.append(st)
                elif not allow_network and st.adapter in ("java", "gradle"):
                    c_info = _cache_for_stage(st)
                    runnable_bld_stages.append(_with_ro_cache_mount(st, c_info) if c_info.get("available") else st)
                else:
                    runnable_bld_stages.append(st)

            bld_status, bld_missing_dep = (
                await _run_stage_list("build", runnable_bld_stages)
                if runnable_bld_stages
                else (STATUS_NOT_APPLICABLE, False)
            )
            if skipped_bld_stages:
                labels = ", ".join(s.label for s in skipped_bld_stages)
                reason = f"Build skipped ({labels}) because dependencies were not installed (network access disabled)."
                not_executed_reasons.append(reason)
                execution_logs.append({
                    "stage": "build",
                    "label": labels,
                    "status": "skipped_dependencies_unavailable",
                    "isolated": False,
                    "error_message": reason,
                })
                stages["build"] = STATUS_FAILED if bld_status == STATUS_FAILED else STATUS_NOT_EXECUTED
            else:
                stages["build"] = bld_status

            runnable_tst_stages: list[SandboxStage] = []
            skipped_tst_stages: list[SandboxStage] = []
            for st in tst_stages:
                if deps_skipped_no_network and st.adapter in ("java", "gradle", "javascript", "go", "rust", "python"):
                    c_info = _cache_for_stage(st)
                    if st.adapter == "javascript" and (has_node_modules or c_info.get("source") == "workspace_node_modules"):
                        runnable_tst_stages.append(st)
                    elif st.adapter in ("java", "gradle") and c_info.get("available"):
                        runnable_tst_stages.append(_with_ro_cache_mount(st, c_info))
                    else:
                        skipped_tst_stages.append(st)
                elif not allow_network and st.adapter in ("java", "gradle"):
                    c_info = _cache_for_stage(st)
                    runnable_tst_stages.append(_with_ro_cache_mount(st, c_info) if c_info.get("available") else st)
                else:
                    runnable_tst_stages.append(st)

            tst_status, _ = (
                await _run_stage_list("tests", runnable_tst_stages)
                if runnable_tst_stages
                else (STATUS_NOT_APPLICABLE, False)
            )
            if skipped_tst_stages:
                labels = ", ".join(s.label for s in skipped_tst_stages)
                reason = f"Tests skipped ({labels}) because dependencies were not installed (network access disabled)."
                not_executed_reasons.append(reason)
                execution_logs.append({
                    "stage": "tests",
                    "label": labels,
                    "status": "skipped_dependencies_unavailable",
                    "isolated": False,
                    "error_message": reason,
                })
                stages["tests"] = STATUS_FAILED if tst_status == STATUS_FAILED else STATUS_NOT_EXECUTED
            else:
                stages["tests"] = tst_status

            runnable_run_stages: list[SandboxStage] = []
            skipped_run_stages: list[SandboxStage] = []
            for st in run_stages:
                if deps_skipped_no_network and st.adapter in ("java", "gradle", "javascript", "python"):
                    c_info = _cache_for_stage(st)
                    if st.adapter == "javascript" and (has_node_modules or c_info.get("source") == "workspace_node_modules"):
                        runnable_run_stages.append(st)
                    elif st.adapter in ("java", "gradle") and c_info.get("available"):
                        runnable_run_stages.append(_with_ro_cache_mount(st, c_info))
                    else:
                        skipped_run_stages.append(st)
                elif not allow_network and st.adapter in ("java", "gradle"):
                    c_info = _cache_for_stage(st)
                    runnable_run_stages.append(_with_ro_cache_mount(st, c_info) if c_info.get("available") else st)
                else:
                    runnable_run_stages.append(st)

            run_status, _ = (
                await _run_stage_list("runtime", runnable_run_stages)
                if runnable_run_stages
                else (STATUS_NOT_APPLICABLE, False)
            )
            if skipped_run_stages:
                labels = ", ".join(s.label for s in skipped_run_stages)
                reason = f"Runtime startup check skipped ({labels}) because dependencies were not installed (network access disabled)."
                not_executed_reasons.append(reason)
                for s in skipped_run_stages:
                    runtime_verifications.append({
                        "status": STATUS_NOT_EXECUTED,
                        "stack": s.stack or s.adapter,
                        "startup_category": s.startup_category or "unknown",
                        "exit_code": None,
                        "ready": False,
                        "http_status": None,
                        "probe_path": None,
                        "timed_out": False,
                        "timeout_seconds": int(s.config.timeout_seconds),
                        "duration_ms": 0,
                        "error_summary": reason,
                        "relevant_files": list(s.relevant_files),
                    })
                execution_logs.append({
                    "stage": "runtime",
                    "label": labels,
                    "status": "skipped_dependencies_unavailable",
                    "isolated": False,
                    "error_message": reason,
                })
                stages["runtime"] = STATUS_FAILED if run_status == STATUS_FAILED else STATUS_NOT_EXECUTED
            else:
                stages["runtime"] = run_status

            runnable_api_stages: list[SandboxStage] = []
            skipped_api_stages: list[SandboxStage] = []
            for st in api_stages:
                if stages["runtime"] == STATUS_FAILED:
                    skipped_api_stages.append(st)
                elif deps_skipped_no_network and st.adapter in ("java", "gradle", "javascript", "python"):
                    c_info = _cache_for_stage(st)
                    if st.adapter == "javascript" and (has_node_modules or c_info.get("source") == "workspace_node_modules"):
                        runnable_api_stages.append(st)
                    elif st.adapter in ("java", "gradle") and c_info.get("available"):
                        runnable_api_stages.append(_with_ro_cache_mount(st, c_info))
                    else:
                        skipped_api_stages.append(st)
                elif not allow_network and st.adapter in ("java", "gradle"):
                    c_info = _cache_for_stage(st)
                    runnable_api_stages.append(_with_ro_cache_mount(st, c_info) if c_info.get("available") else st)
                else:
                    runnable_api_stages.append(st)

            api_status, _ = (
                await _run_stage_list("api_runtime", runnable_api_stages)
                if runnable_api_stages
                else (STATUS_NOT_APPLICABLE, False)
            )
            if skipped_api_stages:
                labels = ", ".join(s.label for s in skipped_api_stages)
                reason = (
                    f"API verification skipped ({labels}) because runtime startup failed."
                    if stages["runtime"] == STATUS_FAILED
                    else f"API verification skipped ({labels}) because dependencies were not installed (network access disabled)."
                )
                not_executed_reasons.append(reason)
                for s in skipped_api_stages:
                    api_runtime_verifications.append({
                        "status": STATUS_NOT_EXECUTED,
                        "stack": s.stack or s.adapter,
                        "duration_ms": 0,
                        "passed_count": 0,
                        "failed_count": 0,
                        "skipped_count": 0,
                        "not_verifiable_count": 0,
                        "error_summary": reason,
                        "checks": [],
                    })
                execution_logs.append({
                    "stage": "api_runtime",
                    "label": labels,
                    "status": "skipped_runtime_failed" if stages["runtime"] == STATUS_FAILED else "skipped_dependencies_unavailable",
                    "isolated": False,
                    "error_message": reason,
                })
                stages["api_runtime"] = STATUS_FAILED if api_status == STATUS_FAILED else STATUS_NOT_EXECUTED
            else:
                stages["api_runtime"] = api_status

        if multi_service_required:
            orchestrator = MultiServiceVerificationOrchestrator(runner=self.runner)
            multi_service_verification = await orchestrator.verify_services(
                user_id=user_id,
                files=files,
                profile=profile,
                workspace_dir=workspace_dir,
                runtime_stage_status=stages["runtime"],
                api_stage_status=stages["api_runtime"],
                build_stage_status=stages["build"],
                docker_ok=docker_ok,
            )
            ms_st = multi_service_verification["status"]
            stages["multi_service"] = ms_st if ms_st in (STATUS_PASSED, STATUS_FAILED, STATUS_NOT_EXECUTED, STATUS_NOT_APPLICABLE) else STATUS_NOT_EXECUTED
            if ms_st == STATUS_FAILED:
                execution_logs.append({
                    "stage": "multi_service",
                    "label": "Multi-service orchestration & database verification",
                    "status": "failed",
                    "isolated": docker_ok,
                    "error_message": multi_service_verification.get("error_summary") or "Multi-service verification failed.",
                })
            elif ms_st == STATUS_NOT_EXECUTED and multi_service_verification.get("error_summary"):
                reason_ms = multi_service_verification["error_summary"]
                if reason_ms not in not_executed_reasons:
                    not_executed_reasons.append(reason_ms)
                execution_logs.append({
                    "stage": "multi_service",
                    "label": "Multi-service orchestration & database verification",
                    "status": "skipped_dependencies_unavailable",
                    "isolated": False,
                    "error_message": reason_ms,
                })

        if (
            backend_url
            and "fastapi" in profile.backend_frameworks
            and (enable_full_app_integration or require_full_app_integration)
        ):
            smoke_res = await asyncio.to_thread(smoke_test_fastapi_app, backend_url)
            smoke_ok = bool(smoke_res.get("passed"))
            failed_details = "; ".join(
                f"{f.get('name')}: {f.get('detail')}" for f in (smoke_res.get("failed") or [])[:5]
            )
            checks.append({
                "adapter": "python",
                "name": "fastapi_live_smoke_test",
                "status": STATUS_PASSED if smoke_ok else STATUS_FAILED,
                "passed": smoke_ok,
                "required": bool(require_full_app_integration),
                "detail": (
                    f"Live FastAPI smoke test passed ({len(smoke_res.get('checks') or [])} check(s))"
                    if smoke_ok
                    else f"Live FastAPI smoke test failed: {failed_details or 'unknown error'}"
                ),
            })
            execution_logs.append({
                "stage": "api_runtime",
                "label": f"FastAPI live smoke test ({backend_url})",
                "status": "passed" if smoke_ok else "failed",
                "isolated": False,
                "error_message": None if smoke_ok else failed_details,
            })

        if enable_browser_e2e or require_browser_e2e:
            from app.sandbox.browser_verifier import BrowserE2EVerifier

            b_verifier = BrowserE2EVerifier(runner=self.runner)
            browser_e2e_verification = await b_verifier.verify(
                files=files,
                profile=profile,
                workspace_dir=workspace_dir,
                frontend_url=frontend_url,
                backend_url=backend_url,
            )
            b_st = browser_e2e_verification.get("status", STATUS_NOT_EXECUTED)
            stages["browser_e2e"] = (
                b_st if b_st in (STATUS_PASSED, STATUS_FAILED, STATUS_NOT_EXECUTED, STATUS_NOT_APPLICABLE) else STATUS_NOT_EXECUTED
            )
            if b_st == STATUS_FAILED:
                execution_logs.append({
                    "stage": "browser_e2e",
                    "label": "Isolated browser E2E verification",
                    "status": "failed",
                    "isolated": docker_ok,
                    "error_message": browser_e2e_verification.get("error_summary") or "Browser E2E verification failed.",
                })
            elif b_st == STATUS_NOT_EXECUTED and browser_e2e_verification.get("skip_reason"):
                reason_be = str(browser_e2e_verification["skip_reason"])
                if reason_be not in not_executed_reasons:
                    not_executed_reasons.append(reason_be)
                execution_logs.append({
                    "stage": "browser_e2e",
                    "label": "Isolated browser E2E verification",
                    "status": "skipped_dependencies_unavailable",
                    "isolated": False,
                    "error_message": reason_be,
                })

        if enable_full_app_integration or require_full_app_integration:
            from app.sandbox.full_app_integration import FullAppIntegrationVerifier

            integ_verifier = FullAppIntegrationVerifier()
            integration_verification = integ_verifier.evaluate(
                files=files,
                profile=profile,
                environment_result=environment_result,
                runtime_stage_status=stages["runtime"],
                api_stage_status=stages["api_runtime"],
                multi_service_verification=multi_service_verification,
                browser_e2e_verification=browser_e2e_verification,
            )
            i_st = integration_verification.get("status", STATUS_NOT_EXECUTED)
            stages["integration"] = (
                i_st if i_st in (STATUS_PASSED, STATUS_FAILED, STATUS_NOT_EXECUTED, STATUS_NOT_APPLICABLE) else STATUS_NOT_EXECUTED
            )
            if i_st == STATUS_FAILED:
                execution_logs.append({
                    "stage": "integration",
                    "label": "Full application integration verification",
                    "status": "failed",
                    "isolated": docker_ok,
                    "error_message": integration_verification.get("error_summary") or "Integration verification failed.",
                })
            elif i_st == STATUS_NOT_EXECUTED and integration_verification.get("skip_reason"):
                reason_ig = str(integration_verification["skip_reason"])
                if reason_ig not in not_executed_reasons:
                    not_executed_reasons.append(reason_ig)

        # Honest final classification (Stage 4.1: distinct FULLY_VERIFIED / BUILD_VERIFIED / PARTIALLY_VERIFIED / UNCOMPILED / NEEDS_REVIEW / FAILED)
        failed_checks = [c for c in all_checks if not c["passed"]]
        req_not_verifiable = [
            c for c in all_checks
            if c.get("required", True) and c.get("status") in (STATUS_NOT_EXECUTED, "NOT_VERIFIABLE", STATUS_NOT_VERIFIABLE)
        ]
        if stages["static"] == STATUS_FAILED or any(v == STATUS_FAILED for v in stages.values()):
            overall_status = "FAILED"
            verification_status = VERIFICATION_FAILED
            label = "Verification failed — review failed checks below"
        elif req_not_verifiable:
            overall_status = "FAILED"
            verification_status = VERIFICATION_NEEDS_REVIEW
            label = "Needs Review — required verification check(s) could not be verified"
        elif stages["build"] == STATUS_NOT_EXECUTED:
            overall_status = "PARTIALLY VERIFIED"
            verification_status = VERIFICATION_UNCOMPILED
            label = "Uncompiled — static checks passed; build/tests/runtime not executed"
        elif (
            stages["runtime"] == STATUS_PASSED
            and (not api_runtime_required or stages["api_runtime"] == STATUS_PASSED)
            and (not multi_service_required or stages["multi_service"] == STATUS_PASSED)
            and (not browser_e2e_required or stages["browser_e2e"] == STATUS_PASSED)
            and (not integration_required or stages["integration"] == STATUS_PASSED)
            and not any(v == STATUS_NOT_EXECUTED for v in stages.values())
        ):
            overall_status = "FULLY VERIFIED"
            verification_status = VERIFICATION_FULLY_VERIFIED
            label = "Fully Verified in isolated sandbox (build/tests/runtime/api_runtime/multi_service passed)"
        elif stages["runtime"] == STATUS_PASSED and integration_required and stages["integration"] != STATUS_PASSED:
            overall_status = "PARTIALLY VERIFIED"
            verification_status = VERIFICATION_PARTIALLY_VERIFIED
            label = "Runtime passed — full application integration not verified (required for FULLY VERIFIED)"
        elif stages["runtime"] == STATUS_PASSED and browser_e2e_required and stages["browser_e2e"] != STATUS_PASSED:
            overall_status = "PARTIALLY VERIFIED"
            verification_status = VERIFICATION_PARTIALLY_VERIFIED
            label = "Runtime passed — browser E2E verification not verified (required for FULLY VERIFIED)"
        elif stages["runtime"] == STATUS_PASSED and multi_service_required and stages["multi_service"] != STATUS_PASSED:
            overall_status = "PARTIALLY VERIFIED"
            verification_status = VERIFICATION_PARTIALLY_VERIFIED
            label = "Runtime passed — multi-service/database verification not verified (required for FULLY VERIFIED)"
        elif stages["runtime"] == STATUS_PASSED and api_runtime_required and stages["api_runtime"] != STATUS_PASSED:
            overall_status = "PARTIALLY VERIFIED"
            verification_status = VERIFICATION_PARTIALLY_VERIFIED
            label = "Runtime started in isolated sandbox — live API verification not verified (required for FULLY VERIFIED)"
        elif stages["build"] == STATUS_PASSED or stages["tests"] == STATUS_PASSED:
            # Build or tests alone must NEVER qualify as FULLY VERIFIED
            overall_status = "BUILD VERIFIED"
            verification_status = VERIFICATION_BUILD_VERIFIED
            if runtime_required:
                label = "Build/tests passed in isolated sandbox — runtime startup not verified (required for FULLY VERIFIED)"
            else:
                label = "Build/tests passed in isolated sandbox — runtime startup not verified"
        elif any(v == STATUS_NOT_EXECUTED for v in stages.values()):
            overall_status = "PARTIALLY VERIFIED"
            verification_status = VERIFICATION_PARTIALLY_VERIFIED
            label = "Partially Verified — static checks passed; some execution stages were skipped"
        else:
            overall_status = "UNVERIFIED"
            verification_status = VERIFICATION_NEEDS_REVIEW
            label = "Generated — unverified"

        from app.sandbox.startup_diagnoser import diagnose_verification_report

        diagnosis = diagnose_verification_report(
            failed_checks=failed_checks,
            execution_logs=execution_logs,
            stages=stages,
            runtime_verifications=runtime_verifications,
            api_runtime_verifications=api_runtime_verifications,
            multi_service_verification=multi_service_verification,
            browser_e2e_verification=browser_e2e_verification,
            integration_verification=integration_verification,
            files=files,
        )
        stage_summary = {
            "passed": sum(1 for v in stages.values() if v == STATUS_PASSED),
            "failed": sum(1 for v in stages.values() if v == STATUS_FAILED),
            "skipped": sum(1 for v in stages.values() if v == STATUS_NOT_EXECUTED),
            "not_applicable": sum(1 for v in stages.values() if v == STATUS_NOT_APPLICABLE),
        }

        critical_failures = [c for c in failed_checks if c.get("required", True)]
        missing_entrypoints = [
            c["name"] for c in critical_failures
            if c["name"].endswith("_entrypoint")
        ]
        missing_deps = [
            c["name"] for c in critical_failures
            if c["name"].endswith("_declared_dependencies")
            or c["name"] in ("python_dependencies", "package_json_present")
        ]
        unresolved_local_imports = [
            c["detail"] for c in critical_failures
            if c["name"] in ("python_local_imports_resolve", "js_imports_resolve")
        ]
        completeness_summary = {
            "missing_required_files": missing_required,
            "empty_essential_files": empty_code_files,
            "missing_entrypoints": missing_entrypoints,
            "missing_dependencies": missing_deps,
            "unresolved_local_imports": unresolved_local_imports,
            "critical_failure_count": len(critical_failures),
            "warning_count": len(integration_warnings),
        }

        primary_rt = runtime_verifications[0] if runtime_verifications else {
            "status": stages["runtime"],
            "stack": (profile.backend_frameworks[0] if profile.backend_frameworks else None),
            "startup_category": None,
            "exit_code": None,
            "ready": False,
            "http_status": None,
            "probe_path": None,
            "timed_out": False,
            "timeout_seconds": None,
            "duration_ms": 0,
            "error_summary": None,
            "relevant_files": [],
        }

        primary_api_rt = api_runtime_verifications[0] if api_runtime_verifications else {
            "status": stages["api_runtime"],
            "stack": (profile.backend_frameworks[0] if profile.backend_frameworks else None),
            "duration_ms": 0,
            "passed_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "not_verifiable_count": 0,
            "error_summary": None,
            "checks": [],
        }

        from app.agent.project_lifecycle import build_verification_evidence_records

        result_payload = {
            "project_name": profile.project_name,
            "profile": profile.to_dict(),
            "adapters_used": [a.name for a in adapters],
            "total_files": len(files),
            "stages": stages,
            "stage_summary": stage_summary,
            "overall_status": overall_status,
            "verification_status": verification_status,
            "label": label,
            "passed": overall_status in ("FULLY VERIFIED", "BUILD VERIFIED", "PARTIALLY VERIFIED"),
            "fully_verified": verification_status == VERIFICATION_FULLY_VERIFIED,
            "build_verified": stages["build"] == STATUS_PASSED,
            "tests_verified": stages["tests"] == STATUS_PASSED,
            "runtime_required": runtime_required,
            "runtime_verified": stages["runtime"] == STATUS_PASSED,
            "runtime_verification": primary_rt,
            "runtime_verifications": runtime_verifications,
            "api_runtime_required": api_runtime_required,
            "api_runtime_verified": stages["api_runtime"] == STATUS_PASSED,
            "api_runtime_verification": primary_api_rt,
            "api_runtime_verifications": api_runtime_verifications,
            "multi_service_required": multi_service_required,
            "multi_service_verified": stages["multi_service"] == STATUS_PASSED,
            "multi_service_verification": multi_service_verification,
            "browser_e2e_required": browser_e2e_required,
            "browser_e2e_verified": stages["browser_e2e"] == STATUS_PASSED,
            "browser_e2e_verification": browser_e2e_verification,
            "integration_required": integration_required,
            "integration_verified": stages["integration"] == STATUS_PASSED,
            "integration_verification": integration_verification,
            "sandbox_available": docker_ok,
            "checks": all_checks,
            "failed_checks": failed_checks,
            "integration_warnings": integration_warnings,
            "completeness_summary": completeness_summary,
            "diagnosis": diagnosis,
            "security_scan": security_scan,
            "not_executed_reasons": not_executed_reasons,
            "execution_logs": execution_logs,
            "issues": [f"{c['name']}: {c['detail']}" for c in failed_checks if c.get("required", True)],
            "limitations": not_executed_reasons,
            # Legacy lifecycle alias for existing UI compatibility
            "lifecycle": {
                "generated": stages["generated"] == STATUS_PASSED,
                "static_verified": stages["static"] == STATUS_PASSED,
                "built": "passed" if stages["build"] == STATUS_PASSED else ("failed" if stages["build"] == STATUS_FAILED else "skipped_no_sandbox"),
                "tested": "passed" if stages["tests"] == STATUS_PASSED else ("failed" if stages["tests"] == STATUS_FAILED else "skipped_no_sandbox"),
                "running": "passed" if stages["runtime"] == STATUS_PASSED else ("failed" if stages["runtime"] == STATUS_FAILED else "skipped_no_sandbox"),
            },
        }
        result_payload["verification_evidence"] = build_verification_evidence_records(
            result_payload, files
        )
        return result_payload


def render_verification_report_markdown(report: dict[str, Any]) -> str:
    """Renders a clean human-readable VERIFICATION_REPORT.md to package inside the project ZIP."""
    profile = report.get("profile") or {}
    stages = report.get("stages") or {}
    checks = list(report.get("checks") or [])
    v_status = report.get("verification_status") or report.get("overall_status", "UNVERIFIED")
    lines = [
        f"# Verification Report — {report.get('project_name', 'Project')}",
        "",
        f"**Verification Status:** {v_status}",
        f"**Overall Status:** {report.get('overall_status', 'UNVERIFIED')}",
        f"**Summary:** {report.get('label', '')}",
    ]
    if report.get("reverified"):
        lines.append("**Re-verified:** yes")
    if report.get("reverified_at"):
        lines.append(f"**Re-verified At:** {str(report['reverified_at'])[:40]}")
    elif report.get("report_generated_at"):
        lines.append(f"**Report Generated At:** {str(report['report_generated_at'])[:40]}")
    if report.get("reverified") and report.get("verification_summary"):
        lines.append(f"**Latest Verification Summary:** {str(report['verification_summary'])[:400]}")
    lines.extend([
        f"**Architecture:** {profile.get('architecture', 'unknown')}",
        f"**Languages:** {', '.join(profile.get('languages') or []) or 'none detected'}",
        f"**Frameworks:** {', '.join((profile.get('frontend_frameworks') or []) + (profile.get('backend_frameworks') or [])) or 'none detected'}",
        f"**Total Source Files:** {report.get('total_files', 0)} (excluding VERIFICATION_REPORT.md)",
        "",
        "## Verification Stages",
        f"- Generated: **{stages.get('generated', STATUS_NOT_EXECUTED)}**",
        f"- Static: **{stages.get('static', STATUS_NOT_EXECUTED)}**",
        f"- Dependencies: **{stages.get('dependencies', STATUS_NOT_APPLICABLE)}**",
        f"- Build: **{stages.get('build', STATUS_NOT_APPLICABLE)}**",
        f"- Tests: **{stages.get('tests', STATUS_NOT_APPLICABLE)}**",
        f"- Runtime: **{stages.get('runtime', STATUS_NOT_APPLICABLE)}**",
        f"- API Runtime: **{stages.get('api_runtime', STATUS_NOT_APPLICABLE)}**",
        f"- Multi-Service: **{stages.get('multi_service', STATUS_NOT_APPLICABLE)}**",
        f"- Browser E2E: **{stages.get('browser_e2e', STATUS_NOT_APPLICABLE)}**",
        f"- Integration: **{stages.get('integration', STATUS_NOT_APPLICABLE)}**",
        "",
    ])
    static_executed = [c for c in checks if c.get("status") in (STATUS_PASSED, STATUS_FAILED)]
    if static_executed:
        lines.append("## Static Checks Executed")
        for c in static_executed:
            req_tag = "required" if c.get("required", True) else "advisory"
            lines.append(f"- **{c['name']}** ({c['status']}, {req_tag}): {c.get('detail', '')}")
        lines.append("")

    exec_logs = list(report.get("execution_logs") or [])
    executed_stages = [l for l in exec_logs if l.get("status") in ("passed", "failed", "timeout", "error")]
    skipped_stages = [l for l in exec_logs if str(l.get("status", "")).startswith("skipped") or l.get("status") in ("sandbox_unavailable", "no_workspace")]
    lines.append("## Build / Tests Executed")
    if executed_stages:
        for l in executed_stages:
            lines.append(f"- **{l.get('stage', 'stage')}** — {l.get('label', '')}: **{l.get('status')}**")
    else:
        lines.append("- None executed in this environment.")
    lines.append("")

    lines.append("## Build / Tests Skipped")
    if skipped_stages or report.get("not_executed_reasons"):
        for l in skipped_stages:
            lines.append(f"- **{l.get('stage', 'stage')}** — {l.get('label', '')}: {l.get('error_message') or l.get('status')}")
        for r in (report.get("not_executed_reasons") or []):
            if not any(r in str(l.get("error_message") or "") for l in skipped_stages):
                lines.append(f"- {r}")
    else:
        lines.append("- None skipped.")
    lines.append("")

    critical_failures = [c for c in (report.get("failed_checks") or []) if c.get("required", True)]
    lines.append("## Critical Failures")
    if critical_failures:
        for c in critical_failures:
            lines.append(f"- **{c['name']}** ({c['status']}): {c.get('detail', '')}")
    else:
        lines.append("- None.")
    lines.append("")

    req_val = report.get("requirement_validation") or {}
    unverified_items: list[str] = [
        f"{c['name']}: {c.get('detail', '')}"
        for c in checks
        if c.get("status") in (STATUS_NOT_EXECUTED, "NOT_VERIFIABLE")
    ]
    func_val = req_val.get("functional_validation") or {}
    for nv in (func_val.get("not_verifiable_results") or []):
        unverified_items.append(f"{nv.get('module')}:{nv.get('capability')} (NOT_VERIFIABLE): {nv.get('reason', '')}")
    if any(v == STATUS_NOT_EXECUTED for v in stages.values()):
        unverified_items.extend(
            f"stage:{k} was NOT EXECUTED"
            for k, v in stages.items()
            if v == STATUS_NOT_EXECUTED
        )
    lines.append("## Unverified Requirements")
    if unverified_items:
        for u in unverified_items:
            lines.append(f"- {u}")
    else:
        lines.append("- None.")
    lines.append("")

    blockers = list(report.get("completion_blockers") or [])
    lines.append("## Completion Blockers")
    if blockers:
        for b in blockers:
            lines.append(f"- {b}")
    else:
        lines.append("- None.")
    lines.append("")

    diag = report.get("diagnosis") or {}
    if diag.get("findings"):
        lines.append("## Root-Cause Diagnosis")
        lines.append(f"**Primary Category:** {diag.get('primary_category', 'unknown')}")
        for f in diag["findings"][:10]:
            loc_str = ", ".join(
                f"{a['file']}:{a['line']}" if a.get("line") else a["file"]
                for a in (f.get("affected_files") or [])
            )
            loc_suffix = f" ({loc_str})" if loc_str else ""
            lines.append(f"- **[{f.get('category')}] {f.get('name')}**{loc_suffix}: {f.get('message', '')[:200]}")
            if f.get("suggested_fix"):
                lines.append(f"  - Fix: {f['suggested_fix']}")
        lines.append("")
    s4_diags = list(diag.get("stage4_diagnoses") or [])
    if s4_diags:
        lines.append("## Stage 4.4 Failure Diagnoses")
        for d in s4_diags[:12]:
            ds_tag = " [downstream]" if d.get("is_downstream") else ""
            lines.append(
                f"- **{d.get('failure_id')}** [{d.get('failure_category')}/{d.get('verification_stage')}]{ds_tag} "
                f"(service=`{d.get('affected_service')}`, confidence=`{d.get('confidence')}`, cause=`{d.get('cause_status')}`): "
                f"{d.get('error_summary', '')[:200]}"
            )
        lines.append("")

    repair_results = list(report.get("repair_attempts_detail") or [])
    if repair_results:
        lines.append("## Stage 4.4 Repair Attempts")
        for rr in repair_results[:6]:
            lines.append(
                f"- **{rr.get('repair_attempt_id')}**: `{rr.get('final_repair_status')}` | "
                f"rollback=`{rr.get('rollback_status')}` | regression=`{rr.get('regression_result')}` | "
                f"files={', '.join(rr.get('applied_changes') or []) or 'none'}"
            )
        lines.append("")

    if report.get("integration_warnings"):
        lines.append("## Integration Warnings (Advisory)")
        for w in report["integration_warnings"][:15]:
            lines.append(
                f"- **[{w.get('category', 'warning')}] {w.get('file_path', '')}**: {w.get('message', '')}"
            )
        lines.append("")
    repair_summary = report.get("repair_summary")
    if isinstance(repair_summary, dict):
        repaired_flag = "yes" if repair_summary.get("repaired") else "no"
        attempts_val = int(repair_summary.get("attempts") or 0)
        stop_reason = str(repair_summary.get("stop_reason") or "none")[:80]
        q_count = int(repair_summary.get("quality_issue_count") or 0)
        lines.append("## Repair Summary")
        lines.append(f"- **Repaired:** {repaired_flag}")
        lines.append(f"- **Repair Attempts:** {attempts_val}")
        lines.append(f"- **Stop Reason:** {stop_reason}")
        lines.append(f"- **Batch Quality Issues:** {q_count}")
        lines.append("")

    batch_prov = [r for r in (report.get("batch_provenance") or []) if isinstance(r, dict)]
    deg_avoided = [d for d in (report.get("degradation_avoided") or []) if isinstance(d, dict)]
    if batch_prov or deg_avoided:
        lines.append("## Generation & Repair Provenance")
        if batch_prov:
            lines.append("| Batch | Provider | Model | Tokens Out | Files | Truncated |")
            lines.append("| --- | --- | --- | ---: | ---: | --- |")
            for rec in batch_prov[:40]:
                b_key = str(rec.get("batch_key") or "unknown")[:60].replace("|", "/")
                prov = str(rec.get("provider") or "unknown")[:40].replace("|", "/")
                mdl = str(rec.get("model_id") or "unknown")[:80].replace("|", "/")
                tok = rec.get("tokens_out")
                tok_s = str(int(tok)) if isinstance(tok, int) and not isinstance(tok, bool) else "0"
                f_rec = int(rec.get("files_received") or 0)
                f_exp = int(rec.get("files_expected") or 0)
                trunc_s = "yes" if rec.get("truncated") else "no"
                lines.append(f"| {b_key} | {prov} | {mdl} | {tok_s} | {f_rec}/{f_exp} | {trunc_s} |")
        if deg_avoided:
            lines.append("")
            lines.append("### Degradation Avoidance")
            for d in deg_avoided[:20]:
                prov = str(d.get("provider") or "unknown")[:40]
                mdl = str(d.get("model_id") or "unknown")[:80]
                reason = str(d.get("reason") or "degraded")[:60]
                rem = d.get("remaining_seconds")
                rem_s = f"{float(rem):.0f}s" if isinstance(rem, (int, float)) else "0s"
                lines.append(f"- `{prov}/{mdl}` — reason: `{reason}` (cooldown remaining: {rem_s})")
        lines.append("")

    if report.get("runtime_verifications"):
        lines.append("## Runtime Verification")
        for rt in report["runtime_verifications"]:
            lines.append(
                f"- **{rt.get('stack', 'unknown')}** (`{rt.get('startup_category', 'unknown')}`): "
                f"**{rt.get('status', STATUS_NOT_EXECUTED)}** | "
                f"ready={rt.get('ready')} | http_status={rt.get('http_status')} | "
                f"exit_code={rt.get('exit_code')} | timed_out={rt.get('timed_out')} | "
                f"duration_ms={rt.get('duration_ms', 0)}"
            )
            if rt.get("error_summary"):
                lines.append(f"  - Summary: {rt['error_summary']}")
        lines.append("")

    if report.get("api_runtime_verifications"):
        lines.append("## API Runtime Verification")
        for art in report["api_runtime_verifications"]:
            lines.append(
                f"- **{art.get('stack', 'unknown')}**: **{art.get('status', STATUS_NOT_EXECUTED)}** | "
                f"passed={art.get('passed_count', 0)} failed={art.get('failed_count', 0)} "
                f"skipped={art.get('skipped_count', 0)} not_verifiable={art.get('not_verifiable_count', 0)} | "
                f"duration_ms={art.get('duration_ms', 0)}"
            )
            if art.get("error_summary"):
                lines.append(f"  - Summary: {art['error_summary']}")
            for chk in (art.get("checks") or [])[:12]:
                lines.append(
                    f"  - `{chk.get('method')} {chk.get('path')}` ({chk.get('category')}): "
                    f"**{chk.get('status')}** (expected={chk.get('expected_status')}, actual={chk.get('actual_status')})"
                )
        lines.append("")

    ms_ver = report.get("multi_service_verification")
    if isinstance(ms_ver, dict) and ms_ver.get("is_multi_service"):
        lines.append("## Multi-Service Verification")
        lines.append(
            f"- **Status:** {ms_ver.get('status', STATUS_NOT_EXECUTED)} | "
            f"startup_order={', '.join(ms_ver.get('startup_order') or [])} | "
            f"network_cleaned_up={ms_ver.get('network_cleaned_up', True)}"
        )
        if ms_ver.get("error_summary"):
            lines.append(f"- **Summary:** {ms_ver['error_summary']}")
        for sv in (ms_ver.get("services") or [])[:15]:
            lvl = f" level={sv.get('db_verification_level')}" if sv.get("db_verification_level") else ""
            lines.append(
                f"  - `{sv.get('service_name')}` ({sv.get('service_type')}/{sv.get('runtime_type')}): "
                f"startup={sv.get('startup_status')} db={sv.get('db_connection_status')}{lvl} "
                f"inter={sv.get('inter_service_status')} cleanup={sv.get('cleanup_status')}"
            )
        lines.append("")

    be_ver = report.get("browser_e2e_verification")
    if isinstance(be_ver, dict) and be_ver.get("status") != STATUS_NOT_APPLICABLE:
        lines.append("## Browser E2E Verification")
        lines.append(
            f"- **Status:** {be_ver.get('status', STATUS_NOT_EXECUTED)} | "
            f"render={be_ver.get('page_rendering')} | cors={be_ver.get('cors_status')} | "
            f"console_errors={len(be_ver.get('console_errors') or [])} | "
            f"failed_requests={len(be_ver.get('failed_requests') or [])}"
        )
        if be_ver.get("skip_reason"):
            lines.append(f"- **Skip Reason:** {be_ver['skip_reason']}")
        if be_ver.get("error_summary") and be_ver.get("status") == STATUS_FAILED:
            lines.append(f"- **Summary:** {be_ver['error_summary']}")
        lines.append("")

    ig_ver = report.get("integration_verification")
    if isinstance(ig_ver, dict) and ig_ver.get("status") != STATUS_NOT_APPLICABLE:
        lines.append("## Full Application Integration")
        lines.append(
            f"- **Status:** {ig_ver.get('status', STATUS_NOT_EXECUTED)} | "
            f"stack={ig_ver.get('stack_id')} | db_level={ig_ver.get('db_verification_level')} | "
            f"crud={ig_ver.get('crud_status')} | live_fe_be={ig_ver.get('frontend_backend_live_verified')}"
        )
        if ig_ver.get("error_summary"):
            lines.append(f"- **Summary:** {ig_ver['error_summary']}")
        lines.append("")

    if report.get("not_executed_reasons"):
        lines.append("## Not Executed Reasons")
        for r in report["not_executed_reasons"]:
            lines.append(f"- {r}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


universal_verifier = UniversalVerificationEngine()
