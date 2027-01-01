"""Extensible technology & framework detector registry for Layer 1: Universal Project Detection.

Design invariants:
- Registered detectors implement a common `TechnologyDetector` interface.
- New language/framework detectors can be added independently via `DetectorRegistry.register()`.
- Every detection cites concrete file evidence and distinguishes confirmed vs inferred signals.
- Never executes project code or inspects secret values.
- Unknown or malformed manifests are explicitly surfaced rather than misclassified.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

from app.schemas.blueprint import (
    EvidenceItem,
    TechnologyDetection,
    UnsupportedComponent,
)

# Directories and files that must never be scanned for detection
IGNORED_DIRS: frozenset[str] = frozenset({
    "node_modules", ".git", ".hg", ".svn", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".venv", "venv", "env", ".tox",
    "dist", "build", "target", ".next", ".nuxt", ".output", "out",
    "vendor", "bin", "obj", ".dart_tool", ".gradle", ".idea", ".vscode",
    "coverage", ".turbo", ".parcel-cache",
})

SECRET_FILE_NAMES: frozenset[str] = frozenset({
    ".env", ".env.local", ".env.production", ".env.development", ".env.test",
    ".env.staging", "id_rsa", "id_ed25519", "credentials.json", "secrets.json",
    ".npmrc", ".pypirc", ".netrc",
})

SECRET_EXTENSIONS: frozenset[str] = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".crt",
})

BINARY_EXTENSIONS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".jar", ".war",
    ".pyc", ".pyo", ".pyd", ".wasm", ".woff", ".woff2", ".ttf", ".eot",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".webm", ".sqlite", ".db",
})


def is_secret_path(rel_path: str) -> bool:
    name = Path(rel_path).name.lower()
    if name in (".env.example", ".env.sample", ".env.template"):
        return False
    if name in SECRET_FILE_NAMES or name.startswith(".env."):
        return True
    if Path(rel_path).suffix.lower() in SECRET_EXTENSIONS:
        return True
    return False


def is_ignored_path(rel_path: str) -> bool:
    parts = [p.lower() for p in Path(rel_path).parts]
    if any(part in IGNORED_DIRS for part in parts[:-1]):
        return True
    if Path(rel_path).suffix.lower() in BINARY_EXTENSIONS:
        return True
    return False


def sanitize_files_for_detection(files: dict[str, str]) -> dict[str, str]:
    """Filters out secret files, ignored generated/vendor dirs, and path-traversal keys."""
    clean: dict[str, str] = {}
    for rel, content in sorted(files.items()):
        norm = rel.replace("\\", "/").lstrip("/")
        if not norm or ".." in Path(norm).parts:
            continue
        if is_secret_path(norm) or is_ignored_path(norm):
            continue
        if isinstance(content, str) and "\x00" in content[:1024]:
            continue
        clean[norm] = content
    return clean


@dataclass
class DetectionContext:
    app_root: str
    root_files: dict[str, str]  # paths relative to app_root
    all_files: dict[str, str]   # full workspace-relative paths
    malformed_items: list[UnsupportedComponent] = field(default_factory=list)
    parsed_json: dict[str, Any] = field(default_factory=dict)
    parsed_yaml: dict[str, Any] = field(default_factory=dict)

    def get_json(self, rel_path: str) -> Optional[dict[str, Any]]:
        if rel_path in self.parsed_json:
            return self.parsed_json[rel_path]
        raw = self.root_files.get(rel_path)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                self.parsed_json[rel_path] = data
                return data
            self.malformed_items.append(UnsupportedComponent(
                component=rel_path,
                reason=f"Expected JSON object in {rel_path}, got {type(data).__name__}.",
                status="malformed",
                files=[self._full_path(rel_path)],
            ))
        except json.JSONDecodeError as exc:
            self.malformed_items.append(UnsupportedComponent(
                component=rel_path,
                reason=f"Malformed JSON in {rel_path}: {exc.msg} (line {exc.lineno}).",
                status="malformed",
                files=[self._full_path(rel_path)],
            ))
        return None

    def get_yaml(self, rel_path: str) -> Optional[dict[str, Any]]:
        if rel_path in self.parsed_yaml:
            return self.parsed_yaml[rel_path]
        raw = self.root_files.get(rel_path)
        if raw is None:
            return None
        try:
            data = yaml.safe_load(raw)
            if isinstance(data, dict):
                self.parsed_yaml[rel_path] = data
                return data
            if data is not None:
                self.malformed_items.append(UnsupportedComponent(
                    component=rel_path,
                    reason=f"Expected YAML mapping in {rel_path}.",
                    status="malformed",
                    files=[self._full_path(rel_path)],
                ))
        except yaml.YAMLError as exc:
            self.malformed_items.append(UnsupportedComponent(
                component=rel_path,
                reason=f"Malformed YAML in {rel_path}: {exc}",
                status="malformed",
                files=[self._full_path(rel_path)],
            ))
        return None

    def _full_path(self, rel_path: str) -> str:
        return rel_path if self.app_root == "." else f"{self.app_root}/{rel_path}"

    def names_lower(self) -> set[str]:
        return {Path(p).name.lower() for p in self.root_files}


class TechnologyDetector(ABC):
    id: str = ""
    name: str = ""
    category: str = ""

    @abstractmethod
    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        raise NotImplementedError


class DetectorRegistry:
    def __init__(self) -> None:
        self._detectors: dict[str, TechnologyDetector] = {}

    def register(self, detector: TechnologyDetector) -> None:
        if not detector.id:
            raise ValueError("Detector must define a non-empty 'id'.")
        self._detectors[detector.id] = detector

    def unregister(self, detector_id: str) -> None:
        self._detectors.pop(detector_id, None)

    def list_detectors(self) -> list[str]:
        return list(self._detectors.keys())

    def run_all(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        results: list[TechnologyDetection] = []
        for det in self._detectors.values():
            results.extend(det.detect(ctx))
        return results


def _ev(ctx: DetectionContext, rel_file: str, subject: str, signal: str, kind: str = "confirmed") -> EvidenceItem:
    return EvidenceItem(
        subject=subject,
        file=ctx._full_path(rel_file),
        signal=signal,
        kind=kind,  # type: ignore[arg-type]
    )


class NodeEcosystemDetector(TechnologyDetector):
    id = "node_ecosystem"
    name = "Node.js / JS / TS Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        out: list[TechnologyDetection] = []
        names = ctx.names_lower()
        has_pkg = "package.json" in ctx.root_files
        has_ts = "tsconfig.json" in names or any(p.endswith((".ts", ".tsx")) for p in ctx.root_files)
        has_js = any(p.endswith((".js", ".jsx", ".mjs", ".cjs")) for p in ctx.root_files)

        if not (has_pkg or has_ts or has_js):
            return out

        if has_ts:
            ev_file = "tsconfig.json" if "tsconfig.json" in names else next(p for p in ctx.root_files if p.endswith((".ts", ".tsx")))
            out.append(TechnologyDetection(
                name="typescript", category="language", app_root=ctx.app_root,
                confidence=0.95, status="confirmed",
                evidence=[_ev(ctx, ev_file, "typescript", "TypeScript config or source files")],
            ))
        if has_js or has_pkg:
            ev_file = "package.json" if has_pkg else next(p for p in ctx.root_files if p.endswith((".js", ".jsx", ".mjs", ".cjs")))
            out.append(TechnologyDetection(
                name="javascript", category="language", app_root=ctx.app_root,
                confidence=0.95 if has_pkg else 0.85, status="confirmed",
                evidence=[_ev(ctx, ev_file, "javascript", "package.json or JS source files")],
            ))

        if not has_pkg:
            return out

        pkg = ctx.get_json("package.json")
        node_ver = str((pkg.get("engines") or {}).get("node")) if pkg and isinstance(pkg.get("engines"), dict) and pkg["engines"].get("node") else None
        out.append(TechnologyDetection(
            name="node", category="runtime", version=node_ver, app_root=ctx.app_root,
            confidence=0.95, status="confirmed",
            evidence=[_ev(ctx, "package.json", "node", "package.json manifest")],
        ))

        # Package manager via lockfile
        pm_map = [
            ("pnpm-lock.yaml", "pnpm"),
            ("yarn.lock", "yarn"),
            ("bun.lockb", "bun"),
            ("bun.lock", "bun"),
            ("package-lock.json", "npm"),
        ]
        pm_found = False
        for lf, pm in pm_map:
            if lf in names:
                out.append(TechnologyDetection(
                    name=pm, category="package_manager", app_root=ctx.app_root,
                    confidence=0.98, status="confirmed",
                    evidence=[_ev(ctx, lf, pm, f"Lockfile {lf}")],
                ))
                pm_found = True
                break
        if not pm_found:
            out.append(TechnologyDetection(
                name="npm", category="package_manager", app_root=ctx.app_root,
                confidence=0.7, status="inferred",
                evidence=[_ev(ctx, "package.json", "npm", "Default Node package manager (no lockfile)", kind="inferred")],
            ))

        if not pkg:
            return out

        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        dep_low = {str(k).lower(): str(v) for k, v in deps.items()}

        fw_rules: list[tuple[str, str, str, list[str]]] = [
            ("react", "frontend_framework", "react", []),
            ("vite", "build_system", "vite", ["vite.config.js", "vite.config.ts", "vite.config.mjs"]),
            ("next", "frontend_framework", "nextjs", ["next.config.js", "next.config.mjs", "next.config.ts"]),
            ("@angular/core", "frontend_framework", "angular", ["angular.json"]),
            ("vue", "frontend_framework", "vue", ["vue.config.js"]),
            ("nuxt", "frontend_framework", "nuxt", ["nuxt.config.ts", "nuxt.config.js"]),
            ("svelte", "frontend_framework", "svelte", ["svelte.config.js"]),
            ("express", "backend_framework", "express", []),
            ("@nestjs/core", "backend_framework", "nestjs", ["nest-cli.json"]),
            ("fastify", "backend_framework", "fastify", []),
            ("electron", "desktop_framework", "electron", []),
            ("@tauri-apps/api", "desktop_framework", "tauri", []),
            ("react-native", "mobile_framework", "react-native", []),
        ]
        for dep_key, cat, tech_name, cfg_files in fw_rules:
            ev_list: list[EvidenceItem] = []
            ver = dep_low.get(dep_key)
            if dep_key in dep_low:
                ev_list.append(_ev(ctx, "package.json", tech_name, f"Dependency '{dep_key}' ({ver})"))
            for cf in cfg_files:
                if cf in names:
                    ev_list.append(_ev(ctx, cf, tech_name, f"Config file {cf}"))
            if ev_list:
                out.append(TechnologyDetection(
                    name=tech_name, category=cat, version=ver, app_root=ctx.app_root,
                    confidence=0.96, status="confirmed", evidence=ev_list,
                ))

        # CLI / Library detection
        if pkg.get("bin") or any(k in dep_low for k in ("commander", "yargs", "oclif", "cac")):
            out.append(TechnologyDetection(
                name="node-cli", category="cli", app_root=ctx.app_root,
                confidence=0.9, status="confirmed",
                evidence=[_ev(ctx, "package.json", "node-cli", "package.json bin/CLI dependency")],
            ))
        elif (pkg.get("main") or pkg.get("exports")) and not any(
            d.category in ("frontend_framework", "backend_framework", "desktop_framework", "mobile_framework")
            for d in out
        ):
            out.append(TechnologyDetection(
                name="js-library", category="library", app_root=ctx.app_root,
                confidence=0.8, status="inferred",
                evidence=[_ev(ctx, "package.json", "js-library", "package.json exports/main without app framework", kind="inferred")],
            ))
        return out


class PythonEcosystemDetector(TechnologyDetector):
    id = "python_ecosystem"
    name = "Python Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        out: list[TechnologyDetection] = []
        names = ctx.names_lower()
        py_manifests = [m for m in ("pyproject.toml", "requirements.txt", "pipfile", "setup.py") if m in names]
        has_py = any(p.endswith(".py") for p in ctx.root_files)
        has_ipynb = any(p.endswith(".ipynb") for p in ctx.root_files)

        if not (py_manifests or has_py or has_ipynb):
            return out

        ev_file = py_manifests[0] if py_manifests else next(p for p in ctx.root_files if p.endswith((".py", ".ipynb")))
        out.append(TechnologyDetection(
            name="python", category="language", app_root=ctx.app_root,
            confidence=0.96, status="confirmed",
            evidence=[_ev(ctx, ev_file, "python", "Python manifest or source files")],
        ))

        py_ver = None
        if "pyproject.toml" in ctx.root_files:
            m = re.search(r'requires-python\s*=\s*["\']([^"\']+)["\']', ctx.root_files["pyproject.toml"], re.IGNORECASE)
            if m:
                py_ver = m.group(1)
        out.append(TechnologyDetection(
            name="python3", category="runtime", version=py_ver, app_root=ctx.app_root,
            confidence=0.95, status="confirmed",
            evidence=[_ev(ctx, ev_file, "python3", "Python runtime required")],
        ))

        # Package manager
        if "uv.lock" in names:
            out.append(TechnologyDetection(name="uv", category="package_manager", app_root=ctx.app_root, confidence=0.98, status="confirmed", evidence=[_ev(ctx, "uv.lock", "uv", "uv.lock")]))
        elif "poetry.lock" in names or ("pyproject.toml" in ctx.root_files and "poetry" in ctx.root_files["pyproject.toml"].lower()):
            lf = "poetry.lock" if "poetry.lock" in names else "pyproject.toml"
            out.append(TechnologyDetection(name="poetry", category="package_manager", app_root=ctx.app_root, confidence=0.92, status="confirmed", evidence=[_ev(ctx, lf, "poetry", "Poetry config/lockfile")]))
        elif "pipfile" in names or "pipfile.lock" in names:
            out.append(TechnologyDetection(name="pipenv", category="package_manager", app_root=ctx.app_root, confidence=0.92, status="confirmed", evidence=[_ev(ctx, "Pipfile" if "Pipfile" in ctx.root_files else ev_file, "pipenv", "Pipfile")]))
        else:
            out.append(TechnologyDetection(name="pip", category="package_manager", app_root=ctx.app_root, confidence=0.85 if "requirements.txt" in names else 0.7, status="confirmed" if "requirements.txt" in names else "inferred", evidence=[_ev(ctx, ev_file, "pip", "Python package manager", kind="confirmed" if "requirements.txt" in names else "inferred")]))

        text_blob = "\n".join(ctx.root_files.values()).lower()
        for fw, marker in [("fastapi", "fastapi"), ("django", "django"), ("flask", "flask")]:
            if marker in text_blob or (fw == "django" and "manage.py" in names):
                match_file = next((p for p, c in ctx.root_files.items() if marker in c.lower()), "manage.py" if "manage.py" in names else ev_file)
                out.append(TechnologyDetection(
                    name=fw, category="backend_framework", app_root=ctx.app_root,
                    confidence=0.92, status="confirmed",
                    evidence=[_ev(ctx, match_file, fw, f"'{marker}' reference in {match_file}")],
                ))

        ai_markers = ("torch", "tensorflow", "scikit-learn", "sklearn", "pandas", "numpy", "langchain", "transformers")
        if has_ipynb or any(m in text_blob for m in ai_markers):
            cat = "data_science" if has_ipynb else "ai_ml"
            match_file = next((p for p in ctx.root_files if p.endswith(".ipynb")), ev_file)
            out.append(TechnologyDetection(
                name=cat, category=cat, app_root=ctx.app_root,
                confidence=0.9, status="confirmed",
                evidence=[_ev(ctx, match_file, cat, "Notebook or ML/data-science libraries")],
            ))

        if (
            ("pyproject.toml" in ctx.root_files and "[project.scripts]" in ctx.root_files["pyproject.toml"].lower())
            or any(m in text_blob for m in ("import click", "import typer", "argparse.argumentparser"))
        ):
            out.append(TechnologyDetection(
                name="python-cli", category="cli", app_root=ctx.app_root,
                confidence=0.88, status="confirmed",
                evidence=[_ev(ctx, ev_file, "python-cli", "CLI entry/argument parser detected")],
            ))
        return out


class JavaEcosystemDetector(TechnologyDetector):
    id = "java_ecosystem"
    name = "Java / JVM Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        out: list[TechnologyDetection] = []
        names = ctx.names_lower()
        has_pom = "pom.xml" in names
        has_gradle = "build.gradle" in names or "build.gradle.kts" in names or "settings.gradle" in names or "settings.gradle.kts" in names
        if not (has_pom or has_gradle):
            return out

        if has_pom:
            pom_content = ctx.root_files.get("pom.xml", "")
            try:
                ET.fromstring(pom_content)
            except ET.ParseError as exc:
                ctx.malformed_items.append(UnsupportedComponent(
                    component="pom.xml",
                    reason=f"Malformed XML in pom.xml: {exc}",
                    status="malformed",
                    files=[ctx._full_path("pom.xml")],
                ))
            out.append(TechnologyDetection(name="java", category="language", app_root=ctx.app_root, confidence=0.98, status="confirmed", evidence=[_ev(ctx, "pom.xml", "java", "Maven pom.xml")]))
            out.append(TechnologyDetection(name="maven", category="build_system", app_root=ctx.app_root, confidence=0.98, status="confirmed", evidence=[_ev(ctx, "pom.xml", "maven", "Maven pom.xml")]))
            out.append(TechnologyDetection(name="maven", category="package_manager", app_root=ctx.app_root, confidence=0.98, status="confirmed", evidence=[_ev(ctx, "pom.xml", "maven", "Maven pom.xml")]))
            if "spring-boot" in pom_content.lower() or any("@SpringBootApplication" in c for c in ctx.root_files.values()):
                out.append(TechnologyDetection(name="spring-boot", category="backend_framework", app_root=ctx.app_root, confidence=0.97, status="confirmed", evidence=[_ev(ctx, "pom.xml", "spring-boot", "Spring Boot dependency/annotation")]))

        if has_gradle:
            g_file = next(p for p in ctx.root_files if Path(p).name.lower() in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"))
            g_content = ctx.root_files[g_file]
            if "com.android.application" in g_content or "android {" in g_content:
                out.append(TechnologyDetection(name="android", category="mobile_framework", app_root=ctx.app_root, confidence=0.95, status="confirmed", evidence=[_ev(ctx, g_file, "android", "Android Gradle plugin")]))
            else:
                out.append(TechnologyDetection(name="java", category="language", app_root=ctx.app_root, confidence=0.92, status="confirmed", evidence=[_ev(ctx, g_file, "java", "Gradle build file")]))
            out.append(TechnologyDetection(name="gradle", category="build_system", app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, g_file, "gradle", f"Gradle file {g_file}")]))
            out.append(TechnologyDetection(name="gradle", category="package_manager", app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, g_file, "gradle", f"Gradle file {g_file}")]))
            if "spring-boot" in g_content.lower() or "springframework.boot" in g_content.lower():
                out.append(TechnologyDetection(name="spring-boot", category="backend_framework", app_root=ctx.app_root, confidence=0.95, status="confirmed", evidence=[_ev(ctx, g_file, "spring-boot", "Spring Boot Gradle plugin")]))
        return out


class GoEcosystemDetector(TechnologyDetector):
    id = "go_ecosystem"
    name = "Go Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        if "go.mod" not in ctx.root_files and not any(p.endswith(".go") for p in ctx.root_files):
            return []
        out: list[TechnologyDetection] = []
        ev_file = "go.mod" if "go.mod" in ctx.root_files else next(p for p in ctx.root_files if p.endswith(".go"))
        ver = None
        if "go.mod" in ctx.root_files:
            m = re.search(r"^\s*go\s+(\d+\.\d+(?:\.\d+)?)", ctx.root_files["go.mod"], re.MULTILINE)
            if m:
                ver = m.group(1)
        out.append(TechnologyDetection(name="go", category="language", version=ver, app_root=ctx.app_root, confidence=0.97, status="confirmed", evidence=[_ev(ctx, ev_file, "go", "go.mod or .go sources")]))
        out.append(TechnologyDetection(name="go-modules", category="build_system", app_root=ctx.app_root, confidence=0.95, status="confirmed", evidence=[_ev(ctx, ev_file, "go-modules", "Go modules")]))
        blob = "\n".join(ctx.root_files.values())
        for fw, marker in [("gin", "gin-gonic/gin"), ("echo", "labstack/echo"), ("fiber", "gofiber/fiber")]:
            if marker in blob:
                out.append(TechnologyDetection(name=fw, category="backend_framework", app_root=ctx.app_root, confidence=0.95, status="confirmed", evidence=[_ev(ctx, ev_file, fw, f"{marker} dependency")]))
        return out


class RustEcosystemDetector(TechnologyDetector):
    id = "rust_ecosystem"
    name = "Rust Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        if "Cargo.toml" not in ctx.root_files and not any(p.endswith(".rs") for p in ctx.root_files):
            return []
        ev_file = "Cargo.toml" if "Cargo.toml" in ctx.root_files else next(p for p in ctx.root_files if p.endswith(".rs"))
        out = [
            TechnologyDetection(name="rust", category="language", app_root=ctx.app_root, confidence=0.97, status="confirmed", evidence=[_ev(ctx, ev_file, "rust", "Cargo.toml or .rs sources")]),
            TechnologyDetection(name="cargo", category="build_system", app_root=ctx.app_root, confidence=0.97, status="confirmed", evidence=[_ev(ctx, ev_file, "cargo", "Cargo build system")]),
            TechnologyDetection(name="cargo", category="package_manager", app_root=ctx.app_root, confidence=0.97, status="confirmed", evidence=[_ev(ctx, ev_file, "cargo", "Cargo package manager")]),
        ]
        blob = "\n".join(ctx.root_files.values()).lower()
        for fw in ("actix-web", "axum", "rocket"):
            if fw in blob:
                out.append(TechnologyDetection(name=fw, category="backend_framework", app_root=ctx.app_root, confidence=0.92, status="confirmed", evidence=[_ev(ctx, ev_file, fw, f"{fw} dependency")]))
        return out


class PhpEcosystemDetector(TechnologyDetector):
    id = "php_ecosystem"
    name = "PHP / Composer Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        if "composer.json" not in ctx.root_files and not any(p.endswith(".php") for p in ctx.root_files):
            return []
        ev_file = "composer.json" if "composer.json" in ctx.root_files else next(p for p in ctx.root_files if p.endswith(".php"))
        out = [
            TechnologyDetection(name="php", category="language", app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, ev_file, "php", "composer.json or .php sources")]),
            TechnologyDetection(name="composer", category="package_manager", app_root=ctx.app_root, confidence=0.95, status="confirmed", evidence=[_ev(ctx, ev_file, "composer", "Composer")]),
        ]
        pkg = ctx.get_json("composer.json") if "composer.json" in ctx.root_files else None
        req = {**(pkg.get("require") or {})} if pkg else {}
        if "laravel/framework" in req or "artisan" in ctx.names_lower():
            out.append(TechnologyDetection(name="laravel", category="backend_framework", app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, "artisan" if "artisan" in ctx.names_lower() else "composer.json", "laravel", "Laravel framework / artisan")]))
        return out


class RubyEcosystemDetector(TechnologyDetector):
    id = "ruby_ecosystem"
    name = "Ruby / Bundler Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        if "Gemfile" not in ctx.root_files and not any(p.endswith(".rb") for p in ctx.root_files):
            return []
        ev_file = "Gemfile" if "Gemfile" in ctx.root_files else next(p for p in ctx.root_files if p.endswith(".rb"))
        out = [
            TechnologyDetection(name="ruby", category="language", app_root=ctx.app_root, confidence=0.94, status="confirmed", evidence=[_ev(ctx, ev_file, "ruby", "Gemfile or .rb sources")]),
            TechnologyDetection(name="bundler", category="package_manager", app_root=ctx.app_root, confidence=0.94, status="confirmed", evidence=[_ev(ctx, ev_file, "bundler", "Gemfile / Bundler")]),
        ]
        if "Gemfile" in ctx.root_files and "rails" in ctx.root_files["Gemfile"].lower():
            out.append(TechnologyDetection(name="rails", category="backend_framework", app_root=ctx.app_root, confidence=0.92, status="confirmed", evidence=[_ev(ctx, "Gemfile", "rails", "rails gem in Gemfile")]))
        return out


class DotNetEcosystemDetector(TechnologyDetector):
    id = "dotnet_ecosystem"
    name = ".NET / C# Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        proj_files = [p for p in ctx.root_files if p.lower().endswith((".csproj", ".sln"))]
        if not proj_files and not any(p.endswith(".cs") for p in ctx.root_files):
            return []
        ev_file = proj_files[0] if proj_files else next(p for p in ctx.root_files if p.endswith(".cs"))
        ver = None
        for pf in proj_files:
            if pf.lower().endswith(".csproj"):
                m = re.search(r"<TargetFramework>\s*([^<\s]+)\s*</TargetFramework>", ctx.root_files[pf])
                if m:
                    ver = m.group(1)
                    break
        out = [
            TechnologyDetection(name="csharp", category="language", app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, ev_file, "csharp", ".csproj/.sln or .cs sources")]),
            TechnologyDetection(name="dotnet", category="runtime", version=ver, app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, ev_file, "dotnet", ".NET project manifest")]),
            TechnologyDetection(name="dotnet", category="build_system", app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, ev_file, "dotnet", ".NET SDK build")]),
            TechnologyDetection(name="nuget", category="package_manager", app_root=ctx.app_root, confidence=0.9, status="inferred", evidence=[_ev(ctx, ev_file, "nuget", ".NET NuGet ecosystem", kind="inferred")]),
        ]
        blob = "\n".join(ctx.root_files.get(pf, "") for pf in proj_files)
        if "Microsoft.NET.Sdk.Web" in blob or "Microsoft.AspNetCore" in blob:
            out.append(TechnologyDetection(name="aspnetcore", category="backend_framework", app_root=ctx.app_root, confidence=0.95, status="confirmed", evidence=[_ev(ctx, ev_file, "aspnetcore", "Microsoft.NET.Sdk.Web / AspNetCore")]))
        return out


class FlutterEcosystemDetector(TechnologyDetector):
    id = "flutter_ecosystem"
    name = "Flutter / Dart Ecosystem"
    category = "mobile_framework"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        if "pubspec.yaml" not in ctx.root_files and not any(p.endswith(".dart") for p in ctx.root_files):
            return []
        ev_file = "pubspec.yaml" if "pubspec.yaml" in ctx.root_files else next(p for p in ctx.root_files if p.endswith(".dart"))
        pub = ctx.get_yaml("pubspec.yaml") if "pubspec.yaml" in ctx.root_files else None
        ver = None
        if pub and isinstance(pub.get("environment"), dict) and pub["environment"].get("sdk"):
            ver = str(pub["environment"]["sdk"])
        out = [
            TechnologyDetection(name="dart", category="language", version=ver, app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, ev_file, "dart", "pubspec.yaml or .dart sources")]),
            TechnologyDetection(name="pub", category="package_manager", app_root=ctx.app_root, confidence=0.96, status="confirmed", evidence=[_ev(ctx, ev_file, "pub", "Dart pub")]),
        ]
        if (pub and "flutter" in (pub.get("dependencies") or {})) or (ev_file == "pubspec.yaml" and "flutter" in ctx.root_files["pubspec.yaml"].lower()):
            out.append(TechnologyDetection(name="flutter", category="mobile_framework", app_root=ctx.app_root, confidence=0.97, status="confirmed", evidence=[_ev(ctx, "pubspec.yaml", "flutter", "Flutter SDK dependency")]))
        return out


class ContainerEcosystemDetector(TechnologyDetector):
    id = "container_ecosystem"
    name = "Docker & Compose"
    category = "container"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        out: list[TechnologyDetection] = []
        names = ctx.names_lower()
        if "dockerfile" in names:
            df = next(p for p in ctx.root_files if Path(p).name.lower() == "dockerfile")
            out.append(TechnologyDetection(name="docker", category="container", app_root=ctx.app_root, confidence=0.98, status="confirmed", evidence=[_ev(ctx, df, "docker", "Dockerfile present")]))
        for cname in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            if cname in ctx.root_files:
                ctx.get_yaml(cname)  # validates YAML and records malformed if broken
                out.append(TechnologyDetection(name="docker-compose", category="container", app_root=ctx.app_root, confidence=0.98, status="confirmed", evidence=[_ev(ctx, cname, "docker-compose", f"{cname} present")]))
                break
        return out


class StaticWebDetector(TechnologyDetector):
    id = "static_web"
    name = "Static HTML/CSS/JS"
    category = "frontend_framework"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        names = ctx.names_lower()
        if "index.html" in names and "package.json" not in names and "pom.xml" not in names:
            html_file = next(p for p in ctx.root_files if Path(p).name.lower() == "index.html")
            return [TechnologyDetection(
                name="static-html", category="frontend_framework", app_root=ctx.app_root,
                confidence=0.9, status="confirmed",
                evidence=[_ev(ctx, html_file, "static-html", "Standalone index.html without bundler manifest")],
            )]
        return []


class CCppDetector(TechnologyDetector):
    id = "c_cpp"
    name = "C / C++ Ecosystem"
    category = "language"

    def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
        names = ctx.names_lower()
        out: list[TechnologyDetection] = []
        if "cmakelists.txt" in names:
            cm = next(p for p in ctx.root_files if Path(p).name.lower() == "cmakelists.txt")
            out.append(TechnologyDetection(name="cmake", category="build_system", app_root=ctx.app_root, confidence=0.95, status="confirmed", evidence=[_ev(ctx, cm, "cmake", "CMakeLists.txt")]))
        elif "makefile" in names and not any(m in names for m in ("package.json", "pom.xml", "go.mod", "cargo.toml")):
            mk = next(p for p in ctx.root_files if Path(p).name.lower() == "makefile")
            out.append(TechnologyDetection(name="make", category="build_system", app_root=ctx.app_root, confidence=0.85, status="confirmed", evidence=[_ev(ctx, mk, "make", "Makefile")]))
        if any(p.endswith((".c", ".h", ".cpp", ".hpp")) for p in ctx.root_files):
            lang = "cpp" if any(p.endswith((".cpp", ".hpp")) for p in ctx.root_files) else "c"
            ev_f = next(p for p in ctx.root_files if p.endswith((".c", ".h", ".cpp", ".hpp")))
            out.append(TechnologyDetection(name=lang, category="language", app_root=ctx.app_root, confidence=0.9, status="confirmed", evidence=[_ev(ctx, ev_f, lang, f"{lang.upper()} source files")]))
        return out


DEFAULT_DETECTOR_REGISTRY = DetectorRegistry()
for _det_cls in (
    NodeEcosystemDetector,
    PythonEcosystemDetector,
    JavaEcosystemDetector,
    GoEcosystemDetector,
    RustEcosystemDetector,
    PhpEcosystemDetector,
    RubyEcosystemDetector,
    DotNetEcosystemDetector,
    FlutterEcosystemDetector,
    ContainerEcosystemDetector,
    StaticWebDetector,
    CCppDetector,
):
    DEFAULT_DETECTOR_REGISTRY.register(_det_cls())
