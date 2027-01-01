"""Universal project understanding, multi-service discovery, command discovery,
environment-key auditing, and structural diagnostics engine.

Design invariants:
- Never hardcode project names or assume a single stack.
- Never invent filenames, APIs, commands, or dependencies — every claim cites actual file evidence.
- Never print or persist secret values (keys only for env discovery).
- Clearly separate verified facts from assumptions/unverified runtime claims.
- Reuses `detect_project_profile`, `build_import_graph`, `build_api_map`, and `runtime_registry`.
"""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional

from app.sandbox.docker_runner import docker_runner
from app.sandbox.runtime_registry import RUNTIME_REGISTRY, get_runtime_spec
from app.sandbox.universal_verifier import detect_project_profile
from app.services.blueprint_builder import build_project_execution_blueprint
from app.services.project_detectors import sanitize_files_for_detection
from app.services.project_intelligence import build_api_map, build_import_graph

_ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,63})\s*=", re.MULTILINE)
_SPRING_PLACEHOLDER_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]{1,63})(?::[^}]*)?\}")
_PY_ENV_RE = re.compile(r"""os\.(?:getenv|environ\.get)\s*\(\s*["']([A-Z][A-Z0-9_]{1,63})["']""")
_JS_ENV_RE = re.compile(r"""(?:process\.env|import\.meta\.env)\.([A-Z][A-Z0-9_]{1,63})""")
_DOCKERFILE_FROM_RE = re.compile(r"^\s*FROM\s+([^\s]+)", re.MULTILINE | re.IGNORECASE)
_SPRING_BOOT_MAIN_RE = re.compile(r"@SpringBootApplication\b")
_GO_VERSION_RE = re.compile(r"^\s*go\s+(\d+\.\d+(?:\.\d+)?)", re.MULTILINE)
_RUST_EDITION_RE = re.compile(r'^\s*edition\s*=\s*["\'](\d{4})["\']', re.MULTILINE)
_PY_REQUIRES_RE = re.compile(r'requires-python\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_PORT_RE = re.compile(r"""(?:server\.port\s*=|port\s*:\s*|SERVER_PORT\s*=\s*|LISTEN_PORT\s*=\s*|--port\s+)(\d{2,5})""", re.IGNORECASE)
_CORS_ORIGIN_RE = re.compile(r"""allowedOrigins\s*\(\s*([^)]+)\)""")
_ORIGIN_URL_RE = re.compile(r"""https?://(?:localhost|127\.0\.0\.1):(\d{2,5})""")
_VITE_PORT_RE = re.compile(r"""server\s*:\s*\{[^}]*port\s*:\s*(\d{2,5})""", re.DOTALL)
_SPRING_APP_NAME_RE = re.compile(r"spring-boot-starter-parent", re.IGNORECASE)

_LOCKFILE_MARKERS = {
    "npm": ("package-lock.json",),
    "pnpm": ("pnpm-lock.yaml",),
    "yarn": ("yarn.lock",),
    "bun": ("bun.lockb", "bun.lock"),
    "poetry": ("poetry.lock",),
    "uv": ("uv.lock",),
    "pip": ("requirements.lock", "Pipfile.lock"),
    "maven": ("mvnw", "mvnw.cmd"),
    "gradle": ("gradlew", "gradlew.bat"),
    "go": ("go.sum",),
    "cargo": ("Cargo.lock",),
    "composer": ("composer.lock",),
    "bundler": ("Gemfile.lock",),
    "pub": ("pubspec.lock",),
}

_MANIFEST_TO_RUNTIME: list[tuple[str, str]] = [
    ("pom.xml", "java"),
    ("build.gradle", "gradle"),
    ("build.gradle.kts", "gradle"),
    ("package.json", "node"),
    ("tsconfig.json", "typescript"),
    ("pyproject.toml", "python"),
    ("requirements.txt", "python"),
    ("setup.py", "python"),
    ("go.mod", "go"),
    ("cargo.toml", "rust"),
    ("composer.json", "php"),
    ("gemfile", "ruby"),
    ("pubspec.yaml", "flutter"),
    ("cmakelists.txt", "c_cpp"),
    ("makefile", "c_cpp"),
]


def _extract_runtime_versions(files: dict[str, str]) -> dict[str, str]:
    versions: dict[str, str] = {}
    for rel, content in files.items():
        name = Path(rel).name.lower()
        if name == "pom.xml":
            m = re.search(r"<java\.version>\s*([^<\s]+)\s*</java\.version>", content)
            if m:
                versions["java"] = m.group(1)
            p = re.search(r"<parent>[\s\S]*?<artifactId>spring-boot-starter-parent</artifactId>[\s\S]*?<version>([^<\s]+)</version>", content)
            if p:
                versions["spring-boot"] = p.group(1)
        elif name == "package.json":
            try:
                pkg = json.loads(content)
                node_req = (pkg.get("engines") or {}).get("node")
                if node_req:
                    versions[f"node ({rel})"] = str(node_req)
            except Exception:
                pass
        elif name == ".nvmrc":
            v = content.strip().splitlines()[0].strip() if content.strip() else ""
            if v:
                versions["node (.nvmrc)"] = v
        elif name == "pyproject.toml":
            m = _PY_REQUIRES_RE.search(content)
            if m:
                versions["python"] = m.group(1)
        elif name == ".python-version":
            v = content.strip().splitlines()[0].strip() if content.strip() else ""
            if v:
                versions["python (.python-version)"] = v
        elif name == "go.mod":
            m = _GO_VERSION_RE.search(content)
            if m:
                versions["go"] = m.group(1)
        elif name == "cargo.toml":
            m = _RUST_EDITION_RE.search(content)
            if m:
                versions["rust_edition"] = m.group(1)
        elif name == "pubspec.yaml":
            m = re.search(r"^\s*sdk:\s*['\"]?([^'\"\n]+)", content, re.MULTILINE)
            if m:
                versions["dart_sdk"] = m.group(1).strip()
        elif name == "dockerfile":
            m = _DOCKERFILE_FROM_RE.findall(content)
            if m:
                versions[f"docker_base ({rel})"] = ", ".join(m[:3])
        elif name.endswith(".csproj"):
            m = re.search(r"<TargetFramework>\s*([^<\s]+)\s*</TargetFramework>", content)
            if m:
                versions["dotnet"] = m.group(1)
    return versions


def _extract_env_audit(files: dict[str, str]) -> dict[str, Any]:
    example_keys: dict[str, list[str]] = {}
    referenced_keys: dict[str, list[str]] = {}
    for rel, content in files.items():
        name = Path(rel).name.lower()
        if name in (".env.example", ".env.sample", ".env.template"):
            keys = sorted(set(_ENV_KEY_RE.findall(content)))
            if keys:
                example_keys[rel] = keys
            continue
        found: set[str] = set()
        ext = Path(rel).suffix.lower()
        if ext in (".properties", ".yml", ".yaml"):
            found.update(_SPRING_PLACEHOLDER_RE.findall(content))
        elif ext == ".py":
            found.update(_PY_ENV_RE.findall(content))
        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            found.update(_JS_ENV_RE.findall(content))
        if found:
            referenced_keys[rel] = sorted(found)

    all_example = sorted({k for ks in example_keys.values() for k in ks})
    all_ref = sorted({k for ks in referenced_keys.values() for k in ks})
    unwired_examples = sorted(k for k in all_example if k not in all_ref)
    missing_from_example = sorted(k for k in all_ref if k not in all_example)
    return {
        "example_files": example_keys,
        "referenced_in_code": referenced_keys,
        "unwired_example_keys": unwired_examples,
        "referenced_without_example": missing_from_example,
        "note": "Only variable names are inspected; values are never exposed.",
    }


def _discover_entry_points(files: dict[str, str]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for rel, content in sorted(files.items()):
        name = Path(rel).name.lower()
        ext = Path(rel).suffix.lower()
        if ext == ".py":
            if name in ("main.py", "app.py", "manage.py", "wsgi.py", "asgi.py") or 'if __name__ == "__main__"' in content or "if __name__ == '__main__'" in content:
                entries.append({"path": rel, "kind": "python_entry", "evidence": name if name in ("main.py", "app.py", "manage.py", "wsgi.py", "asgi.py") else "__main__ guard"})
        elif ext == ".java" and _SPRING_BOOT_MAIN_RE.search(content):
            entries.append({"path": rel, "kind": "spring_boot_main", "evidence": "@SpringBootApplication"})
        elif name in ("index.html", "angular.json", "artisan"):
            entries.append({"path": rel, "kind": "app_entry", "evidence": name})
        elif name == "main.go":
            entries.append({"path": rel, "kind": "go_main", "evidence": "main.go"})
        elif rel.endswith("src/main.rs") or name == "main.rs":
            entries.append({"path": rel, "kind": "rust_main", "evidence": "main.rs"})
        elif rel.endswith("src/main.jsx") or rel.endswith("src/main.tsx") or rel.endswith("src/index.js") or rel.endswith("src/index.tsx"):
            entries.append({"path": rel, "kind": "frontend_entry", "evidence": Path(rel).name})
        elif name == "program.cs":
            entries.append({"path": rel, "kind": "dotnet_main", "evidence": "Program.cs"})
        elif rel.endswith("lib/main.dart"):
            entries.append({"path": rel, "kind": "flutter_main", "evidence": "lib/main.dart"})
    return entries[:40]


def _discover_services(files: dict[str, str]) -> list[dict[str, Any]]:
    """Groups repository into root or subdirectory services based purely on actual manifest files."""
    manifest_names = {m for m, _ in _MANIFEST_TO_RUNTIME}
    groups: dict[str, list[str]] = {}
    for rel in sorted(files.keys()):
        fn = Path(rel).name.lower()
        if fn in manifest_names or fn.endswith(".csproj") or fn.endswith(".sln"):
            parent = Path(rel).parent.as_posix()
            groups.setdefault(parent if parent else ".", []).append(rel)

    services: list[dict[str, Any]] = []
    for subdir in sorted(groups.keys()):
        prefix = "" if subdir == "." else f"{subdir}/"
        sub_files = {
            (k[len(prefix):] if prefix and k.startswith(prefix) else k): v
            for k, v in files.items()
            if (subdir == "." and "/" not in k) or (prefix and k.startswith(prefix))
        }
        # Fall back to whole subtree when root manifest covers child sources
        if subdir == ".":
            sub_files = files
        sub_names = {Path(k).name.lower() for k in sub_files}
        runtime_id = "python"
        manifests = sorted(Path(m).name for m in groups[subdir])
        for m_name, rt in _MANIFEST_TO_RUNTIME:
            if m_name in {x.lower() for x in manifests}:
                runtime_id = rt
                break
        if any(x.lower().endswith((".csproj", ".sln")) for x in manifests):
            runtime_id = "dotnet"
        if any(k.endswith(".ipynb") for k in sub_files):
            runtime_id = "data_science"

        commands: list[dict[str, Any]] = []
        ports: list[int] = []
        lockfile_present = False
        network_needed_for_install = False

        # Discover commands directly from real manifests/scripts
        if "package.json" in sub_files:
            lockfile_present = any(x in sub_names for x in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock"))
            network_needed_for_install = True
            pm = "pnpm" if "pnpm-lock.yaml" in sub_names else ("yarn" if "yarn.lock" in sub_names else ("bun" if ("bun.lockb" in sub_names or "bun.lock" in sub_names) else "npm"))
            commands.append({"stage": "install", "command": f"{pm} ci" if lockfile_present and pm == "npm" else f"{pm} install", "requires_network": True, "source": "package.json"})
            pkg_data: dict[str, Any] = {}
            try:
                loaded_pkg = json.loads(sub_files["package.json"])
                if isinstance(loaded_pkg, dict):
                    pkg_data = loaded_pkg
                for script_name, script_val in (pkg_data.get("scripts") or {}).items():
                    if script_name in ("dev", "start", "build", "test", "lint", "preview"):
                        if "no test specified" in str(script_val).lower():
                            continue
                        commands.append({
                            "stage": script_name,
                            "command": f"{pm} run {script_name}",
                            "requires_network": False,
                            "source": f"package.json scripts.{script_name}",
                        })
            except Exception:
                pass
            vite_cfg = sub_files.get("vite.config.js") or sub_files.get("vite.config.ts") or sub_files.get("vite.config.mjs")
            if vite_cfg is not None:
                vm = _VITE_PORT_RE.search(vite_cfg)
                ports.append(int(vm.group(1)) if vm else 5173)
            else:
                pkg_deps = {
                    **(pkg_data.get("dependencies") or {}),
                    **(pkg_data.get("devDependencies") or {}),
                }
                pkg_scripts = pkg_data.get("scripts") or {}
                uses_vite = "vite" in {str(k).lower() for k in pkg_deps} or any(
                    re.search(r"\bvite\b", str(v), re.IGNORECASE) for v in pkg_scripts.values()
                )
                if uses_vite:
                    ports.append(5173)

        if "pom.xml" in sub_files:
            has_wrapper = "mvnw" in sub_names or "mvnw.cmd" in sub_names
            lockfile_present = has_wrapper
            network_needed_for_install = True
            cmd_prefix = "./mvnw" if has_wrapper else "mvn"
            commands.extend([
                {"stage": "build", "command": f"{cmd_prefix} -B test-compile", "requires_network": False, "source": "pom.xml"},
                {"stage": "test", "command": f"{cmd_prefix} -B test", "requires_network": False, "source": "pom.xml"},
                {"stage": "start", "command": f"{cmd_prefix} spring-boot:run", "requires_network": False, "source": "pom.xml"},
            ])
            props = sub_files.get("src/main/resources/application.properties", "")
            pm_match = _PORT_RE.search(props)
            ports.append(int(pm_match.group(1)) if pm_match else 8080)

        if "build.gradle" in sub_files or "build.gradle.kts" in sub_files:
            has_wrapper = "gradlew" in sub_names or "gradlew.bat" in sub_names
            lockfile_present = has_wrapper
            network_needed_for_install = True
            prefix_g = "./gradlew" if has_wrapper else "gradle"
            commands.extend([
                {"stage": "build", "command": f"{prefix_g} build", "requires_network": False, "source": "build.gradle"},
                {"stage": "test", "command": f"{prefix_g} test", "requires_network": False, "source": "build.gradle"},
            ])

        if "requirements.txt" in sub_files or "pyproject.toml" in sub_files or "setup.py" in sub_files:
            lockfile_present = any(x in sub_names for x in ("poetry.lock", "uv.lock", "pipfile.lock", "requirements.lock"))
            if "requirements.txt" in sub_files:
                network_needed_for_install = True
                commands.append({"stage": "install", "command": "pip install -r requirements.txt", "requires_network": True, "source": "requirements.txt"})
            commands.append({"stage": "build", "command": "python -m compileall -q .", "requires_network": False, "source": "python sources"})
            if any("test" in Path(p).name.lower() and p.endswith(".py") for p in sub_files):
                uses_pytest = "pytest" in "\n".join(sub_files.values()).lower()
                commands.append({"stage": "test", "command": "python -m pytest -q" if uses_pytest else "python -m unittest discover -q", "requires_network": False, "source": "discovered tests"})
            for p, c in sub_files.items():
                if p.endswith(".py") and "fastapi" in c.lower():
                    ports.append(8000)
                    break

        if "go.mod" in sub_files:
            lockfile_present = "go.sum" in sub_names
            commands.extend([
                {"stage": "build", "command": "go build ./...", "requires_network": False, "source": "go.mod"},
                {"stage": "test", "command": "go test ./...", "requires_network": False, "source": "go.mod"},
            ])

        if "cargo.toml" in sub_files:
            lockfile_present = "cargo.lock" in sub_names
            commands.extend([
                {"stage": "build", "command": "cargo build --offline", "requires_network": False, "source": "Cargo.toml"},
                {"stage": "test", "command": "cargo test --offline", "requires_network": False, "source": "Cargo.toml"},
            ])

        if "composer.json" in sub_files:
            lockfile_present = "composer.lock" in sub_names
            network_needed_for_install = True
            commands.append({"stage": "install", "command": "composer install", "requires_network": True, "source": "composer.json"})
            if "artisan" in sub_files:
                commands.append({"stage": "test", "command": "php artisan test", "requires_network": False, "source": "artisan"})

        if any(n.endswith(".csproj") or n.endswith(".sln") for n in sub_names):
            network_needed_for_install = True
            commands.extend([
                {"stage": "build", "command": "dotnet build --no-restore", "requires_network": False, "source": ".csproj"},
                {"stage": "test", "command": "dotnet test --no-restore", "requires_network": False, "source": ".csproj"},
            ])

        if "gemfile" in sub_names:
            lockfile_present = "gemfile.lock" in sub_names
            network_needed_for_install = True
            commands.append({"stage": "install", "command": "bundle install", "requires_network": True, "source": "Gemfile"})

        if "pubspec.yaml" in sub_names:
            lockfile_present = "pubspec.lock" in sub_names
            network_needed_for_install = True
            commands.append({"stage": "test", "command": "flutter test", "requires_network": False, "source": "pubspec.yaml"})

        if "cmakelists.txt" in sub_names:
            commands.append({"stage": "build", "command": "cmake -B build && cmake --build build", "requires_network": False, "source": "CMakeLists.txt"})
        elif "makefile" in sub_names:
            commands.append({"stage": "build", "command": "make", "requires_network": False, "source": "Makefile"})

        spec = get_runtime_spec(runtime_id)
        services.append({
            "name": Path(subdir).name if subdir != "." else "root",
            "subdir": subdir,
            "runtime": spec.id,
            "image": spec.image,
            "support_status": spec.support_status,
            "manifests": manifests,
            "ports": sorted(set(ports)),
            "lockfile_present": lockfile_present,
            "network_needed_for_install": network_needed_for_install,
            "commands": commands,
        })
    return services


def _build_diagnostics(
    files: dict[str, str],
    services: list[dict[str, Any]],
    import_graph: dict[str, Any],
    api_map: dict[str, Any],
    env_audit: dict[str, Any],
) -> list[dict[str, Any]]:
    diags: list[dict[str, Any]] = []

    # 1. Invalid structured configs (JSON / XML / ipynb)
    for rel, content in sorted(files.items()):
        low = rel.lower()
        name = Path(rel).name.lower()
        if name in ("package.json", "tsconfig.json", "angular.json", "composer.json") or low.endswith(".ipynb"):
            try:
                parsed = json.loads(content)
                if low.endswith(".ipynb") and not isinstance(parsed.get("cells"), list):
                    diags.append({
                        "severity": "error",
                        "code": "invalid_notebook",
                        "file": rel,
                        "message": "Jupyter notebook is missing top-level 'cells' array.",
                        "recommended_action": "Repair notebook JSON structure.",
                    })
            except json.JSONDecodeError as exc:
                diags.append({
                    "severity": "error",
                    "code": "invalid_json",
                    "file": rel,
                    "message": f"Invalid JSON syntax: {exc.msg} (line {exc.lineno}).",
                    "recommended_action": "Fix JSON syntax before running build or package tools.",
                })
        elif name == "pom.xml":
            try:
                ET.fromstring(content)
            except ET.ParseError as exc:
                diags.append({
                    "severity": "error",
                    "code": "invalid_xml",
                    "file": rel,
                    "message": f"Invalid Maven XML: {exc}",
                    "recommended_action": "Fix XML syntax in pom.xml.",
                })

    # 2. Missing entry points (universal across major stacks)
    for rel, content in files.items():
        if Path(rel).name.lower() == "pom.xml" and _SPRING_APP_NAME_RE.search(content):
            parent = Path(rel).parent.as_posix()
            prefix = "" if parent == "." else f"{parent}/"
            has_main = any(
                k.startswith(prefix) and k.endswith(".java") and _SPRING_BOOT_MAIN_RE.search(v)
                for k, v in files.items()
            )
            if not has_main:
                diags.append({
                    "severity": "error",
                    "code": "missing_entry_point",
                    "file": rel,
                    "message": "Spring Boot pom.xml found, but no @SpringBootApplication main class exists.",
                    "recommended_action": "Add a @SpringBootApplication class in the root Java package.",
                })
        elif Path(rel).name.lower() == "go.mod":
            parent = Path(rel).parent.as_posix()
            prefix = "" if parent == "." else f"{parent}/"
            has_go_main = any(
                k.startswith(prefix) and k.endswith(".go") and "func main(" in v
                for k, v in files.items()
            )
            if not has_go_main:
                diags.append({
                    "severity": "warning",
                    "code": "missing_entry_point",
                    "file": rel,
                    "message": "go.mod found, but no 'func main()' entry point detected (may be a library).",
                    "recommended_action": "Add main.go if this is an executable service.",
                })
        elif Path(rel).name.lower() == "cargo.toml" and "[lib]" not in content:
            parent = Path(rel).parent.as_posix()
            prefix = "" if parent == "." else f"{parent}/"
            has_rs_main = any(
                k.startswith(prefix) and k.endswith(".rs") and "fn main(" in v
                for k, v in files.items()
            )
            if not has_rs_main:
                diags.append({
                    "severity": "warning",
                    "code": "missing_entry_point",
                    "file": rel,
                    "message": "Cargo.toml found, but no 'fn main()' entry point detected.",
                    "recommended_action": "Add src/main.rs or declare a [lib] target.",
                })

    # 3. Missing lockfiles & wrapper mismatches
    readme_text = "\n".join(v for k, v in files.items() if Path(k).name.lower() == "readme.md")
    for svc in services:
        if "package.json" in svc["manifests"] and not svc["lockfile_present"]:
            diags.append({
                "severity": "warning",
                "code": "missing_lockfile",
                "file": f"{svc['subdir']}/package.json" if svc["subdir"] != "." else "package.json",
                "message": "No npm/pnpm/yarn/bun lockfile present; builds are not reproducible yet.",
                "recommended_action": "Generate lockfile once network installation is explicitly approved.",
            })
        if "pom.xml" in svc["manifests"] and not svc["lockfile_present"] and "./mvnw" in readme_text:
            diags.append({
                "severity": "warning",
                "code": "missing_maven_wrapper",
                "file": f"{svc['subdir']}/pom.xml" if svc["subdir"] != "." else "pom.xml",
                "message": "README references ./mvnw, but mvnw/mvnw.cmd wrapper files are missing.",
                "recommended_action": "Use 'mvn' directly in Maven containers or add the Maven wrapper.",
            })

    # 4. CORS vs frontend dev-server port mismatch
    fe_ports: list[tuple[str, int]] = []
    for rel, content in files.items():
        if Path(rel).name.lower() in ("vite.config.js", "vite.config.ts"):
            m = _VITE_PORT_RE.search(content)
            fe_ports.append((rel, int(m.group(1)) if m else 5173))
    if fe_ports:
        for rel, content in files.items():
            if rel.endswith(".java"):
                for m in _CORS_ORIGIN_RE.findall(content):
                    allowed_ports = [int(p) for p in _ORIGIN_URL_RE.findall(m)]
                    for fe_file, fe_port in fe_ports:
                        if allowed_ports and fe_port not in allowed_ports:
                            diags.append({
                                "severity": "error",
                                "code": "cors_port_mismatch",
                                "file": rel,
                                "message": f"CORS allows port(s) {allowed_ports}, but frontend ({fe_file}) serves on port {fe_port}.",
                                "recommended_action": f"Allow http://localhost:{fe_port} in CORS configuration.",
                            })

    # 5. Frontend API calls with no matching backend route
    endpoints = api_map.get("endpoints") or []
    if endpoints:
        linked_fe = {(lk["frontend_file"], lk["frontend_path"]) for lk in (api_map.get("links") or [])}
        for call in api_map.get("frontend_calls") or []:
            key = (call["file"], call["path"])
            if key not in linked_fe and call["path"].startswith("/"):
                diags.append({
                    "severity": "warning",
                    "code": "unmatched_frontend_api",
                    "file": call["file"],
                    "message": f"Frontend calls '{call['path']}', but no matching backend endpoint was detected.",
                    "recommended_action": "Verify or implement the matching backend route, or remove unused client call.",
                })

    # 6. Unwired .env.example variables
    if env_audit.get("unwired_example_keys"):
        first_ex = next(iter(env_audit.get("example_files") or {".env.example": []}))
        diags.append({
            "severity": "info",
            "code": "unwired_env_example",
            "file": first_ex,
            "message": f"Environment keys in example file not referenced in code: {', '.join(env_audit['unwired_example_keys'])}.",
            "recommended_action": "Wire keys into config with safe defaults or update .env.example.",
        })

    # 7. Missing / circular imports
    for src, missing_list in sorted((import_graph.get("missing_imports") or {}).items())[:15]:
        diags.append({
            "severity": "warning",
            "code": "missing_import",
            "file": src,
            "message": f"Unresolved local import(s): {', '.join(missing_list[:5])}.",
            "recommended_action": "Check relative paths or create missing module files.",
        })
    for cyc in (import_graph.get("circular_imports") or [])[:5]:
        diags.append({
            "severity": "warning",
            "code": "circular_import",
            "file": cyc[0],
            "message": f"Circular import cycle detected: {' -> '.join(cyc)}.",
            "recommended_action": "Extract shared types or helpers into a leaf module.",
        })

    return diags[:100]


def analyze_project_universal(
    files: dict[str, str],
    *,
    project_name: str = "project",
    workspace_id: Optional[str] = None,
    local_images: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Produces a complete universal understanding report for any uploaded project."""
    files = sanitize_files_for_detection(files)
    profile = detect_project_profile(files, project_name=project_name)
    import_graph = build_import_graph(files)
    api_map = build_api_map(files)
    versions = _extract_runtime_versions(files)
    env_audit = _extract_env_audit(files)
    entry_points = _discover_entry_points(files)
    services = _discover_services(files)
    diagnostics = _build_diagnostics(files, services, import_graph, api_map, env_audit)

    # Check Docker image availability honestly (never pulls automatically)
    if local_images is None and docker_runner.detect_availability().get("available"):
        local_images = docker_runner.list_local_images()

    blueprint = build_project_execution_blueprint(
        files,
        workspace_id=workspace_id,
        workspace_name=project_name,
        local_images=local_images,
        legacy_services=services,
        entry_points=entry_points,
        api_map=api_map,
        profile_databases=profile.databases,
    )

    required_runtimes: list[dict[str, Any]] = []
    seen_rt: set[str] = set()
    for svc in services:
        rt_id = svc["runtime"]
        if rt_id not in seen_rt:
            seen_rt.add(rt_id)
            spec = RUNTIME_REGISTRY.get(rt_id) or get_runtime_spec(rt_id)
            required_runtimes.append(spec.to_dict(local_images))

    has_compose = any(Path(p).name.lower() in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml") for p in files)
    error_count = sum(1 for d in diagnostics if d["severity"] == "error")
    warn_count = sum(1 for d in diagnostics if d["severity"] == "warning")

    return {
        "project_name": project_name,
        "profile": profile.to_dict(),
        "total_files": len(files),
        "is_monorepo": len(services) > 1,
        "has_docker_compose": has_compose,
        "runtime_versions": versions,
        "entry_points": entry_points,
        "services": services,
        "required_runtimes": required_runtimes,
        "environment_variables": env_audit,
        "api_map": {
            "endpoint_count": len(api_map.get("endpoints") or []),
            "frontend_call_count": len(api_map.get("frontend_calls") or []),
            "linked_count": len(api_map.get("links") or []),
            "database_models": api_map.get("database_models") or [],
            "endpoints": (api_map.get("endpoints") or [])[:40],
            "links": (api_map.get("links") or [])[:40],
        },
        "import_health": {
            "missing_count": len(import_graph.get("missing_imports") or {}),
            "circular_count": len(import_graph.get("circular_imports") or []),
        },
        "diagnostics": diagnostics,
        "diagnostic_summary": {"errors": error_count, "warnings": warn_count, "total": len(diagnostics)},
        "verified_facts": [
            f"Inspected {len(files)} file(s) statically (no code executed).",
            f"Detected {len(services)} service/module root(s) and {len(entry_points)} entry point(s).",
            f"Found {error_count} error(s) and {warn_count} warning(s) via static structural analysis.",
        ],
        "assumptions": [
            "Build/test/runtime execution has NOT been performed until explicitly approved and executed in Docker.",
            "Dependency presence inside containers is not confirmed until package cache or install is checked.",
        ],
        "execution_blueprint": blueprint.model_dump(),
    }
