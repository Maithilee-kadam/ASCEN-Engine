"""Layer 2: Blueprint-driven Execution Planner & Extensible Runtime Adapters.

Maps Layer 1 `ProjectExecutionBlueprint` outputs into validated, dependency-ordered,
Docker-isolated execution plans without executing project code or leaking secrets.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.core.exceptions import ValidationError
from app.sandbox.docker_runner import validate_sandbox_command
from app.sandbox.runtime_registry import RUNTIME_REGISTRY, get_runtime_spec
from app.sandbox.startup_diagnoser import extract_safe_template_env
from app.schemas.blueprint import ProjectExecutionBlueprint, ServiceDefinition

_UNSAFE_MANIFEST_CMD_RE = re.compile(
    r"(?:`|\$\(|curl\s+[^|]*\|\s*(?:ba)?sh|wget\s+[^|]*\|\s*(?:ba)?sh|nc\s+-e|/dev/tcp/|eval\s+)",
    re.IGNORECASE,
)


def validate_planned_command(command: str, *, confirmed: bool = False) -> str:
    """Validates a planned install/build/start command against sandbox and manifest-injection rules."""
    clean = validate_sandbox_command(command)
    if _UNSAFE_MANIFEST_CMD_RE.search(clean):
        raise ValidationError("Command contains unsafe shell substitution or remote pipe execution.")
    if not confirmed and any(tok in clean for tok in (";", "&&", "||", "|", ">", "<")):
        # Inferred commands must be single, simple commands without shell chaining
        raise ValidationError("Inferred command contains disallowed shell chaining or redirection.")
    return clean


@dataclass
class DependencyPlan:
    lockfile_present: bool
    package_manager: Optional[str]
    install_command: Optional[str]
    requires_network_approval: bool
    cache_reusable: bool
    unsupported_dependencies: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "lockfile_present": self.lockfile_present,
            "package_manager": self.package_manager,
            "install_command": self.install_command,
            "requires_network_approval": self.requires_network_approval,
            "cache_reusable": self.cache_reusable,
            "unsupported_dependencies": self.unsupported_dependencies,
            "notes": self.notes,
        }


@dataclass
class PlannedServiceExecution:
    service_name: str
    app_root: str
    project_type: str
    runtime: str
    image: Optional[str]
    image_status: str
    support_status: str
    executable: bool
    preview_supported: bool
    container_port: Optional[int]
    port_confirmed: bool
    build_command: Optional[str]
    start_command: Optional[str]
    command_confirmed: bool
    dependencies: DependencyPlan
    depends_on: list[str] = field(default_factory=list)
    approvals_required: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    safe_env: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "service_name": self.service_name,
            "app_root": self.app_root,
            "project_type": self.project_type,
            "runtime": self.runtime,
            "image": self.image,
            "image_status": self.image_status,
            "support_status": self.support_status,
            "executable": self.executable,
            "preview_supported": self.preview_supported,
            "container_port": self.container_port,
            "port_confirmed": self.port_confirmed,
            "build_command": self.build_command,
            "start_command": self.start_command,
            "command_confirmed": self.command_confirmed,
            "dependencies": self.dependencies.to_dict(),
            "depends_on": self.depends_on,
            "approvals_required": self.approvals_required,
            "errors": self.errors,
            "warnings": self.warnings,
            "safe_env": self.safe_env,
        }


class RuntimeExecutionAdapter(ABC):
    runtime_ids: tuple[str, ...] = ()

    @abstractmethod
    def plan_service(
        self,
        svc: ServiceDefinition,
        root_files: dict[str, str],
        blueprint: ProjectExecutionBlueprint,
        *,
        local_images: Optional[set[str]] = None,
    ) -> PlannedServiceExecution:
        raise NotImplementedError


class ExecutionAdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, RuntimeExecutionAdapter] = {}

    def register(self, adapter: RuntimeExecutionAdapter) -> None:
        for rt_id in adapter.runtime_ids:
            self._adapters[rt_id] = adapter

    def get(self, runtime_id: str) -> Optional[RuntimeExecutionAdapter]:
        return self._adapters.get(runtime_id)

    def list_runtimes(self) -> list[str]:
        return sorted(self._adapters.keys())


def _base_image_info(runtime_id: str, local_images: Optional[set[str]]) -> tuple[Optional[str], str, str]:
    if runtime_id not in RUNTIME_REGISTRY:
        return None, "no_pinned_image", "unsupported"
    spec = get_runtime_spec(runtime_id)
    if not spec.image:
        return None, "no_pinned_image", spec.support_status
    if local_images is None:
        return spec.image, "unknown", spec.support_status
    return spec.image, ("present" if spec.image in local_images else "missing"), spec.support_status


def _pick_port(svc: ServiceDefinition, blueprint: ProjectExecutionBlueprint) -> tuple[Optional[int], bool]:
    matching = [p for p in blueprint.expected_ports if p.service == svc.name]
    if matching:
        confirmed = next((p for p in matching if p.confirmed), None)
        chosen = confirmed or matching[0]
        return chosen.port, chosen.confirmed
    if svc.ports:
        return svc.ports[0], False
    return None, False


def _validate_or_drop(cmd: Optional[str], *, confirmed: bool, warnings: list[str]) -> Optional[str]:
    if not cmd:
        return None
    try:
        return validate_planned_command(cmd, confirmed=confirmed)
    except ValidationError as exc:
        warnings.append(f"Rejected unsafe command '{cmd[:80]}': {exc}")
        return None


class NodeExecutionAdapter(RuntimeExecutionAdapter):
    runtime_ids = ("node", "javascript", "typescript")

    def plan_service(self, svc: ServiceDefinition, root_files: dict[str, str], blueprint: ProjectExecutionBlueprint, *, local_images: Optional[set[str]] = None) -> PlannedServiceExecution:
        image, img_status, support = _base_image_info("node", local_images)
        warnings: list[str] = []
        errors: list[str] = []
        pm = svc.package_manager or "npm"
        install_cmd = next((c.command for c in svc.startup_commands if c.stage == "install"), f"{pm} install")
        if install_cmd == "npm install":
            install_cmd = "npm install --no-audit --no-fund"
        build_cmd = next((c.command for c in svc.startup_commands if c.stage == "build"), None)
        dev_c = next((c for c in svc.startup_commands if c.stage in ("dev", "start", "preview")), None)

        port, port_conf = _pick_port(svc, blueprint)
        if not port or not port_conf:
            # Prefer confirmed .env.example PORT or app.listen(...) over inferred default
            tmpl_env = extract_safe_template_env(root_files, ".")
            if tmpl_env.get("PORT", "").isdigit():
                port = int(tmpl_env["PORT"])
                port_conf = True
            else:
                for p, c in root_files.items():
                    if p.endswith((".js", ".ts", ".mjs", ".cjs")):
                        m_p = re.search(r"\.listen\s*\(\s*(?:process\.env\.PORT\s*\|\|\s*)?(\d{2,5})", c)
                        if not m_p:
                            m_p = re.search(
                                r"(?:const|let|var)\s+port\s*=\s*(?:process\.env\.PORT\s*\|\|\s*)?(\d{2,5})",
                                c,
                                re.IGNORECASE,
                            )
                        if m_p:
                            port = int(m_p.group(1))
                            port_conf = True
                            break

        start_cmd: Optional[str] = dev_c.command if dev_c else None
        cmd_conf = bool(dev_c.confirmed) if dev_c else False

        # Ensure Vite dev server binds 0.0.0.0 inside container
        if (
            start_cmd
            and dev_c
            and dev_c.stage == "dev"
            and ("vite" in start_cmd or "vite" in (blueprint.build_systems or []))
            and "--host" not in start_cmd
        ):
            start_cmd = f"{pm} run dev -- --host 0.0.0.0"
        if not start_cmd:
            pkg_main = None
            if "package.json" in root_files:
                try:
                    pkg_main = json.loads(root_files["package.json"]).get("main")
                except Exception:
                    pass
            entry_cand = next(
                (
                    c for c in [pkg_main, "src/server.js", "src/app.js", "src/index.js", "server.js", "app.js", "index.js"]
                    if c and c in root_files
                ),
                None,
            )
            if entry_cand:
                start_cmd = f"node {entry_cand}"
                cmd_conf = False

        install_cmd = _validate_or_drop(install_cmd, confirmed=True, warnings=warnings)
        build_cmd = _validate_or_drop(build_cmd, confirmed=True, warnings=warnings)
        start_cmd = _validate_or_drop(start_cmd, confirmed=cmd_conf, warnings=warnings)

        has_nm = any(p.startswith("node_modules/") for p in root_files)
        deps = DependencyPlan(
            lockfile_present=svc.lockfile_present,
            package_manager=pm,
            install_command=install_cmd,
            requires_network_approval=not has_nm,
            cache_reusable=True,
            notes="Reuses /tmp/.npm cache when approved; network approval required for package install.",
        )
        if not svc.lockfile_present:
            warnings.append("No lockfile detected; dependency versions are not pinned.")

        is_browser_preview = svc.project_type in ("frontend", "fullstack", "backend")
        approvals = ["service_start"]
        if img_status == "missing":
            approvals.append("runtime_pull")
        if deps.requires_network_approval:
            approvals.append("outbound_network")

        return PlannedServiceExecution(
            service_name=svc.name, app_root=svc.app_root, project_type=svc.project_type,
            runtime="node", image=image, image_status=img_status, support_status=support,
            executable=bool(start_cmd or build_cmd), preview_supported=is_browser_preview and bool(port),
            container_port=port, port_confirmed=port_conf, build_command=build_cmd,
            start_command=start_cmd, command_confirmed=cmd_conf, dependencies=deps,
            approvals_required=approvals, errors=errors, warnings=warnings,
        )


class PythonExecutionAdapter(RuntimeExecutionAdapter):
    runtime_ids = ("python", "data_science")

    def plan_service(self, svc: ServiceDefinition, root_files: dict[str, str], blueprint: ProjectExecutionBlueprint, *, local_images: Optional[set[str]] = None) -> PlannedServiceExecution:
        rt = "data_science" if svc.runtime == "data_science" else "python"
        image, img_status, support = _base_image_info(rt, local_images)
        warnings: list[str] = []
        pm = svc.package_manager or "pip"
        install_cmd = next((c.command for c in svc.startup_commands if c.stage == "install"), None)
        build_cmd = next((c.command for c in svc.startup_commands if c.stage == "build"), "python -m compileall -q .")
        start_c = next((c for c in svc.startup_commands if c.stage == "start"), None)
        start_cmd = start_c.command if start_c else None
        cmd_conf = bool(start_c.confirmed) if start_c else False
        port, port_conf = _pick_port(svc, blueprint)
        tmpl_env = extract_safe_template_env(root_files, ".")
        if not port and tmpl_env.get("PORT", "").isdigit():
            port = int(tmpl_env["PORT"])
            port_conf = True

        # Resolve accurate Python ASGI/WSGI/CLI entry points instead of hardcoding main:app
        py_entry = next(
            (p for p in ("app/main.py", "src/main.py", "main.py", "app.py", "server.py", "run.py") if p in root_files),
            None,
        )
        if start_cmd and (start_cmd.startswith("uvicorn main:app") or start_cmd.startswith("python -m uvicorn main:app")) and py_entry and py_entry != "main.py":
            mod = py_entry[:-3].replace("/", ".")
            p_num = port or 8000
            start_cmd = f"python -m uvicorn {mod}:app --host 0.0.0.0 --port {p_num}"
        elif start_cmd and start_cmd.startswith("uvicorn "):
            start_cmd = f"python -m {start_cmd}"
        elif start_cmd and (start_cmd.startswith("flask run") or start_cmd.startswith("python -m flask run")) and py_entry and py_entry != "app.py":
            p_num = port or 5000
            start_cmd = f"python -m flask --app {py_entry} run --host 0.0.0.0 --port {p_num}"
        elif start_cmd and start_cmd.startswith("flask "):
            start_cmd = f"python -m {start_cmd}"
        elif not start_cmd and py_entry and svc.project_type == "cli":
            start_cmd = f"python {py_entry}"
            cmd_conf = False

        install_cmd = _validate_or_drop(install_cmd, confirmed=True, warnings=warnings)
        build_cmd = _validate_or_drop(build_cmd, confirmed=True, warnings=warnings)
        start_cmd = _validate_or_drop(start_cmd, confirmed=cmd_conf, warnings=warnings)
        has_req = "requirements.txt" in root_files or "pyproject.toml" in root_files
        deps = DependencyPlan(
            lockfile_present=svc.lockfile_present,
            package_manager=pm,
            install_command=install_cmd,
            requires_network_approval=has_req and bool(install_cmd),
            cache_reusable=True,
            notes="Reuses /tmp/.pip cache; heavy ML wheels require explicit network approval.",
        )
        approvals = ["service_start"]
        if img_status == "missing":
            approvals.append("runtime_pull")
        if deps.requires_network_approval:
            approvals.append("outbound_network")

        return PlannedServiceExecution(
            service_name=svc.name, app_root=svc.app_root, project_type=svc.project_type,
            runtime=rt, image=image, image_status=img_status, support_status=support,
            executable=bool(start_cmd or build_cmd), preview_supported=svc.project_type in ("backend", "fullstack") and bool(port),
            container_port=port, port_confirmed=port_conf, build_command=build_cmd,
            start_command=start_cmd, command_confirmed=cmd_conf, dependencies=deps,
            approvals_required=approvals, warnings=warnings,
        )


class JavaExecutionAdapter(RuntimeExecutionAdapter):
    runtime_ids = ("java", "gradle")

    def plan_service(self, svc: ServiceDefinition, root_files: dict[str, str], blueprint: ProjectExecutionBlueprint, *, local_images: Optional[set[str]] = None) -> PlannedServiceExecution:
        rt = "gradle" if svc.runtime == "gradle" else "java"
        image, img_status, support = _base_image_info(rt, local_images)
        warnings: list[str] = []
        build_c = next((c for c in svc.startup_commands if c.stage == "build"), None)
        start_c = next((c for c in svc.startup_commands if c.stage == "start"), None)
        build_cmd = _validate_or_drop(build_c.command if build_c else None, confirmed=True, warnings=warnings)
        start_cmd = _validate_or_drop(start_c.command if start_c else None, confirmed=bool(start_c.confirmed) if start_c else False, warnings=warnings)
        port, port_conf = _pick_port(svc, blueprint)
        if not port and ("spring-boot" in blueprint.frameworks or any(("spring-boot" in c.lower() or "springframework.boot" in c.lower()) for c in root_files.values())):
            port = 8080
        if not start_cmd and rt == "gradle" and port == 8080:
            has_wrapper = any(Path(p).name.lower() in ("gradlew", "gradlew.bat") for p in root_files)
            start_cmd = "./gradlew bootRun" if has_wrapper else "gradle bootRun"

        deps = DependencyPlan(
            lockfile_present=svc.lockfile_present,
            package_manager=svc.package_manager or rt,
            install_command=None,
            requires_network_approval=True,
            cache_reusable=True,
            notes="Maven/Gradle dependency resolution requires explicit network approval unless cached in /tmp.",
        )
        approvals = ["service_start", "outbound_network"]
        if img_status == "missing":
            approvals.append("runtime_pull")
        return PlannedServiceExecution(
            service_name=svc.name, app_root=svc.app_root, project_type=svc.project_type,
            runtime=rt, image=image, image_status=img_status, support_status=support,
            executable=bool(start_cmd or build_cmd), preview_supported=svc.project_type == "backend" and bool(port),
            container_port=port, port_confirmed=port_conf, build_command=build_cmd,
            start_command=start_cmd, command_confirmed=bool(start_c.confirmed) if start_c else False,
            dependencies=deps, approvals_required=approvals, warnings=warnings,
        )


class SimpleLanguageAdapter(RuntimeExecutionAdapter):
    """Unified adapter for Go, Rust, PHP, .NET, and Static HTML stacks."""

    def __init__(self, runtime_id: str, default_start: Optional[str] = None, default_build: Optional[str] = None) -> None:
        self.runtime_ids = (runtime_id,)
        self._rt = runtime_id
        self._default_start = default_start
        self._default_build = default_build

    def plan_service(self, svc: ServiceDefinition, root_files: dict[str, str], blueprint: ProjectExecutionBlueprint, *, local_images: Optional[set[str]] = None) -> PlannedServiceExecution:
        image, img_status, support = _base_image_info(self._rt, local_images)
        warnings: list[str] = []
        port, port_conf = _pick_port(svc, blueprint)

        install_c = next((c for c in svc.startup_commands if c.stage == "install"), None)
        build_c = next((c for c in svc.startup_commands if c.stage == "build"), None)
        start_c = next((c for c in svc.startup_commands if c.stage in ("start", "dev")), None)

        start_raw = start_c.command if start_c else self._default_start
        if self._rt == "static":
            p = port or 8080
            start_raw = f"python -m http.server {p} --bind 0.0.0.0"
            port = p
        elif self._rt == "php" and not start_raw:
            p = port or 8000
            start_raw = f"php -S 0.0.0.0:{p}"
            port = p

        cmd_conf = bool(start_c.confirmed) if start_c else False
        install_cmd = _validate_or_drop(install_c.command if install_c else None, confirmed=True, warnings=warnings)
        build_cmd = _validate_or_drop(build_c.command if build_c else self._default_build, confirmed=bool(build_c.confirmed) if build_c else False, warnings=warnings)
        start_cmd = _validate_or_drop(start_raw, confirmed=cmd_conf, warnings=warnings)

        deps = DependencyPlan(
            lockfile_present=svc.lockfile_present,
            package_manager=svc.package_manager,
            install_command=install_cmd,
            requires_network_approval=bool(svc.network_needed_for_install),
            cache_reusable=True,
        )
        approvals = ["service_start"]
        if img_status == "missing":
            approvals.append("runtime_pull")
        if deps.requires_network_approval:
            approvals.append("outbound_network")

        return PlannedServiceExecution(
            service_name=svc.name, app_root=svc.app_root, project_type=svc.project_type,
            runtime=self._rt, image=image, image_status=img_status, support_status=support,
            executable=bool(start_cmd or build_cmd),
            preview_supported=svc.project_type in ("static", "backend", "fullstack") and bool(port),
            container_port=port, port_confirmed=port_conf, build_command=build_cmd,
            start_command=start_cmd, command_confirmed=cmd_conf, dependencies=deps,
            approvals_required=approvals, warnings=warnings,
        )


class NonWebOrPartialAdapter(RuntimeExecutionAdapter):
    """Handles mobile/desktop/unsupported runtimes without pretending they are browser apps."""
    runtime_ids = ("flutter", "android", "ruby", "c_cpp")

    def plan_service(self, svc: ServiceDefinition, root_files: dict[str, str], blueprint: ProjectExecutionBlueprint, *, local_images: Optional[set[str]] = None) -> PlannedServiceExecution:
        image, img_status, support = _base_image_info(svc.runtime, local_images)
        build_c = next((c for c in svc.startup_commands if c.stage in ("build", "test")), None)
        errors: list[str] = []
        warnings: list[str] = []
        executable = bool(image)
        if not image:
            errors.append(f"Runtime '{svc.runtime}' has no pinned sandbox container image ({support}).")
        return PlannedServiceExecution(
            service_name=svc.name, app_root=svc.app_root, project_type=svc.project_type,
            runtime=svc.runtime, image=image, image_status=img_status, support_status=support,
            executable=executable, preview_supported=False,
            container_port=None, port_confirmed=False,
            build_command=build_c.command if build_c else None,
            start_command=None, command_confirmed=False,
            dependencies=DependencyPlan(
                lockfile_present=svc.lockfile_present,
                package_manager=svc.package_manager,
                install_command=None,
                requires_network_approval=bool(svc.network_needed_for_install),
                cache_reusable=False,
            ),
            errors=errors, warnings=warnings,
        )


DEFAULT_EXECUTION_ADAPTERS = ExecutionAdapterRegistry()
DEFAULT_EXECUTION_ADAPTERS.register(NodeExecutionAdapter())
DEFAULT_EXECUTION_ADAPTERS.register(PythonExecutionAdapter())
DEFAULT_EXECUTION_ADAPTERS.register(JavaExecutionAdapter())
DEFAULT_EXECUTION_ADAPTERS.register(SimpleLanguageAdapter("go", default_start="go run .", default_build="go build ./..."))
DEFAULT_EXECUTION_ADAPTERS.register(SimpleLanguageAdapter("rust", default_start="cargo run", default_build="cargo build --offline"))
DEFAULT_EXECUTION_ADAPTERS.register(SimpleLanguageAdapter("php"))
DEFAULT_EXECUTION_ADAPTERS.register(SimpleLanguageAdapter("dotnet", default_start="dotnet run", default_build="dotnet build --no-restore"))
DEFAULT_EXECUTION_ADAPTERS.register(SimpleLanguageAdapter("static"))
DEFAULT_EXECUTION_ADAPTERS.register(NonWebOrPartialAdapter())


def _toposort_services(
    services: list[PlannedServiceExecution],
    blueprint: ProjectExecutionBlueprint,
) -> list[PlannedServiceExecution]:
    """Orders services so dependencies (databases, compose_depends_on, backends) start first."""
    by_root = {s.app_root: s for s in services}
    by_name = {s.service_name: s for s in services}
    deps_map: dict[str, set[str]] = {s.service_name: set() for s in services}

    for edge in blueprint.dependency_graph.edges:
        src_svc = by_root.get(edge.source) or by_name.get(edge.source)
        tgt_svc = by_root.get(edge.target) or by_name.get(edge.target)
        if src_svc and tgt_svc and src_svc.service_name != tgt_svc.service_name:
            deps_map[src_svc.service_name].add(tgt_svc.service_name)

    for s in services:
        s.depends_on = sorted(deps_map[s.service_name])

    ordered: list[PlannedServiceExecution] = []
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(name: str) -> None:
        if name in visited or name in visiting:
            return
        visiting.add(name)
        for dep in sorted(deps_map.get(name, set())):
            visit(dep)
        visiting.remove(name)
        visited.add(name)
        if name in by_name:
            ordered.append(by_name[name])

    for s in services:
        visit(s.service_name)
    return ordered


_PYDANTIC_LIST_FIELD_RE = re.compile(
    r"(?m)^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?:typing\.)?(?:List|list|Set|set|Tuple|tuple|Sequence)\s*\["
)


def _normalize_pydantic_list_env_vars(
    safe_env: dict[str, str],
    root_files: dict[str, str],
) -> dict[str, str]:
    """Encodes comma-separated .env.example values as JSON arrays for Pydantic BaseSettings list fields.

    Prevents ``pydantic-settings`` v2 ``SettingsError: error parsing value ... JSONDecodeError``
    when a project declares e.g. ``cors_origins: List[str]`` while ``.env.example`` has
    ``CORS_ORIGINS=http://localhost:5173,http://localhost:3000``.
    """
    if not safe_env:
        return safe_env
    list_fields: set[str] = set()
    for p, content in (root_files or {}).items():
        if not str(p).lower().endswith(".py"):
            continue
        txt = content or ""
        if "BaseSettings" not in txt and "pydantic_settings" not in txt:
            continue
        for m in _PYDANTIC_LIST_FIELD_RE.finditer(txt):
            list_fields.add(m.group(1).lower())
    if not list_fields:
        return safe_env
    out = dict(safe_env)
    for k, v in list(out.items()):
        if k.lower() not in list_fields or not isinstance(v, str):
            continue
        stripped = v.strip()
        if not stripped:
            continue
        try:
            json.loads(stripped)
            continue
        except json.JSONDecodeError:
            pass
        if "," in stripped or stripped.startswith(("http://", "https://", "*")):
            items = [item.strip() for item in stripped.split(",") if item.strip()]
            out[k] = json.dumps(items)
    return out


def prepare_execution_plan(
    blueprint: ProjectExecutionBlueprint,
    files: dict[str, str],
    *,
    local_images: Optional[set[str]] = None,
    adapter_registry: Optional[ExecutionAdapterRegistry] = None,
) -> dict[str, Any]:
    """Produces a validated, dependency-ordered Layer 2 execution plan from a Layer 1 blueprint."""
    reg = adapter_registry or DEFAULT_EXECUTION_ADAPTERS
    planned: list[PlannedServiceExecution] = []
    global_errors: list[str] = []

    if blueprint.detected_project_type == "unknown" and not blueprint.services:
        global_errors.append("Unsupported or unknown project type: no runnable runtime detected.")

    for svc in blueprint.services:
        rt_key = "static" if svc.project_type == "static" else svc.runtime
        prefix = "" if svc.app_root == "." else f"{svc.app_root}/"
        root_files = {
            (k[len(prefix):] if prefix else k): v
            for k, v in files.items()
            if (svc.app_root == "." and "/" not in k) or (prefix and k.startswith(prefix)) or svc.app_root == "."
        }
        adapter = reg.get(rt_key)
        if adapter is None:
            planned.append(PlannedServiceExecution(
                service_name=svc.name, app_root=svc.app_root, project_type=svc.project_type,
                runtime=rt_key, image=None, image_status="no_pinned_image", support_status="unsupported",
                executable=False, preview_supported=False, container_port=None, port_confirmed=False,
                build_command=None, start_command=None, command_confirmed=False,
                dependencies=DependencyPlan(False, svc.package_manager, None, False, False),
                errors=[f"No execution adapter registered for runtime '{rt_key}'."],
            ))
            continue
        planned_svc = adapter.plan_service(svc, root_files, blueprint, local_images=local_images)
        planned_svc.safe_env = extract_safe_template_env(files, svc.app_root)
        if planned_svc.runtime == "python":
            planned_svc.safe_env = _normalize_pydantic_list_env_vars(planned_svc.safe_env, root_files)
        if planned_svc.container_port and "PORT" not in planned_svc.safe_env:
            planned_svc.safe_env["PORT"] = str(planned_svc.container_port)
        planned.append(planned_svc)

    ordered = _toposort_services(planned, blueprint)
    return {
        "workspace_id": blueprint.workspace_id,
        "workspace_name": blueprint.workspace_name,
        "detected_project_type": blueprint.detected_project_type,
        "startup_order": [s.service_name for s in ordered],
        "services": [s.to_dict() for s in ordered],
        "errors": global_errors,
        "unsupported_or_ambiguous": [u.model_dump() for u in blueprint.unsupported_or_ambiguous],
    }
