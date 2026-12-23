import ast
import io
import json
import re
import shutil
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.agent.coding_classifier import classify_coding_request
from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.database.models import FileRecord
from app.security.file_validation import resolve_user_storage_path, save_user_file

# Safe source & configuration file extensions allowed inside generated project bundles.
# Executables and host shell scripts are intentionally excluded for security.
PROJECT_WRITABLE_EXTENSIONS: set[str] = {
    ".py", ".jsx", ".tsx", ".ts", ".js", ".mjs", ".css", ".scss", ".html", ".json",
    ".java", ".kt", ".swift", ".go", ".rs", ".cs", ".cpp", ".c", ".h", ".hpp",
    ".php", ".rb", ".xml", ".properties", ".toml", ".cfg", ".ini",
    ".yml", ".yaml", ".sql", ".md", ".txt", ".csv", ".svg",
    ".example", ".env", ".gitignore",
}

PROJECT_SPECIAL_FILENAMES: set[str] = {
    "Dockerfile",
    "Makefile",
    ".gitignore",
    ".env.example",
    ".dockerignore",
}

PROJECT_FORBIDDEN_EXTENSIONS: set[str] = {
    ".exe", ".bat", ".cmd", ".ps1", ".dll", ".so", ".dylib",
    ".jar", ".class", ".war", ".msi", ".scr", ".vbs", ".sh",
}

CDN_REACT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"unpkg\.com/(?:react|react-dom|@babel|babel)", re.IGNORECASE),
    re.compile(r"cdn\.jsdelivr\.net/npm/(?:react|react-dom|@babel|babel)", re.IGNORECASE),
    re.compile(r"cdnjs\.cloudflare\.com/ajax/libs/(?:react|babel)", re.IGNORECASE),
    re.compile(r"esm\.sh/react", re.IGNORECASE),
    re.compile(r"text/babel", re.IGNORECASE),
]

PLACEHOLDER_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bTODO\b"),
    re.compile(r"\bFIXME\b"),
    re.compile(r"YOUR_CODE_HERE", re.IGNORECASE),
    re.compile(r"//\s*\.\.\.\s*(?:existing|rest|other|implement|add more)", re.IGNORECASE),
    re.compile(r"#\s*\.\.\.\s*(?:existing|rest|other|implement|add more)", re.IGNORECASE),
    re.compile(r"/\*\s*\.\.\.\s*\*/"),
]

_FILE_BLOCK_RE = re.compile(
    r"(?:^|\n)(?:===\s*FILE:\s*([^\n=]+?)\s*===|#{2,4}\s*`?([A-Za-z0-9_.\-/]+?\.[A-Za-z0-9]+)`?\s*|\*\*`?([A-Za-z0-9_.\-/]+?\.[A-Za-z0-9]+)`?\*\*\s*:?)\s*\n```[a-zA-Z0-9_.-]*\s*\n(.*?)```",
    re.DOTALL,
)

_ALT_FILE_BLOCK_RE = re.compile(
    r"```[a-zA-Z0-9_.-]*\s+(?:file(?:name)?|path)=[\"']?([A-Za-z0-9_.\-/]+)[\"']?\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)

_REL_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|export\s+(?:[\s\S]*?\s+from\s+)?)["'](\.[^"']+)["']"""
)


def _derive_slug(goal: str) -> str:
    stop = {
        "create", "build", "make", "develop", "generate", "scaffold", "implement",
        "design", "a", "an", "the", "simple", "complete", "full", "stack", "using",
        "with", "and", "for", "of", "in", "on", "to", "that", "app", "application",
        "project", "react", "vite", "nextjs", "vue", "angular", "spring", "boot",
        "fastapi", "flask", "django", "node", "express", "mysql", "postgresql",
        "postgres", "mongodb", "sqlite", "redis", "python", "java", "javascript",
        "typescript", "tailwind", "css",
    }
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", (goal or "").lower()) if w not in stop and len(w) > 1]
    slug = "-".join(words[:4])
    return re.sub(r"-+", "-", slug).strip("-") or "generated-project"


def detect_project_stack(goal: str) -> dict[str, Any]:
    """Dynamically derives project stack, type, slug, and components from ANY user request."""
    intent = classify_coding_request(goal)
    slug = _derive_slug(goal)

    frontend = intent.frontend[0] if intent.frontend else None
    backend = intent.backend[0] if intent.backend else None
    # Infer backend when user asks for full-stack/database without naming one explicitly
    if not backend and intent.databases and not frontend:
        backend = "fastapi" if "python" in intent.languages else "express" if "javascript" in intent.languages else "fastapi"
    if not backend and intent.ai_ml and "python" in (intent.languages or ["python"]):
        backend = "fastapi" if any(k in (goal or "").lower() for k in ("api", "app", "analyzer", "chatbot", "q&a", "web")) else None

    has_frontend = bool(frontend)
    has_backend = bool(backend)
    is_spring = backend == "spring-boot"

    return {
        "slug": slug,
        "category": intent.category,
        "languages": intent.languages,
        "frontend": frontend,
        "backend": backend,
        "databases": intent.databases,
        "ai_ml": intent.ai_ml,
        "has_frontend": has_frontend,
        "has_backend": has_backend,
        "is_fullstack": has_frontend and has_backend,
        "is_spring_react": is_spring and frontend in ("react-vite", "nextjs"),
    }


def sanitize_relative_project_path(raw_path: str) -> str:
    """Validates and normalizes a relative path inside a generated project bundle."""
    p = (raw_path or "").strip().strip("`").strip('"').strip("'").replace("\\", "/")
    p = re.sub(r"^/+", "", p)
    p = re.sub(r"^\./", "", p)
    if not p or "\x00" in p or ":" in p.split("/")[0]:
        raise ValidationError(f"Invalid generated file path: {raw_path!r}")

    parts = [seg for seg in p.split("/") if seg and seg != "."]
    if not parts or any(seg == ".." for seg in parts):
        raise ValidationError(f"Unsafe path traversal detected in generated file path: {raw_path!r}")

    clean_parts = []
    for seg in parts:
        cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", seg)
        if not cleaned or cleaned in (".", ".."):
            raise ValidationError(f"Invalid segment in generated file path: {raw_path!r}")
        clean_parts.append(cleaned)

    rel = "/".join(clean_parts)
    filename = clean_parts[-1]
    suffix = Path(filename).suffix.lower()

    if suffix in PROJECT_FORBIDDEN_EXTENSIONS:
        raise ValidationError(f"Disallowed file extension in generated project: {suffix}")
    if filename in PROJECT_SPECIAL_FILENAMES:
        return rel
    if suffix not in PROJECT_WRITABLE_EXTENSIONS:
        raise ValidationError(f"Unsupported generated project file extension: {suffix or filename}")
    return rel


def parse_multi_file_output(text: str, *, strip_root_prefix: Optional[str] = None) -> dict[str, str]:
    """Parses multi-file LLM output formatted with === FILE: path === blocks.

    Section-splits on === FILE: ... === headers so nested fenced code blocks
    inside Markdown files (e.g. README.md project trees) never truncate early.
    """
    parsed: dict[str, str] = {}
    if not text:
        return parsed

    header_re = re.compile(r"(?:^|\n)===\s*FILE:\s*([^\n=]+?)\s*===\s*\n")
    matches = list(header_re.finditer(text))
    for i, m in enumerate(matches):
        raw_path = m.group(1).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        section = text[start:end].strip()
        fence_open = re.match(r"^```[a-zA-Z0-9_.-]*\s*\n", section)
        if fence_open:
            inner = section[fence_open.end():]
            last_close = inner.rfind("\n```")
            if last_close != -1:
                section = inner[:last_close]
            elif inner.endswith("```"):
                section = inner[:-3]
        if not raw_path or not section.strip():
            continue
        try:
            rel = sanitize_relative_project_path(raw_path)
        except ValidationError:
            continue
        if strip_root_prefix and rel.startswith(strip_root_prefix + "/"):
            rel = rel[len(strip_root_prefix) + 1:]
        parsed[rel] = section.rstrip() + "\n"

    for m in _FILE_BLOCK_RE.finditer(text):
        raw_path = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        body = m.group(4) or ""
        if not raw_path or not body.strip():
            continue
        try:
            rel = sanitize_relative_project_path(raw_path)
        except ValidationError:
            continue
        if strip_root_prefix and rel.startswith(strip_root_prefix + "/"):
            rel = rel[len(strip_root_prefix) + 1:]
        parsed.setdefault(rel, body.rstrip() + "\n")

    for m in _ALT_FILE_BLOCK_RE.finditer(text):
        raw_path = (m.group(1) or "").strip()
        body = m.group(2) or ""
        if not raw_path or not body.strip():
            continue
        try:
            rel = sanitize_relative_project_path(raw_path)
        except ValidationError:
            continue
        if strip_root_prefix and rel.startswith(strip_root_prefix + "/"):
            rel = rel[len(strip_root_prefix) + 1:]
        parsed.setdefault(rel, body.rstrip() + "\n")

    return parsed


def _stack_summary(stack: dict[str, Any]) -> str:
    parts = [f"Project slug: {stack['slug']}"]
    if stack["languages"]:
        parts.append(f"Languages: {', '.join(stack['languages'])}")
    if stack["frontend"]:
        parts.append(f"Frontend: {stack['frontend']}")
    if stack["backend"]:
        parts.append(f"Backend: {stack['backend']}")
    if stack["databases"]:
        parts.append(f"Database(s): {', '.join(stack['databases'])}")
    if stack["ai_ml"]:
        parts.append(f"AI/ML components: {', '.join(stack['ai_ml'])}")
    return "\n".join(parts)


def build_project_plan_prompt(goal: str, stack: dict[str, Any]) -> str:
    return (
        f"Design a concise, complete technical architecture plan tailored to this request:\n{goal}\n\n"
        f"{_stack_summary(stack)}\n\n"
        "Derive everything dynamically from the user's requirements. Include:\n"
        "1. Core domain entities, database schema, and validation rules\n"
        "2. Exact API endpoints, HTTP methods, request/response JSON contracts (if applicable)\n"
        "3. Exact nested folder structure and file responsibilities\n"
        "4. Required dependencies and environment variables (never hardcode secrets; use .env.example)\n"
        "5. Testing & verification strategy\n"
        "Keep it crisp and actionable."
    )


def build_backend_prompt(goal: str, stack: dict[str, Any], plan_text: str) -> str:
    backend = stack.get("backend") or "backend"
    dbs = ", ".join(stack.get("databases") or []) or "appropriate database"
    extra = ""
    if backend == "spring-boot":
        extra = (
            "- Use Spring Boot 3.2.x (Java 17, Maven), `spring-boot-starter-web`, `spring-boot-starter-data-jpa`, "
            "`spring-boot-starter-validation`, database driver, and `spring-boot-starter-test`. Avoid Lombok.\n"
            "- Use `jakarta.persistence.*` and `jakarta.validation.constraints.*`.\n"
            "- Include entity, DTOs, repository, service, REST controller, CorsConfig (allowing `http://localhost:5173`), "
            "GlobalExceptionHandler (`@RestControllerAdvice`), `application.properties`, `pom.xml`, and a controller test.\n"
        )
    elif backend == "fastapi":
        extra = (
            "- Use Python FastAPI + Pydantic + Uvicorn + SQLAlchemy (or appropriate client) + Pytest.\n"
            "- Include `backend/requirements.txt`, `backend/.env.example`, modular `app/` package "
            "(config, database, models, schemas, services/routes, `main.py` with CORS for `http://localhost:5173`), and `tests/`.\n"
        )
    elif backend == "express":
        extra = (
            "- Use Node.js + Express with `backend/package.json`, `cors`, validation, routes, controllers, models, "
            "error middleware, `.env.example`, and test file.\n"
        )
    return (
        f"Generate the COMPLETE `{backend}` backend files (with {dbs}) for:\n{goal}\n\n"
        f"Architecture plan:\n{plan_text[:2800]}\n\n"
        "STRICT RULES:\n"
        "- Prefix EVERY file with:\n"
        "=== FILE: backend/relative/path.ext ===\n"
        "```lang\n<complete working code>\n```\n"
        "- Zero TODOs, zero placeholders, zero '// ... existing code'.\n"
        "- Never hardcode secrets or API keys; use environment variables and provide `backend/.env.example`.\n"
        "- Align all REST endpoints, HTTP methods, and JSON payloads with the architecture plan.\n"
        f"{extra}"
    )


def build_frontend_prompt(goal: str, stack: dict[str, Any], plan_text: str) -> str:
    fe = stack.get("frontend") or "react-vite"
    return (
        f"Generate the COMPLETE `{fe}` frontend files for:\n{goal}\n\n"
        f"Architecture plan:\n{plan_text[:2800]}\n\n"
        "STRICT RULES:\n"
        "- Prefix EVERY file with:\n"
        "=== FILE: frontend/relative/path.ext ===\n"
        "```lang\n<complete working code>\n```\n"
        "- NEVER use CDN React/Babel imports (no unpkg, jsdelivr, cdnjs, esm.sh, text/babel).\n"
        "- Use normal ES module imports and declare every dependency in `frontend/package.json`.\n"
        "- Every relative import MUST resolve to an exact file you output.\n"
        "- Include reusable components, pages, API service layer matching the backend contract, "
        "loading/empty/error states, and responsive Tailwind CSS styling.\n"
        "- Include `frontend/package.json`, `frontend/vite.config.js` (if Vite), `frontend/index.html`, "
        "`frontend/src/main.jsx`, `frontend/src/App.jsx`, services, components, and pages.\n"
        "- Zero TODOs or placeholders."
    )


def build_single_project_prompt(goal: str, stack: dict[str, Any], plan_text: str) -> str:
    return (
        f"Generate ALL complete, connected files for this project:\n{goal}\n\n"
        f"{_stack_summary(stack)}\n\n"
        f"Architecture plan:\n{plan_text[:2800]}\n\n"
        "STRICT RULES:\n"
        "- Prefix EVERY file with:\n"
        "=== FILE: relative/path.ext ===\n"
        "```lang\n<complete working code>\n```\n"
        "- Choose the idiomatic folder structure, language, dependencies, config files, tests, and `.env.example` "
        "matching the user's request.\n"
        "- If Python: include `requirements.txt`, modular code, and pytest tests.\n"
        "- If JS/TS/React/Vite/Next/Vue/Angular: include `package.json` and NEVER use CDN React/Babel imports.\n"
        "- If AI/ML or RAG: include clean data loading/preprocessing, training or indexing pipeline, inference/query module, and tests.\n"
        "- Never hardcode secrets. Zero TODOs or placeholder stubs."
    )


def _resolve_relative_import(source_path: str, imp: str, all_files: set[str]) -> bool:
    src_dir = Path(source_path).parent
    raw_target = (src_dir / imp).as_posix()
    parts: list[str] = []
    for seg in raw_target.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
        else:
            parts.append(seg)
    base = "/".join(parts)
    candidates = [
        base, f"{base}.js", f"{base}.jsx", f"{base}.ts", f"{base}.tsx",
        f"{base}.css", f"{base}.json", f"{base}/index.js", f"{base}/index.jsx", f"{base}/index.ts",
    ]
    return any(c in all_files for c in candidates)


def verify_project_files(files: dict[str, str], stack: dict[str, Any]) -> dict[str, Any]:
    """Performs general-purpose static verification across ANY generated language/stack.

    Never executes arbitrary generated code directly on the host.
    """
    checks: list[dict[str, Any]] = []
    issues: list[str] = []
    file_set = set(files.keys())

    def add_check(name: str, passed: bool, detail: str, *, required: bool = True) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail, "required": required})
        if not passed and required:
            issues.append(f"{name}: {detail}")

    # 1. Basic non-empty project sanity
    add_check(
        "files_generated",
        len(files) >= 2 and all(bool(v.strip()) for v in files.values()),
        f"{len(files)} non-empty file(s) generated" if files else "No files generated",
    )

    add_check(
        "readme_present",
        any(p.lower().endswith("readme.md") for p in file_set),
        "README.md included" if any(p.lower().endswith("readme.md") for p in file_set) else "Missing README.md",
        required=False,
    )

    # 2. Frontend checks (when frontend files exist)
    fe_prefix = "frontend/" if any(p.startswith("frontend/") for p in file_set) else ""
    pkg_path = f"{fe_prefix}package.json" if f"{fe_prefix}package.json" in file_set else ("package.json" if "package.json" in file_set else None)
    if stack.get("has_frontend") or pkg_path:
        cdn_hits = [
            path
            for path, content in files.items()
            if path.endswith((".html", ".js", ".jsx", ".ts", ".tsx"))
            and any(pat.search(content) for pat in CDN_REACT_PATTERNS)
        ]
        add_check(
            "no_cdn_react_imports",
            len(cdn_hits) == 0,
            "No CDN React/Babel imports found" if not cdn_hits else f"CDN imports detected in: {', '.join(cdn_hits)}",
        )

        if pkg_path:
            pkg_ok = False
            pkg_detail = f"{pkg_path} invalid"
            try:
                pkg = json.loads(files[pkg_path])
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                scripts = pkg.get("scripts") or {}
                if not deps:
                    pkg_detail = f"{pkg_path} declares no dependencies"
                elif stack.get("frontend") == "react-vite" and any(d not in deps for d in ("react", "react-dom", "vite")):
                    missing = [d for d in ("react", "react-dom", "vite") if d not in deps]
                    pkg_detail = f"Missing dependencies: {', '.join(missing)}"
                elif "dev" not in scripts and "start" not in scripts:
                    pkg_detail = "Missing 'dev' or 'start' script"
                else:
                    pkg_ok = True
                    pkg_detail = f"Valid JSON ({len(deps)} dependencies, scripts configured)"
            except json.JSONDecodeError as exc:
                pkg_detail = f"Invalid JSON: {exc.msg}"
            add_check("package_json_valid", pkg_ok, pkg_detail)

        broken_imports: list[str] = []
        for path, content in files.items():
            if Path(path).suffix.lower() in (".js", ".jsx", ".ts", ".tsx"):
                for imp in _REL_IMPORT_RE.findall(content):
                    if not _resolve_relative_import(path, imp, file_set):
                        broken_imports.append(f"{path} -> {imp}")
        add_check(
            "frontend_imports_resolve",
            len(broken_imports) == 0,
            "All relative JS/TS/JSX imports resolve" if not broken_imports else f"Unresolved: {', '.join(broken_imports[:6])}",
        )

    # 3. Safe Python static AST syntax check (zero host code execution!)
    py_files = {p: c for p, c in files.items() if p.endswith(".py")}
    if py_files:
        syntax_errors: list[str] = []
        for path, content in py_files.items():
            try:
                ast.parse(content, filename=path)
            except SyntaxError as exc:
                syntax_errors.append(f"{path}:{exc.lineno} ({exc.msg})")
        add_check(
            "python_syntax_valid",
            len(syntax_errors) == 0,
            f"All {len(py_files)} Python file(s) parsed cleanly with ast.parse"
            if not syntax_errors
            else f"Syntax error(s): {', '.join(syntax_errors[:4])}",
        )
        has_py_deps = any(
            p.endswith(("requirements.txt", "pyproject.toml", "Pipfile")) for p in file_set
        )
        add_check(
            "python_dependencies_declared",
            has_py_deps,
            "requirements.txt / pyproject.toml present" if has_py_deps else "Missing requirements.txt or pyproject.toml",
            required=False,
        )

    # 4. Validate all JSON and XML files (pom.xml, tsconfig.json, etc.)
    bad_configs: list[str] = []
    for path, content in files.items():
        if path == pkg_path:
            continue
        if path.endswith(".json"):
            try:
                json.loads(content)
            except json.JSONDecodeError as exc:
                bad_configs.append(f"{path}: {exc.msg}")
        elif path.endswith(".xml"):
            try:
                ET.fromstring(content)
            except ET.ParseError as exc:
                bad_configs.append(f"{path}: {exc}")
    if bad_configs or any(p.endswith((".json", ".xml")) for p in file_set):
        add_check(
            "config_files_valid",
            len(bad_configs) == 0,
            "All JSON/XML configuration files parsed cleanly" if not bad_configs else f"Invalid config: {', '.join(bad_configs[:4])}",
        )

    # 5. Spring Boot structural check (only when backend is actually Spring Boot)
    if stack.get("backend") == "spring-boot":
        has_pom = any(p.endswith("pom.xml") for p in file_set)
        has_props = any(p.endswith(("application.properties", "application.yml", "application.yaml")) for p in file_set)
        has_ctrl = any(p.endswith(".java") and "@RestController" in c for p, c in files.items())
        has_entity = any(p.endswith(".java") and ("@Entity" in c or "/entity/" in p or "/model/" in p) for p, c in files.items())
        missing_sb = [
            lbl for lbl, ok in [
                ("pom.xml", has_pom),
                ("application.properties/yml", has_props),
                ("@RestController", has_ctrl),
                ("entity/model", has_entity),
            ] if not ok
        ]
        add_check(
            "spring_boot_structure",
            len(missing_sb) == 0,
            "Spring Boot project structure verified" if not missing_sb else f"Missing: {', '.join(missing_sb)}",
        )

    # 6. Full-stack CORS & API route sanity
    if stack.get("is_fullstack"):
        backend_all = "\n".join(c for p, c in files.items() if p.startswith("backend/"))
        has_cors = bool(
            re.search(r"cors|CrossOrigin|addCorsMappings|CORSMiddleware", backend_all, re.IGNORECASE)
        )
        add_check(
            "cors_configured",
            has_cors,
            "CORS configuration detected in backend" if has_cors else "No CORS configuration detected",
            required=False,
        )

        # Verify at least one /api/ route declared in backend appears in frontend API calls
        be_routes = set(re.findall(r"""["'](/api/[a-zA-Z0-9_-]+)""", backend_all))
        fe_all = "\n".join(c for p, c in files.items() if p.startswith("frontend/"))
        route_ok = True
        detail = "API endpoints aligned between backend and frontend"
        if be_routes:
            matched = [r for r in be_routes if r in fe_all or r.replace("/api/", "/") in fe_all]
            route_ok = len(matched) > 0
            detail = (
                f"Matched routes: {', '.join(sorted(matched)[:5])}"
                if route_ok
                else f"Backend routes ({', '.join(sorted(be_routes)[:4])}) not referenced in frontend"
            )
        add_check("api_endpoints_match", route_ok, detail, required=bool(be_routes))

    # 7. Placeholder / TODO advisory
    placeholder_hits = [
        path for path, content in files.items()
        if not path.lower().endswith(".md") and any(pat.search(content) for pat in PLACEHOLDER_PATTERNS)
    ]
    add_check(
        "no_placeholders",
        len(placeholder_hits) == 0,
        "No TODO/placeholder stubs detected" if not placeholder_hits else f"Placeholders found in: {', '.join(placeholder_hits[:6])}",
        required=False,
    )

    # 8. Honest external runtime tool availability notes
    tools = {
        "python": bool(shutil.which("python") or shutil.which("python3")),
        "node": bool(shutil.which("node")),
        "npm": bool(shutil.which("npm")),
        "java": bool(shutil.which("java")),
        "mvn": bool(shutil.which("mvn")),
        "go": bool(shutil.which("go")),
        "cargo": bool(shutil.which("cargo")),
    }
    limitations: list[str] = []
    if stack.get("backend") == "spring-boot":
        if not tools["mvn"]:
            limitations.append("Maven (`mvn`) is not installed in this environment, so Spring Boot compilation and JUnit tests were NOT executed.")
        else:
            limitations.append("Generated Maven compilation/tests were not auto-executed for safety; run `mvn clean test` locally in `backend/`.")
    if stack.get("has_frontend") or pkg_path:
        limitations.append("Frontend `npm install && npm run build` was not auto-executed for safety (no arbitrary package install); run locally.")
    if py_files:
        limitations.append("Generated Python files passed static AST syntax verification only; runtime execution and pytest were not auto-executed on the host.")

    core_passed = all(c["passed"] for c in checks if c.get("required", True))
    return {
        "passed": core_passed,
        "checks": checks,
        "issues": issues,
        "limitations": limitations,
        "tools_available": tools,
    }


def save_project_bundle(
    db: Session,
    *,
    user_id: str,
    project_slug: str,
    files: dict[str, str],
    verification: dict[str, Any],
    project_id: Optional[str] = None,
) -> tuple[FileRecord, dict[str, Any]]:
    """Writes all validated project files to an isolated workspace directory and creates
    a downloadable ZIP archive tracked in FileRecord.
    """
    if not files:
        raise ValidationError("No valid project files were generated to save.")

    safe_slug = re.sub(r"[^A-Za-z0-9_-]", "-", project_slug or "generated-project").strip("-") or "generated-project"
    settings = get_settings()
    user_root = (settings.storage_path / user_id).resolve()
    bundle_dir = (user_root / "projects" / uuid.uuid4().hex).resolve()
    try:
        bundle_dir.relative_to(user_root)
    except ValueError:
        raise ValidationError("Invalid project storage scope.")
    bundle_dir.mkdir(parents=True, exist_ok=True)

    zip_buf = io.BytesIO()
    saved_paths: list[str] = []
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_raw in sorted(files.keys()):
            rel = sanitize_relative_project_path(rel_raw)
            content_bytes = files[rel].encode("utf-8")
            dest = (bundle_dir / rel).resolve()
            try:
                dest.relative_to(bundle_dir)
            except ValueError:
                raise ValidationError(f"Blocked unsafe file path: {rel}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content_bytes)
            zf.writestr(f"{safe_slug}/{rel}", content_bytes)
            saved_paths.append(rel)

    zip_bytes = zip_buf.getvalue()
    stored_zip = save_user_file(user_id, ".zip", zip_bytes)
    zip_path = resolve_user_storage_path(user_id, stored_zip)
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        raise ValidationError("Failed to save generated project archive.")

    zip_name = f"{safe_slug}.zip"
    record = FileRecord(
        user_id=user_id,
        project_id=project_id,
        original_name=zip_name,
        stored_name=stored_zip,
        mime_type="application/zip",
        size_bytes=len(zip_bytes),
        category="generated",
        extracted_text="\n".join(saved_paths[:120]),
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    download_url = f"/api/v1/files/{record.id}/download"
    artifact = {
        "type": "project_bundle",
        "status": "completed" if verification.get("passed") else "needs_review",
        "filename": zip_name,
        "name": zip_name,
        "file_id": record.id,
        "url": download_url,
        "download_url": download_url,
        "mime_type": "application/zip",
        "size_bytes": len(zip_bytes),
        "file_count": len(saved_paths),
        "files": saved_paths,
        "verification": verification,
    }
    return record, artifact
