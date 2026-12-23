import ast
import json
import re
import shlex
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig, docker_runner
from app.sandbox.runtime_registry import get_runtime_spec

# Strictly standardized verification statuses
STATUS_PASSED = "PASSED"
STATUS_FAILED = "FAILED"
STATUS_NOT_EXECUTED = "NOT EXECUTED"
STATUS_NOT_APPLICABLE = "NOT APPLICABLE"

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
]

_REL_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|export\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*)["'](\.[^"']+)["']"""
)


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
        ("sqlite", r"\bsqlite\b"),
        ("mongodb", r"\bmongo(?:db)?\b|mongoose|pymongo"),
        ("redis", r"\bredis\b"),
        ("h2", r"\bh2database\b|jdbc:h2"),
    ]:
        if re.search(marker, all_text, re.IGNORECASE):
            dbs.add(db_name)

    is_ai_ml = any(
        k in all_text
        for k in ("scikit-learn", "sklearn", "pytorch", "torch", "tensorflow", "langchain", "embedding", "pypdf", "rag", "jupyter", "pandas", "numpy")
    ) or any(lp.endswith(".ipynb") for lp in low_paths)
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


def _resolve_relative_js_import(source_path: str, imp: str, all_files: set[str]) -> bool:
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
        f"{base}.mjs", f"{base}.css", f"{base}.json",
        f"{base}/index.js", f"{base}/index.jsx", f"{base}/index.ts",
    ]
    return any(c in all_files for c in candidates)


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
        checks.append({
            "adapter": self.name,
            "name": "python_dependencies",
            "status": STATUS_PASSED if has_deps else STATUS_FAILED,
            "passed": has_deps,
            "required": False,
            "detail": "Dependency manifest declared" if has_deps else "Missing requirements.txt or pyproject.toml",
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
                    command=["sh", "-c", f"cd {sd} && python -m compileall -q ."],
                    allow_network=False,
                    extra_env=dict(spec.cache_env),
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
        if "fastapi" not in profile.backend_frameworks:
            return []
        sd = shlex.quote(self._subdir(files))
        spec = get_runtime_spec("python")
        return [
            SandboxStage(
                stage="runtime",
                adapter=self.name,
                label="FastAPI application startup check",
                config=SandboxConfig(
                    image=spec.image or "python:3.12-slim",
                    command=["sh", "-c", f"cd {sd} && python -c 'from app.main import app; assert app is not None'"],
                    allow_network=False,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    timeout_seconds=45,
                ),
            )
        ]


class JavaScriptNodeAdapter(BaseVerificationAdapter):
    name = "javascript"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return any(Path(p).name.lower() == "package.json" for p in files)

    def _pkg_paths(self, files: dict[str, str]) -> list[str]:
        return sorted(p for p in files if Path(p).name.lower() == "package.json")

    def static_checks(self, files: dict[str, str], profile: ProjectProfile) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        file_set = set(files.keys())
        for pkg_p in self._pkg_paths(files):
            try:
                pkg = json.loads(files[pkg_p])
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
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


class JavaSpringAdapter(BaseVerificationAdapter):
    name = "java"

    def matches(self, profile: ProjectProfile, files: dict[str, str]) -> bool:
        return "java" in profile.languages or any(
            Path(p).name.lower() in ("pom.xml", "build.gradle", "build.gradle.kts") for p in files
        )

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
        gradles = sorted(p for p in files if Path(p).name.lower() in ("build.gradle", "build.gradle.kts"))
        if gradles:
            spec = get_runtime_spec("gradle")
            for gradle in gradles:
                sd = str(Path(gradle).parent).replace("\\", "/") or "."
                stages.append(
                    SandboxStage(
                        stage="build",
                        adapter=self.name,
                        label=f"Gradle compile offline ({sd})",
                        config=SandboxConfig(
                            image=spec.image or "gradle:8-jdk17",
                            command=["sh", "-c", f"cd {shlex.quote(sd)} && gradle compileJava --offline"],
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
        pems = sorted(p for p in files if Path(p).name.lower() == "pom.xml")
        if not pems:
            return []
        spec = get_runtime_spec("java")
        return [
            SandboxStage(
                stage="tests",
                adapter=self.name,
                label=f"Maven tests offline ({str(Path(pom).parent).replace(chr(92), '/') or '.'})",
                config=SandboxConfig(
                    image=spec.image or "maven:3.9-eclipse-temurin-17",
                    command=[
                        "sh",
                        "-c",
                        f"cd {shlex.quote(str(Path(pom).parent).replace(chr(92), '/') or '.')} && mvn -B -o test",
                    ],
                    allow_network=False,
                    writable_mount=True,
                    extra_env=dict(spec.cache_env),
                    tmpfs_size=spec.default_tmpfs_size,
                    memory_limit=spec.default_memory_limit,
                    pids_limit=spec.default_pids_limit,
                    timeout_seconds=150,
                ),
            )
            for pom in pems
        ]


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
            "required": False,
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
        placeholders = [
            p for p, c in files.items()
            if not p.lower().endswith(".md") and any(pat.search(c) for pat in _PLACEHOLDER_PATTERNS)
        ]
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
                "required": False,
                "detail": "No TODO/placeholder stubs" if not placeholders else f"Placeholders in: {', '.join(placeholders[:5])}",
            },
        ]
        return checks, sec

    async def verify(
        self,
        *,
        user_id: str,
        files: dict[str, str],
        project_name: str = "generated-project",
        workspace_dir: Optional[Path] = None,
        allow_network: bool = False,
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
        for ad in adapters:
            all_checks.extend(ad.static_checks(files, profile))

        univ_checks, security_scan = self._run_security_and_placeholder_checks(files)
        all_checks.extend(univ_checks)

        static_ok = all(c["passed"] for c in all_checks if c.get("required", True))
        stages: dict[str, str] = {
            "generated": STATUS_PASSED if files else STATUS_FAILED,
            "static": STATUS_PASSED if static_ok else STATUS_FAILED,
            "dependencies": STATUS_NOT_APPLICABLE,
            "build": STATUS_NOT_APPLICABLE,
            "tests": STATUS_NOT_APPLICABLE,
            "runtime": STATUS_NOT_APPLICABLE,
        }
        not_executed_reasons: list[str] = []
        execution_logs: list[dict[str, Any]] = []

        # Collect applicable isolated execution stages across matching adapters
        dep_stages: list[SandboxStage] = []
        bld_stages: list[SandboxStage] = []
        tst_stages: list[SandboxStage] = []
        run_stages: list[SandboxStage] = []
        for ad in adapters:
            dep_stages.extend(ad.dependency_stages(profile, files, allow_network=allow_network))
            bld_stages.extend(ad.build_stages(profile, files))
            tst_stages.extend(ad.test_stages(profile, files))
            run_stages.extend(ad.runtime_stages(profile, files))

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
            not_executed_reasons.append(reason)
            execution_logs.append({
                "stage": "sandbox_check",
                "status": "sandbox_unavailable" if not docker_ok else "no_workspace",
                "isolated": False,
                "error_message": reason,
            })
        else:
            async def _run_stage_list(stage_name: str, items: list[SandboxStage]) -> str:
                if not items:
                    return STATUS_NOT_APPLICABLE
                ok = True
                for item in items:
                    res: ExecutionResult = await self.runner.execute_in_sandbox(
                        user_id=user_id,
                        workspace_dir=workspace_dir,
                        config=item.config,
                    )
                    execution_logs.append({"stage": stage_name, "label": item.label, **res.to_dict()})
                    if res.status != "passed":
                        ok = False
                return STATUS_PASSED if ok else STATUS_FAILED

            stages["dependencies"] = (
                await _run_stage_list("dependencies", dep_stages)
                if dep_stages
                else (STATUS_NOT_EXECUTED if (profile.package_managers and not allow_network) else STATUS_NOT_APPLICABLE)
            )
            if stages["dependencies"] == STATUS_NOT_EXECUTED:
                not_executed_reasons.append("Dependency installation skipped because network access is disabled by default.")
            stages["build"] = await _run_stage_list("build", bld_stages)
            stages["tests"] = await _run_stage_list("tests", tst_stages)
            stages["runtime"] = await _run_stage_list("runtime", run_stages)

        # Honest final classification (never claim FULLY VERIFIED if any required check was NOT EXECUTED!)
        failed_checks = [c for c in all_checks if not c["passed"]]
        if stages["static"] == STATUS_FAILED or any(v == STATUS_FAILED for v in stages.values()):
            overall_status = "FAILED"
            label = "Verification failed — review failed checks below"
        elif any(v == STATUS_NOT_EXECUTED for v in stages.values()):
            overall_status = "PARTIALLY VERIFIED"
            label = "Partially Verified — static checks passed; build/tests/runtime not executed"
        elif stages["build"] == STATUS_PASSED or stages["tests"] == STATUS_PASSED or stages["runtime"] == STATUS_PASSED:
            overall_status = "FULLY VERIFIED"
            label = "Fully Verified in isolated sandbox"
        else:
            overall_status = "UNVERIFIED"
            label = "Generated — unverified"

        return {
            "project_name": profile.project_name,
            "profile": profile.to_dict(),
            "adapters_used": [a.name for a in adapters],
            "total_files": len(files),
            "stages": stages,
            "overall_status": overall_status,
            "label": label,
            "passed": overall_status in ("FULLY VERIFIED", "PARTIALLY VERIFIED"),
            "runtime_verified": stages["runtime"] == STATUS_PASSED,
            "sandbox_available": docker_ok,
            "checks": all_checks,
            "failed_checks": failed_checks,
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


def render_verification_report_markdown(report: dict[str, Any]) -> str:
    """Renders a clean human-readable VERIFICATION_REPORT.md to package inside the project ZIP."""
    profile = report.get("profile") or {}
    stages = report.get("stages") or {}
    lines = [
        f"# Verification Report — {report.get('project_name', 'Project')}",
        "",
        f"**Overall Status:** {report.get('overall_status', 'UNVERIFIED')}",
        f"**Summary:** {report.get('label', '')}",
        f"**Architecture:** {profile.get('architecture', 'unknown')}",
        f"**Languages:** {', '.join(profile.get('languages') or []) or 'none detected'}",
        f"**Frameworks:** {', '.join((profile.get('frontend_frameworks') or []) + (profile.get('backend_frameworks') or [])) or 'none detected'}",
        f"**Total Files:** {report.get('total_files', 0)}",
        "",
        "## Verification Stages",
        f"- Generated: **{stages.get('generated', STATUS_NOT_EXECUTED)}**",
        f"- Static: **{stages.get('static', STATUS_NOT_EXECUTED)}**",
        f"- Dependencies: **{stages.get('dependencies', STATUS_NOT_APPLICABLE)}**",
        f"- Build: **{stages.get('build', STATUS_NOT_APPLICABLE)}**",
        f"- Tests: **{stages.get('tests', STATUS_NOT_APPLICABLE)}**",
        f"- Runtime: **{stages.get('runtime', STATUS_NOT_APPLICABLE)}**",
        "",
    ]
    if report.get("failed_checks"):
        lines.append("## Failed / Advisory Checks")
        for c in report["failed_checks"]:
            lines.append(f"- **{c['name']}** ({c['status']}): {c['detail']}")
        lines.append("")
    if report.get("not_executed_reasons"):
        lines.append("## Not Executed Reasons")
        for r in report["not_executed_reasons"]:
            lines.append(f"- {r}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


universal_verifier = UniversalVerificationEngine()
