"""Extensible per-language execution adapters for ASCEN AI Chat.

Each adapter owns its complete runtime configuration:
- Language identifier, display label, and aliases.
- Pinned Docker runtime image (linked to RUNTIME_REGISTRY).
- Source file extensions and safe filename normalization.
- Compilation command (when required) and execution command.
- Version probe command.
- Interactive stdin detection patterns.
- Resource & timeout profile.
- Supported execution modes.

Adding a new language requires only registering a LanguageRuntimeAdapter
instance via `language_adapter_registry.register(...)` — zero changes to
the core execution engine or Docker runner.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from app.sandbox.runtime_registry import RUNTIME_REGISTRY, RuntimeSpec

# Ephemeral isolated SQLite harness executed strictly inside python:3.12-slim Docker container.
# Never accesses host databases, files, or network.
_SQL_RUNNER_SCRIPT = r'''
import json
import sqlite3
import sys
from pathlib import Path

sql_file = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("query.sql")
script = sql_file.read_text(encoding="utf-8", errors="replace")
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
cur = conn.cursor()

def split_statements(sql_text: str) -> list[str]:
    stmts = []
    buf = []
    for line in sql_text.splitlines(keepends=True):
        buf.append(line)
        joined = "".join(buf)
        if sqlite3.complete_statement(joined):
            clean = joined.strip()
            if clean:
                stmts.append(clean)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts

def render_table(cols: list[str], rows: list[tuple]) -> str:
    str_rows = [[("NULL" if v is None else str(v)) for v in r] for r in rows]
    widths = [len(c) for c in cols]
    for r in str_rows:
        for i, cell in enumerate(r):
            if len(cell) > widths[i]:
                widths[i] = min(len(cell), 64)
    def fmt_row(vals):
        return " | ".join(
            (v[:61] + "..." if len(v) > 64 else v).ljust(widths[i])
            for i, v in enumerate(vals)
        )
    header = fmt_row(cols)
    sep = "-+-".join("-" * w for w in widths)
    body = [fmt_row(r) for r in str_rows]
    return "\n".join([header, sep, *body])

try:
    statements = split_statements(script)
    if not statements:
        print("(no SQL statements executed)")
        sys.exit(0)
    output_blocks = []
    for idx, stmt in enumerate(statements, start=1):
        cur.execute(stmt)
        if cur.description:
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
            if rows:
                output_blocks.append(render_table(cols, [tuple(r) for r in rows]))
            else:
                output_blocks.append(f"({', '.join(cols)}) — 0 rows")
        else:
            rc = cur.rowcount
            verb = stmt.split(None, 1)[0].upper() if stmt.split() else "OK"
            if verb in ("INSERT", "UPDATE", "DELETE") and rc >= 0:
                output_blocks.append(f"{verb} OK ({rc} row(s) affected)")
    conn.commit()
    print("\n\n".join(output_blocks))
except sqlite3.Error as exc:
    print(f"SQL Error: {exc}", file=sys.stderr)
    sys.exit(1)
finally:
    conn.close()
'''

# Safe Java public class extractor (handles comments loosely enough for snippet filenames)
_JAVA_PUBLIC_CLASS_RE = re.compile(
    r"^\s*(?:public\s+)?(?:final\s+|abstract\s+)?(?:class|interface|enum|record)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)
_JAVA_PUBLIC_ONLY_RE = re.compile(
    r"^\s*public\s+(?:final\s+|abstract\s+)?(?:class|interface|enum|record)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)
_JAVA_MAIN_RE = re.compile(r"public\s+static\s+void\s+main\s*\(", re.MULTILINE)
_JAVA_PACKAGE_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", re.MULTILINE)


@dataclass(frozen=True)
class PreparedSource:
    files: dict[str, str]
    entry_file: str
    entry_symbol: str = ""  # e.g. Java main class name (with optional package)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResourceProfile:
    cpu_limit: str = "1.0"
    memory_limit: str = "256m"
    pids_limit: int = 64
    tmpfs_size: str = "64m"
    compile_timeout_seconds: int = 25
    run_timeout_seconds: int = 10
    max_output_bytes: int = 65536


@dataclass(frozen=True)
class LanguageRuntimeAdapter:
    id: str
    label: str
    runtime_id: str
    aliases: tuple[str, ...]
    extensions: tuple[str, ...]
    default_filename: str
    requires_compile: bool
    run_command_fn: Callable[[PreparedSource], list[str]]
    compile_command_fn: Optional[Callable[[PreparedSource], Optional[list[str]]]] = None
    version_command: Optional[list[str]] = None
    entrypoint: Optional[str] = None
    stdin_patterns: tuple[re.Pattern[str], ...] = ()
    supported_modes: tuple[str, ...] = ("single_file", "multi_file", "stdin", "test_cases")
    writable_mount: bool = False
    resource_profile: ResourceProfile = field(default_factory=ResourceProfile)
    prepare_fn: Optional[Callable[[dict[str, str], Optional[str]], PreparedSource]] = None
    notes: str = ""

    @property
    def runtime_spec(self) -> RuntimeSpec:
        return RUNTIME_REGISTRY[self.runtime_id]

    @property
    def image(self) -> Optional[str]:
        return self.runtime_spec.image

    @property
    def cache_env(self) -> dict[str, str]:
        return dict(self.runtime_spec.cache_env)

    def prepare_sources(
        self,
        raw_files: dict[str, str],
        entry_override: Optional[str] = None,
    ) -> PreparedSource:
        if self.prepare_fn is not None:
            return self.prepare_fn(raw_files, entry_override)
        entry = entry_override if (entry_override and entry_override in raw_files) else next(iter(raw_files.keys()))
        return PreparedSource(files=dict(raw_files), entry_file=entry)

    def build_compile_command(self, prepared: PreparedSource) -> Optional[list[str]]:
        if not self.requires_compile or self.compile_command_fn is None:
            return None
        return self.compile_command_fn(prepared)

    def build_run_command(self, prepared: PreparedSource) -> list[str]:
        return self.run_command_fn(prepared)

    def detects_stdin_usage(self, files: dict[str, str]) -> bool:
        if not self.stdin_patterns:
            return False
        combined = "\n".join(files.values())
        return any(pat.search(combined) for pat in self.stdin_patterns)

    def to_dict(
        self,
        local_images: Optional[set[str]] = None,
        *,
        docker_available: bool = False,
        cached_version: Optional[str] = None,
    ) -> dict[str, Any]:
        img = self.image
        if not img:
            availability = "no_image"
            image_status = "no_pinned_image"
        elif not docker_available:
            availability = "docker_unavailable"
            image_status = "unknown"
        elif local_images is None:
            availability = "unknown"
            image_status = "unknown"
        elif img in local_images:
            availability = "available"
            image_status = "present"
        else:
            availability = "blocked_missing_image"
            image_status = "missing"
        return {
            "id": self.id,
            "label": self.label,
            "runtime_id": self.runtime_id,
            "aliases": list(self.aliases),
            "image": img,
            "image_status": image_status,
            "availability": availability,
            "version": cached_version,
            "extensions": list(self.extensions),
            "default_filename": self.default_filename,
            "requires_compile": self.requires_compile,
            "supported_modes": list(self.supported_modes),
            "supports_stdin": "stdin" in self.supported_modes,
            "supports_multi_file": "multi_file" in self.supported_modes,
            "resource_profile": {
                "cpu_limit": self.resource_profile.cpu_limit,
                "memory_limit": self.resource_profile.memory_limit,
                "pids_limit": self.resource_profile.pids_limit,
                "compile_timeout_seconds": self.resource_profile.compile_timeout_seconds,
                "run_timeout_seconds": self.resource_profile.run_timeout_seconds,
            },
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# Language-specific source preparation helpers
# ---------------------------------------------------------------------------

def _prepare_java(raw_files: dict[str, str], entry_override: Optional[str]) -> PreparedSource:
    """Normalizes Java filenames to match public class names and locates the main class."""
    prepared: dict[str, str] = {}
    main_class = ""
    entry_file = ""

    for path, content in raw_files.items():
        pub_m = _JAVA_PUBLIC_ONLY_RE.search(content)
        target_path = path
        if pub_m:
            cls_name = pub_m.group(1)
            parent = str(Path(path).parent).replace("\\", "/")
            new_name = f"{cls_name}.java"
            target_path = new_name if parent in ("", ".") else f"{parent}/{new_name}"
        elif len(raw_files) == 1 and path == "Main.java":
            any_m = _JAVA_PUBLIC_CLASS_RE.search(content)
            if any_m:
                cls_name = any_m.group(1)
                target_path = f"{cls_name}.java"
        # Preserve package directory layout when declared
        pkg_m = _JAVA_PACKAGE_RE.search(content)
        if pkg_m and "/" not in target_path:
            pkg_dir = pkg_m.group(1).replace(".", "/")
            target_path = f"{pkg_dir}/{target_path}"
        prepared[target_path] = content

        if _JAVA_MAIN_RE.search(content) or (entry_override and path == entry_override):
            cls_m = _JAVA_PUBLIC_ONLY_RE.search(content) or _JAVA_PUBLIC_CLASS_RE.search(content)
            cls_name = cls_m.group(1) if cls_m else Path(target_path).stem
            pkg_prefix = f"{pkg_m.group(1)}." if pkg_m else ""
            if not main_class or (entry_override and path == entry_override):
                main_class = f"{pkg_prefix}{cls_name}"
                entry_file = target_path

    if not entry_file:
        entry_file = next(iter(prepared.keys()))
        content0 = prepared[entry_file]
        pkg_m = _JAVA_PACKAGE_RE.search(content0)
        cls_m = _JAVA_PUBLIC_ONLY_RE.search(content0) or _JAVA_PUBLIC_CLASS_RE.search(content0)
        cls_name = cls_m.group(1) if cls_m else Path(entry_file).stem
        main_class = f"{pkg_m.group(1)}.{cls_name}" if pkg_m else cls_name

    return PreparedSource(files=prepared, entry_file=entry_file, entry_symbol=main_class)


def _prepare_sql(raw_files: dict[str, str], entry_override: Optional[str]) -> PreparedSource:
    """Bundles SQL source with the isolated in-memory SQLite3 runner harness."""
    prepared = dict(raw_files)
    entry = entry_override if (entry_override and entry_override in prepared) else next(iter(prepared.keys()))
    prepared["__ascen_sql_runner__.py"] = _SQL_RUNNER_SCRIPT
    return PreparedSource(files=prepared, entry_file=entry, metadata={"runner": "__ascen_sql_runner__.py"})


def _prepare_rust(raw_files: dict[str, str], entry_override: Optional[str]) -> PreparedSource:
    """Supports both standalone rustc (.rs) and Cargo projects (Cargo.toml)."""
    has_cargo = any(Path(p).name.lower() == "cargo.toml" for p in raw_files)
    entry = entry_override if (entry_override and entry_override in raw_files) else (
        next((p for p in raw_files if Path(p).name == "main.rs"), next(iter(raw_files.keys())))
    )
    return PreparedSource(files=dict(raw_files), entry_file=entry, metadata={"is_cargo": has_cargo})


def _prepare_c_or_cpp(raw_files: dict[str, str], entry_override: Optional[str], exts: tuple[str, ...]) -> PreparedSource:
    entry = entry_override if (entry_override and entry_override in raw_files) else (
        next((p for p in raw_files if Path(p).suffix.lower() in exts and "main(" in raw_files[p].replace(" ", "")), None)
        or next((p for p in raw_files if Path(p).suffix.lower() in exts), next(iter(raw_files.keys())))
    )
    sources = sorted(p for p in raw_files if Path(p).suffix.lower() in exts)
    return PreparedSource(files=dict(raw_files), entry_file=entry, metadata={"sources": sources})


def _prepare_csharp(raw_files: dict[str, str], entry_override: Optional[str]) -> PreparedSource:
    """Prepares standalone C# sources for offline Roslyn compilation under --ipc none."""
    prepared = dict(raw_files)
    prepared.setdefault(
        "AscenApp.runtimeconfig.json",
        '{\n'
        '  "runtimeOptions": {\n'
        '    "tfm": "net8.0",\n'
        '    "framework": { "name": "Microsoft.NETCore.App", "version": "8.0.0" },\n'
        '    "rollForward": "LatestMinor"\n'
        '  }\n'
        '}\n',
    )
    if not any("using System;" in c for c in prepared.values()):
        prepared["__ascen_usings.cs"] = (
            "global using System;\n"
            "global using System.Collections.Generic;\n"
            "global using System.IO;\n"
            "global using System.Linq;\n"
            "global using System.Text;\n"
        )
    sources = sorted(p for p in prepared if p.lower().endswith(".cs"))
    entry = entry_override if (entry_override and entry_override in prepared) else next(iter(sources))
    return PreparedSource(files=prepared, entry_file=entry, metadata={"sources": sources})


def _csharp_compile_cmd(ps: PreparedSource) -> list[str]:
    sources = " ".join(shlex.quote(f) for f in (ps.metadata.get("sources") or [ps.entry_file]))
    # Compile directly with bundled Roslyn csc.dll so --ipc none / --read-only / --network none work cleanly
    # without NuGet's named-mutex initialization.
    script = (
        "CSC=$(ls -d /usr/share/dotnet/sdk/*/Roslyn/bincore/csc.dll | sort -V | tail -n 1); "
        "REF=$(ls -d /usr/share/dotnet/packs/Microsoft.NETCore.App.Ref/*/ref/net8.0 | sort -V | tail -n 1); "
        "REFS=$(for d in \"$REF\"/*.dll; do printf -- '-r:%s ' \"$d\"; done); "
        f"dotnet \"$CSC\" -nologo -langversion:latest -target:exe -out:AscenApp.dll $REFS {sources}"
    )
    return ["sh", "-c", script]


def _prepare_kotlin(raw_files: dict[str, str], entry_override: Optional[str]) -> PreparedSource:
    entry = entry_override if (entry_override and entry_override in raw_files) else next(iter(raw_files.keys()))
    sources = sorted(p for p in raw_files if p.lower().endswith(".kt"))
    return PreparedSource(files=dict(raw_files), entry_file=entry, metadata={"sources": sources})


# ---------------------------------------------------------------------------
# Command builders (strictly owned by each adapter)
# ---------------------------------------------------------------------------

def _java_compile_cmd(ps: PreparedSource) -> list[str]:
    java_files = sorted(p for p in ps.files if p.endswith(".java"))
    quoted = " ".join(shlex.quote(f) for f in java_files)
    return ["-c", f"mkdir -p .ascen_classes && javac -d .ascen_classes {quoted}"]


def _java_run_cmd(ps: PreparedSource) -> list[str]:
    cls = shlex.quote(ps.entry_symbol or Path(ps.entry_file).stem)
    return ["-c", f"java -cp .ascen_classes {cls}"]


def _c_compile_cmd(ps: PreparedSource) -> list[str]:
    sources = ps.metadata.get("sources") or [ps.entry_file]
    quoted = " ".join(shlex.quote(f) for f in sources)
    return ["sh", "-c", f"gcc -O1 -std=c17 {quoted} -o ./ascen_bin -lm"]


def _cpp_compile_cmd(ps: PreparedSource) -> list[str]:
    sources = ps.metadata.get("sources") or [ps.entry_file]
    quoted = " ".join(shlex.quote(f) for f in sources)
    return ["sh", "-c", f"g++ -O1 -std=c++20 {quoted} -o ./ascen_bin -lm"]


def _rust_compile_cmd(ps: PreparedSource) -> list[str]:
    if ps.metadata.get("is_cargo"):
        return ["cargo", "build", "--offline", "--quiet"]
    return ["rustc", "-O", ps.entry_file, "-o", "./ascen_bin"]


def _rust_run_cmd(ps: PreparedSource) -> list[str]:
    if ps.metadata.get("is_cargo"):
        return ["cargo", "run", "--offline", "--quiet"]
    return ["./ascen_bin"]


def _kotlin_compile_cmd(ps: PreparedSource) -> list[str]:
    sources = ps.metadata.get("sources") or [ps.entry_file]
    quoted = " ".join(shlex.quote(f) for f in sources)
    return ["sh", "-c", f"kotlinc {quoted} -include-runtime -d ascen_app.jar"]


# ---------------------------------------------------------------------------
# Extensible Registry
# ---------------------------------------------------------------------------

class LanguageAdapterRegistry:
    """Extensible registry mapping language IDs, aliases, and extensions to adapters."""

    def __init__(self) -> None:
        self._adapters: dict[str, LanguageRuntimeAdapter] = {}
        self._alias_map: dict[str, str] = {}
        self._ext_map: dict[str, str] = {}

    def register(self, adapter: LanguageRuntimeAdapter) -> None:
        key = adapter.id.strip().lower()
        self._adapters[key] = adapter
        self._alias_map[key] = key
        for alias in adapter.aliases:
            self._alias_map[alias.strip().lower()] = key
        for ext in adapter.extensions:
            clean_ext = ext.strip().lower()
            if not clean_ext.startswith("."):
                clean_ext = f".{clean_ext}"
            self._ext_map[clean_ext] = key

    def resolve(self, identifier: Optional[str]) -> Optional[LanguageRuntimeAdapter]:
        if not identifier:
            return None
        key = identifier.strip().lower()
        canonical = self._alias_map.get(key)
        return self._adapters.get(canonical) if canonical else None

    def resolve_by_extension(self, filename: str) -> Optional[LanguageRuntimeAdapter]:
        ext = Path(filename or "").suffix.lower()
        if not ext:
            return None
        canonical = self._ext_map.get(ext)
        return self._adapters.get(canonical) if canonical else None

    def get(self, language_id: str) -> LanguageRuntimeAdapter:
        adapter = self.resolve(language_id)
        if not adapter:
            supported = ", ".join(sorted(self._adapters.keys()))
            raise ValueError(f"Unsupported language '{language_id}'. Registered: {supported}")
        return adapter

    def all_adapters(self) -> list[LanguageRuntimeAdapter]:
        return list(self._adapters.values())

    def list_languages(
        self,
        local_images: Optional[set[str]] = None,
        *,
        docker_available: bool = False,
        cached_versions: Optional[dict[str, str]] = None,
    ) -> list[dict[str, Any]]:
        versions = cached_versions or {}
        return [
            ad.to_dict(
                local_images,
                docker_available=docker_available,
                cached_version=versions.get(ad.id),
            )
            for ad in self._adapters.values()
        ]


def _build_default_registry() -> LanguageAdapterRegistry:
    reg = LanguageAdapterRegistry()

    # 1. Python
    reg.register(LanguageRuntimeAdapter(
        id="python",
        label="Python",
        runtime_id="python",
        aliases=("python", "python3", "py", "py3"),
        extensions=(".py",),
        default_filename="main.py",
        requires_compile=False,
        run_command_fn=lambda ps: ["python", ps.entry_file],
        version_command=["python", "--version"],
        stdin_patterns=(
            re.compile(r"\binput\s*\("),
            re.compile(r"\bsys\.stdin\b"),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="256m", pids_limit=64, tmpfs_size="64m", run_timeout_seconds=10),
    ))

    # 2. Java
    reg.register(LanguageRuntimeAdapter(
        id="java",
        label="Java",
        runtime_id="java",
        aliases=("java", "java17", "jdk", "javac"),
        extensions=(".java",),
        default_filename="Main.java",
        requires_compile=True,
        compile_command_fn=_java_compile_cmd,
        run_command_fn=_java_run_cmd,
        version_command=["-c", "javac -version 2>&1"],
        entrypoint="sh",
        stdin_patterns=(
            re.compile(r"\bnew\s+Scanner\s*\(\s*System\.in\s*\)"),
            re.compile(r"\bSystem\.in\b"),
            re.compile(r"\bBufferedReader\b.*InputStreamReader\s*\(\s*System\.in\s*\)", re.DOTALL),
            re.compile(r"\bSystem\.console\s*\("),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(
            memory_limit="512m", pids_limit=96, tmpfs_size="128m",
            compile_timeout_seconds=30, run_timeout_seconds=15,
        ),
        prepare_fn=_prepare_java,
        notes="Uses maven:3.9-eclipse-temurin-17 with --entrypoint sh to eliminate /root/.m2 permission warnings.",
    ))

    # 3. C
    reg.register(LanguageRuntimeAdapter(
        id="c",
        label="C",
        runtime_id="c_cpp",
        aliases=("c", "c11", "c17", "gcc"),
        extensions=(".c",),
        default_filename="main.c",
        requires_compile=True,
        compile_command_fn=_c_compile_cmd,
        run_command_fn=lambda ps: ["./ascen_bin"],
        version_command=["gcc", "--version"],
        stdin_patterns=(
            re.compile(r"\bscanf\s*\("),
            re.compile(r"\bfgets\s*\(.*stdin"),
            re.compile(r"\bgetchar\s*\("),
            re.compile(r"\bgetline\s*\("),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(memory_limit="256m", pids_limit=64, tmpfs_size="64m", compile_timeout_seconds=25, run_timeout_seconds=10),
        prepare_fn=lambda files, entry: _prepare_c_or_cpp(files, entry, (".c",)),
    ))

    # 4. C++
    reg.register(LanguageRuntimeAdapter(
        id="cpp",
        label="C++",
        runtime_id="c_cpp",
        aliases=("cpp", "c++", "cc", "cxx", "g++"),
        extensions=(".cpp", ".cc", ".cxx"),
        default_filename="main.cpp",
        requires_compile=True,
        compile_command_fn=_cpp_compile_cmd,
        run_command_fn=lambda ps: ["./ascen_bin"],
        version_command=["g++", "--version"],
        stdin_patterns=(
            re.compile(r"\b(?:std::)?cin\s*>>"),
            re.compile(r"\b(?:std::)?getline\s*\(\s*(?:std::)?cin"),
            re.compile(r"\bscanf\s*\("),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(memory_limit="384m", pids_limit=64, tmpfs_size="128m", compile_timeout_seconds=30, run_timeout_seconds=10),
        prepare_fn=lambda files, entry: _prepare_c_or_cpp(files, entry, (".cpp", ".cc", ".cxx")),
    ))

    # 5. JavaScript
    reg.register(LanguageRuntimeAdapter(
        id="javascript",
        label="JavaScript",
        runtime_id="javascript",
        aliases=("javascript", "js", "node", "nodejs", "mjs", "cjs"),
        extensions=(".js", ".mjs", ".cjs"),
        default_filename="main.js",
        requires_compile=False,
        run_command_fn=lambda ps: ["node", ps.entry_file],
        version_command=["node", "--version"],
        stdin_patterns=(
            re.compile(r"\bprocess\.stdin\b"),
            re.compile(r"\breadline\b"),
            re.compile(r"readFileSync\s*\(\s*0\b"),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="256m", pids_limit=64, tmpfs_size="64m", run_timeout_seconds=10),
    ))

    # 6. TypeScript
    reg.register(LanguageRuntimeAdapter(
        id="typescript",
        label="TypeScript",
        runtime_id="typescript",
        aliases=("typescript", "ts", "mts"),
        extensions=(".ts", ".mts"),
        default_filename="main.ts",
        requires_compile=False,
        run_command_fn=lambda ps: ["node", "--experimental-strip-types", ps.entry_file],
        version_command=["node", "--version"],
        stdin_patterns=(
            re.compile(r"\bprocess\.stdin\b"),
            re.compile(r"\breadline\b"),
            re.compile(r"readFileSync\s*\(\s*0\b"),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="256m", pids_limit=64, tmpfs_size="64m", run_timeout_seconds=10),
        notes="Requires node:22-alpine (native TS type stripping with --network none).",
    ))

    # 7. C#
    reg.register(LanguageRuntimeAdapter(
        id="csharp",
        label="C#",
        runtime_id="dotnet",
        aliases=("csharp", "c#", "cs", "dotnet", "net"),
        extensions=(".cs",),
        default_filename="Program.cs",
        requires_compile=True,
        compile_command_fn=_csharp_compile_cmd,
        run_command_fn=lambda ps: ["dotnet", "./AscenApp.dll"],
        version_command=["dotnet", "--version"],
        stdin_patterns=(
            re.compile(r"\bConsole\.Read(?:Line|Key)?\s*\("),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(memory_limit="768m", pids_limit=96, tmpfs_size="256m", compile_timeout_seconds=45, run_timeout_seconds=15),
        prepare_fn=_prepare_csharp,
        notes="Uses bundled Roslyn csc.dll inside mcr.microsoft.com/dotnet/sdk:8.0 with --ipc none, --read-only, and --network none.",
    ))

    # 8. Go
    reg.register(LanguageRuntimeAdapter(
        id="go",
        label="Go",
        runtime_id="go",
        aliases=("go", "golang"),
        extensions=(".go",),
        default_filename="main.go",
        requires_compile=True,
        compile_command_fn=lambda ps: ["go", "build", "-o", "./ascen_bin", *(sorted(p for p in ps.files if p.endswith(".go")) or [ps.entry_file])],
        run_command_fn=lambda ps: ["./ascen_bin"],
        version_command=["go", "version"],
        stdin_patterns=(
            re.compile(r"\bfmt\.Scan(?:f|ln)?\s*\("),
            re.compile(r"\bos\.Stdin\b"),
            re.compile(r"\bbufio\.New(?:Reader|Scanner)\s*\(\s*os\.Stdin"),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(memory_limit="384m", pids_limit=96, tmpfs_size="256m", compile_timeout_seconds=30, run_timeout_seconds=10),
    ))

    # 9. Rust
    reg.register(LanguageRuntimeAdapter(
        id="rust",
        label="Rust",
        runtime_id="rust",
        aliases=("rust", "rs", "rustc", "cargo"),
        extensions=(".rs",),
        default_filename="main.rs",
        requires_compile=True,
        compile_command_fn=_rust_compile_cmd,
        run_command_fn=_rust_run_cmd,
        version_command=["rustc", "--version"],
        stdin_patterns=(
            re.compile(r"\bio::stdin\s*\("),
            re.compile(r"\bstdin\s*\(\s*\)\s*\.read_line"),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(memory_limit="768m", pids_limit=96, tmpfs_size="256m", compile_timeout_seconds=45, run_timeout_seconds=10),
        prepare_fn=_prepare_rust,
    ))

    # 10. PHP
    reg.register(LanguageRuntimeAdapter(
        id="php",
        label="PHP",
        runtime_id="php",
        aliases=("php", "php8"),
        extensions=(".php",),
        default_filename="main.php",
        requires_compile=False,
        run_command_fn=lambda ps: ["php", ps.entry_file],
        version_command=["php", "-v"],
        stdin_patterns=(
            re.compile(r"\bSTDIN\b"),
            re.compile(r"\bfgets\s*\(\s*STDIN"),
            re.compile(r"\breadline\s*\("),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="256m", pids_limit=64, tmpfs_size="64m", run_timeout_seconds=10),
    ))

    # 11. Ruby
    reg.register(LanguageRuntimeAdapter(
        id="ruby",
        label="Ruby",
        runtime_id="ruby",
        aliases=("ruby", "rb"),
        extensions=(".rb",),
        default_filename="main.rb",
        requires_compile=False,
        run_command_fn=lambda ps: ["ruby", ps.entry_file],
        version_command=["ruby", "--version"],
        stdin_patterns=(
            re.compile(r"\bgets\b"),
            re.compile(r"\bSTDIN\b"),
            re.compile(r"\$stdin\b"),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="256m", pids_limit=64, tmpfs_size="64m", run_timeout_seconds=10),
    ))

    # 12. Kotlin
    reg.register(LanguageRuntimeAdapter(
        id="kotlin",
        label="Kotlin",
        runtime_id="kotlin",
        aliases=("kotlin", "kt", "kotlinc"),
        extensions=(".kt",),
        default_filename="Main.kt",
        requires_compile=True,
        compile_command_fn=_kotlin_compile_cmd,
        run_command_fn=lambda ps: ["java", "-jar", "ascen_app.jar"],
        version_command=["kotlinc", "-version"],
        stdin_patterns=(
            re.compile(r"\breadln\s*\("),
            re.compile(r"\breadLine\s*\("),
            re.compile(r"\bScanner\s*\(\s*System\.in\s*\)"),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(memory_limit="768m", pids_limit=96, tmpfs_size="256m", compile_timeout_seconds=45, run_timeout_seconds=15),
        prepare_fn=_prepare_kotlin,
    ))

    # 13. Swift
    reg.register(LanguageRuntimeAdapter(
        id="swift",
        label="Swift",
        runtime_id="swift",
        aliases=("swift",),
        extensions=(".swift",),
        default_filename="main.swift",
        requires_compile=True,
        compile_command_fn=lambda ps: ["swiftc", ps.entry_file, "-o", "./ascen_bin"],
        run_command_fn=lambda ps: ["./ascen_bin"],
        version_command=["swift", "--version"],
        stdin_patterns=(
            re.compile(r"\breadLine\s*\("),
        ),
        supported_modes=("single_file", "multi_file", "compile_and_run", "stdin", "test_cases"),
        writable_mount=True,
        resource_profile=ResourceProfile(memory_limit="512m", pids_limit=96, tmpfs_size="128m", compile_timeout_seconds=40, run_timeout_seconds=10),
    ))

    # 14. Dart
    reg.register(LanguageRuntimeAdapter(
        id="dart",
        label="Dart",
        runtime_id="dart",
        aliases=("dart",),
        extensions=(".dart",),
        default_filename="main.dart",
        requires_compile=False,
        run_command_fn=lambda ps: ["dart", "run", ps.entry_file],
        version_command=["dart", "--version"],
        stdin_patterns=(
            re.compile(r"\bstdin\.readLineSync\s*\("),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="384m", pids_limit=64, tmpfs_size="128m", run_timeout_seconds=10),
    ))

    # 15. R
    reg.register(LanguageRuntimeAdapter(
        id="r",
        label="R",
        runtime_id="r",
        aliases=("r", "rscript", "rlang"),
        extensions=(".r", ".R"),
        default_filename="main.R",
        requires_compile=False,
        run_command_fn=lambda ps: ["Rscript", ps.entry_file],
        version_command=["Rscript", "--version"],
        stdin_patterns=(
            re.compile(r"\breadLines\s*\(\s*[\"']stdin[\"']"),
            re.compile(r"\bscan\s*\(\s*file\s*=\s*[\"']stdin[\"']"),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="384m", pids_limit=64, tmpfs_size="128m", run_timeout_seconds=15),
    ))

    # 16. Bash
    reg.register(LanguageRuntimeAdapter(
        id="bash",
        label="Bash",
        runtime_id="bash",
        aliases=("bash", "sh", "shell", "zsh"),
        extensions=(".sh", ".bash"),
        default_filename="main.sh",
        requires_compile=False,
        run_command_fn=lambda ps: ["bash", ps.entry_file],
        version_command=["bash", "--version"],
        stdin_patterns=(
            re.compile(r"(?:^|[;\s])read\s+(?:-[a-zA-Z]+\s+)*[A-Za-z_]"),
        ),
        supported_modes=("single_file", "multi_file", "stdin", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="128m", pids_limit=32, tmpfs_size="64m", run_timeout_seconds=10),
        notes="Runs inside isolated python:3.12-slim container with GNU Bash 5.2 and --network none.",
    ))

    # 17. SQL (isolated ephemeral SQLite3 database)
    reg.register(LanguageRuntimeAdapter(
        id="sql",
        label="SQL (SQLite)",
        runtime_id="sql",
        aliases=("sql", "sqlite", "sqlite3"),
        extensions=(".sql",),
        default_filename="query.sql",
        requires_compile=False,
        run_command_fn=lambda ps: ["python", ps.metadata.get("runner", "__ascen_sql_runner__.py"), ps.entry_file],
        version_command=["python", "-c", "import sqlite3; print('SQLite ' + sqlite3.sqlite_version)"],
        stdin_patterns=(),
        supported_modes=("single_file", "test_cases"),
        writable_mount=False,
        resource_profile=ResourceProfile(memory_limit="128m", pids_limit=32, tmpfs_size="64m", run_timeout_seconds=10),
        prepare_fn=_prepare_sql,
        notes="Runs against an ephemeral in-memory SQLite database inside Docker. Zero access to host DBs.",
    ))

    return reg


language_adapter_registry = _build_default_registry()
