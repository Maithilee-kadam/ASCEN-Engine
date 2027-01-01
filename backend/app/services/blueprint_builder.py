"""Layer 1: Project Execution Blueprint builder.

Orchestrates extensible `DetectorRegistry` detectors, multi-root discovery,
Docker Compose / API dependency graph construction, and strict separation of
confirmed facts from inferred values. Never executes code or leaks secrets.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

import yaml

from app.sandbox.runtime_registry import RUNTIME_REGISTRY, get_runtime_spec
from app.schemas.blueprint import (
    ApplicationRoot,
    DependencyGraph,
    DependencyGraphEdge,
    DependencyGraphNode,
    EntryPointInfo,
    EvidenceItem,
    ExpectedPort,
    PreviewCapability,
    ProjectExecutionBlueprint,
    RuntimeRequirement,
    ServiceCommand,
    ServiceDefinition,
    TechnologyDetection,
    UnsupportedComponent,
)
from app.services.project_detectors import (
    DEFAULT_DETECTOR_REGISTRY,
    DetectionContext,
    DetectorRegistry,
    sanitize_files_for_detection,
)

_MANIFEST_MARKERS: frozenset[str] = frozenset({
    "package.json", "pyproject.toml", "requirements.txt", "setup.py", "pipfile",
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
    "go.mod", "cargo.toml", "composer.json", "gemfile", "pubspec.yaml",
    "cmakelists.txt", "makefile", "angular.json", "dockerfile",
    "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
})

_COMPOSE_NAMES: tuple[str, ...] = (
    "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
)

_DB_IMAGE_MARKERS: dict[str, str] = {
    "postgres": "postgresql",
    "mysql": "mysql",
    "mariadb": "mysql",
    "mongo": "mongodb",
    "redis": "redis",
    "sqlite": "sqlite",
}

_VITE_PORT_RE = re.compile(r"""server\s*:\s*\{[^}]*port\s*:\s*(\d{2,5})""", re.DOTALL)
_PROP_PORT_RE = re.compile(r"""(?:server\.port\s*=|port\s*:\s*|SERVER_PORT\s*=|--port\s+)(\d{2,5})""", re.IGNORECASE)


def _discover_app_roots(files: dict[str, str]) -> list[str]:
    roots: set[str] = set()
    for rel in sorted(files.keys()):
        fn = Path(rel).name.lower()
        if fn in _MANIFEST_MARKERS or fn.endswith((".csproj", ".sln")):
            parent = Path(rel).parent.as_posix()
            roots.add(parent if parent else ".")
    if not roots:
        # Check for standalone static HTML or root-level source files
        for rel in sorted(files.keys()):
            if Path(rel).name.lower() == "index.html":
                parent = Path(rel).parent.as_posix()
                roots.add(parent if parent else ".")
        if not roots and files:
            roots.add(".")
    return sorted(roots)


def _slice_root_files(files: dict[str, str], app_root: str, all_roots: list[str]) -> dict[str, str]:
    """Slices files belonging to `app_root`, excluding nested child app roots."""
    prefix = "" if app_root == "." else f"{app_root}/"
    child_prefixes = [
        (f"{r}/" if r != "." else "")
        for r in all_roots
        if r != app_root and (app_root == "." or r.startswith(f"{app_root}/"))
    ]
    out: dict[str, str] = {}
    for rel, content in files.items():
        if prefix and not rel.startswith(prefix):
            continue
        sub = rel[len(prefix):] if prefix else rel
        if any(rel.startswith(cp) for cp in child_prefixes if cp):
            continue
        out[sub] = content
    return out


def _classify_root_project_type(detections: list[TechnologyDetection]) -> str:
    cats = {d.category for d in detections}
    names = {d.name for d in detections}
    if "mobile_framework" in cats:
        return "mobile"
    if "desktop_framework" in cats:
        return "desktop"
    if "data_science" in cats:
        return "data_science"
    if "ai_ml" in cats:
        return "ai_ml"
    has_fe = "frontend_framework" in cats
    has_be = "backend_framework" in cats
    if has_fe and has_be:
        return "fullstack"
    if has_fe:
        return "static" if names == {"static-html"} else "frontend"
    if has_be:
        return "backend"
    if "cli" in cats:
        return "cli"
    if "library" in cats:
        return "library"
    if "language" in cats or "runtime" in cats:
        # Check if it's a container-only root or general code
        return "library"
    if "container" in cats:
        return "container"
    return "unknown"


def _pick_runtime_for_detections(detections: list[TechnologyDetection]) -> str:
    names = {d.name for d in detections}
    if "flutter" in names or "dart" in names:
        return "flutter"
    if "android" in names:
        return "android"
    if "data_science" in names:
        return "data_science"
    if "dotnet" in names or "csharp" in names:
        return "dotnet"
    if "spring-boot" in names or "maven" in names or "java" in names:
        return "gradle" if ("gradle" in names and "maven" not in names) else "java"
    if "node" in names or "typescript" in names or "javascript" in names:
        return "node"
    if "python3" in names or "python" in names:
        return "python"
    if "go" in names:
        return "go"
    if "rust" in names:
        return "rust"
    if "php" in names:
        return "php"
    if "ruby" in names:
        return "ruby"
    if "c" in names or "cpp" in names or "cmake" in names or "make" in names:
        return "c_cpp"
    return "unknown"


def _extract_ports_and_commands(
    app_root: str,
    svc_name: str,
    root_files: dict[str, str],
    detections: list[TechnologyDetection],
    legacy_services: list[dict[str, Any]],
) -> tuple[list[ExpectedPort], list[ServiceCommand]]:
    ports: list[ExpectedPort] = []
    cmds: list[ServiceCommand] = []
    seen_ports: set[tuple[int, str]] = set()

    def add_port(port: int, source: str, confirmed: bool) -> None:
        if 1 <= port <= 65535 and (port, source) not in seen_ports:
            seen_ports.add((port, source))
            ports.append(ExpectedPort(port=port, service=svc_name, source=source, confirmed=confirmed))

    # Reuse discovered commands from legacy service discovery when matching subdir
    for ls in legacy_services:
        if ls.get("subdir") == app_root:
            for c in ls.get("commands") or []:
                cmds.append(ServiceCommand(
                    stage=c["stage"],
                    command=c["command"],
                    requires_network=bool(c.get("requires_network", False)),
                    confirmed=True,
                    source=c.get("source", ""),
                ))

    # Confirmed config ports
    for cfg in ("vite.config.js", "vite.config.ts", "vite.config.mjs"):
        if cfg in root_files:
            m = _VITE_PORT_RE.search(root_files[cfg])
            full_cfg = cfg if app_root == "." else f"{app_root}/{cfg}"
            if m:
                add_port(int(m.group(1)), full_cfg, True)
            else:
                add_port(5173, f"{full_cfg} (default Vite)", False)

    for rel, content in root_files.items():
        low = rel.lower()
        full = rel if app_root == "." else f"{app_root}/{rel}"
        if low.endswith((".properties", ".yml", ".yaml")) and "compose" not in low:
            m = _PROP_PORT_RE.search(content)
            if m:
                add_port(int(m.group(1)), full, True)

    names_tech = {d.name for d in detections}
    if not ports:
        if "fastapi" in names_tech:
            add_port(8000, "fastapi default", False)
        elif "django" in names_tech:
            add_port(8000, "django default", False)
        elif "flask" in names_tech:
            add_port(5000, "flask default", False)
        elif "spring-boot" in names_tech:
            add_port(8080, "spring-boot default", False)
        elif "vite" in names_tech:
            add_port(5173, "vite default", False)
        elif "nextjs" in names_tech or "angular" in names_tech:
            add_port(4200 if "angular" in names_tech else 3000, "framework default", False)
        elif "express" in names_tech:
            add_port(3000, "express default", False)
        elif "static-html" in names_tech:
            add_port(8080, "static HTTP server", False)

    # Add inferred startup commands if none were discovered from package.json/pom.xml
    stages = {c.stage for c in cmds}
    if "start" not in stages and "dev" not in stages:
        if "fastapi" in names_tech:
            cmds.append(ServiceCommand(stage="start", command="python -m uvicorn main:app --host 0.0.0.0 --port 8000", confirmed=False, source="inferred from fastapi"))
        elif "django" in names_tech and "manage.py" in root_files:
            cmds.append(ServiceCommand(stage="start", command="python manage.py runserver 0.0.0.0:8000", confirmed=False, source="inferred from manage.py"))
        elif "flask" in names_tech:
            cmds.append(ServiceCommand(stage="start", command="python -m flask run --host 0.0.0.0 --port 5000", confirmed=False, source="inferred from flask"))
        elif "go" in names_tech and "main.go" in root_files:
            cmds.append(ServiceCommand(stage="start", command="go run .", confirmed=False, source="inferred from main.go"))
        elif "rust" in names_tech and "src/main.rs" in root_files:
            cmds.append(ServiceCommand(stage="start", command="cargo run", confirmed=False, source="inferred from src/main.rs"))
        elif "laravel" in names_tech and "artisan" in root_files:
            cmds.append(ServiceCommand(stage="start", command="php artisan serve --host=0.0.0.0 --port=8000", confirmed=False, source="inferred from artisan"))
        elif "aspnetcore" in names_tech:
            cmds.append(ServiceCommand(stage="start", command="dotnet run", confirmed=False, source="inferred from .csproj"))

    return ports, cmds


def _parse_compose_graph(
    files: dict[str, str],
    nodes: dict[str, DependencyGraphNode],
    edges: list[DependencyGraphEdge],
    expected_ports: list[ExpectedPort],
    unsupported: list[UnsupportedComponent],
) -> bool:
    has_compose = False
    for rel, content in sorted(files.items()):
        if Path(rel).name.lower() not in _COMPOSE_NAMES:
            continue
        has_compose = True
        try:
            data = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            unsupported.append(UnsupportedComponent(
                component=rel,
                reason=f"Malformed Docker Compose YAML: {exc}",
                status="malformed",
                files=[rel],
            ))
            continue
        if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
            continue

        for svc_name, svc_cfg in data["services"].items():
            if not isinstance(svc_cfg, dict):
                continue
            img = str(svc_cfg.get("image") or "").lower()
            db_kind = next((db for k, db in _DB_IMAGE_MARKERS.items() if k in img), None)
            node_kind = "database" if db_kind else "service"
            build_ctx = "."
            if isinstance(svc_cfg.get("build"), str):
                build_ctx = svc_cfg["build"].lstrip("./") or "."
            elif isinstance(svc_cfg.get("build"), dict) and svc_cfg["build"].get("context"):
                build_ctx = str(svc_cfg["build"]["context"]).lstrip("./") or "."

            nodes.setdefault(svc_name, DependencyGraphNode(
                id=svc_name,
                name=db_kind or svc_name,
                kind=node_kind,
                app_root=build_ctx,
            ))

            for p_entry in svc_cfg.get("ports") or []:
                m = re.match(r"^(?:[\d.]+:)?(\d{2,5}):(\d{2,5})", str(p_entry).strip())
                if m:
                    expected_ports.append(ExpectedPort(
                        port=int(m.group(2)),
                        service=svc_name,
                        source=rel,
                        confirmed=True,
                    ))

            deps = svc_cfg.get("depends_on") or []
            dep_names = list(deps.keys()) if isinstance(deps, dict) else ([str(d) for d in deps] if isinstance(deps, list) else [])
            for dep in dep_names:
                nodes.setdefault(dep, DependencyGraphNode(id=dep, name=dep, kind="service", app_root="."))
                edges.append(DependencyGraphEdge(
                    source=svc_name,
                    target=dep,
                    kind="compose_depends_on",
                    evidence=f"{rel}: services.{svc_name}.depends_on -> {dep}",
                ))
    return has_compose


def build_project_execution_blueprint(
    files: dict[str, str],
    *,
    workspace_id: Optional[str] = None,
    workspace_name: str = "project",
    local_images: Optional[set[str]] = None,
    legacy_services: Optional[list[dict[str, Any]]] = None,
    entry_points: Optional[list[dict[str, str]]] = None,
    api_map: Optional[dict[str, Any]] = None,
    profile_databases: Optional[list[str]] = None,
    registry: Optional[DetectorRegistry] = None,
) -> ProjectExecutionBlueprint:
    """Builds a structured, validated Layer 1 Project Execution Blueprint."""
    clean_files = sanitize_files_for_detection(files)
    reg = registry or DEFAULT_DETECTOR_REGISTRY
    app_roots_paths = _discover_app_roots(clean_files)

    all_detections: list[TechnologyDetection] = []
    malformed_items: list[UnsupportedComponent] = []
    app_roots: list[ApplicationRoot] = []
    services_out: list[ServiceDefinition] = []
    all_expected_ports: list[ExpectedPort] = []
    all_startup_cmds: list[ServiceCommand] = []
    unsupported_out: list[UnsupportedComponent] = []
    confirmed_facts: list[str] = []
    inferred_values: list[str] = []

    ep_objects = [
        EntryPointInfo(
            path=ep["path"],
            kind=ep["kind"],
            app_root=(Path(ep["path"]).parent.as_posix() or ".") if "." not in app_roots_paths else ".",
            evidence=ep.get("evidence", ""),
        )
        for ep in (entry_points or [])
    ]

    for root_path in app_roots_paths:
        root_files = _slice_root_files(clean_files, root_path, app_roots_paths)
        ctx = DetectionContext(app_root=root_path, root_files=root_files, all_files=clean_files)
        detections = reg.run_all(ctx)
        all_detections.extend(detections)
        malformed_items.extend(ctx.malformed_items)

        root_type = _classify_root_project_type(detections)
        svc_name = Path(root_path).name if root_path != "." else workspace_name
        manifests = sorted(
            (p if root_path == "." else f"{root_path}/{p}")
            for p in root_files
            if Path(p).name.lower() in _MANIFEST_MARKERS or p.lower().endswith((".csproj", ".sln"))
        )
        root_eps = [
            ep.path for ep in ep_objects
            if (root_path == "." and "/" not in ep.path) or (root_path != "." and ep.path.startswith(f"{root_path}/")) or (root_path == "." and len(app_roots_paths) == 1)
        ]

        tech_names = sorted({d.name for d in detections})
        fw_names = sorted({
            d.name for d in detections
            if d.category in ("frontend_framework", "backend_framework", "mobile_framework", "desktop_framework")
        })
        app_roots.append(ApplicationRoot(
            path=root_path,
            name=svc_name,
            project_type=root_type,
            technologies=tech_names,
            frameworks=fw_names,
            entry_points=root_eps,
            manifests=manifests,
        ))

        rt_id = _pick_runtime_for_detections(detections)
        if rt_id != "unknown":
            spec = get_runtime_spec(rt_id)
            rt_image = spec.image
            rt_support = spec.support_status
        else:
            rt_image = None
            rt_support = "unknown"

        pm = next((d.name for d in detections if d.category == "package_manager"), None)
        bs = next((d.name for d in detections if d.category == "build_system"), None)
        ports, cmds = _extract_ports_and_commands(root_path, svc_name, root_files, detections, legacy_services or [])
        all_expected_ports.extend(ports)
        all_startup_cmds.extend(cmds)

        # Check if this root has only unknown files
        if not detections:
            sample_files = sorted(root_files.keys())[:10]
            unsupported_out.append(UnsupportedComponent(
                component=svc_name,
                reason="No recognized language, framework, or build manifest detected.",
                status="unknown",
                files=[f if root_path == "." else f"{root_path}/{f}" for f in sample_files],
            ))
        elif rt_support in ("partially_supported", "unsupported"):
            unsupported_out.append(UnsupportedComponent(
                component=rt_id,
                reason=f"Runtime '{rt_id}' is {rt_support} for sandboxed execution.",
                status="unsupported" if rt_support == "unsupported" else "partially_detected",
                files=manifests,
            ))

        # Add service definition for non-container-only roots (or if it's the only root)
        if detections:
            svc_ev = [ev for d in detections for ev in d.evidence[:1]]
            matching_ls = next((ls for ls in (legacy_services or []) if ls.get("subdir") == root_path), None)
            services_out.append(ServiceDefinition(
                name=svc_name,
                app_root=root_path,
                project_type=root_type,
                runtime=rt_id,
                image=rt_image,
                support_status=rt_support,
                manifests=manifests,
                package_manager=pm,
                build_system=bs,
                lockfile_present=bool(matching_ls.get("lockfile_present")) if matching_ls else False,
                network_needed_for_install=bool(matching_ls.get("network_needed_for_install")) if matching_ls else False,
                ports=sorted({p.port for p in ports}),
                startup_commands=cmds,
                entry_points=root_eps,
                evidence=svc_ev,
            ))

    unsupported_out.extend(malformed_items)

    # Dependency Graph
    nodes: dict[str, DependencyGraphNode] = {
        svc.app_root: DependencyGraphNode(
            id=svc.app_root,
            name=svc.name,
            kind=svc.project_type if svc.project_type != "unknown" else "service",
            app_root=svc.app_root,
        )
        for svc in services_out
    }
    edges: list[DependencyGraphEdge] = []
    has_compose = _parse_compose_graph(clean_files, nodes, edges, all_expected_ports, unsupported_out)

    # Link frontend -> backend via API map
    for lk in (api_map or {}).get("links") or []:
        fe_file = lk.get("frontend_file", "")
        be_file = lk.get("backend_file", "")
        fe_root = next((r.path for r in app_roots if r.path != "." and fe_file.startswith(f"{r.path}/")), ".")
        be_root = next((r.path for r in app_roots if r.path != "." and be_file.startswith(f"{r.path}/")), ".")
        if fe_root != be_root and fe_root in nodes and be_root in nodes:
            edges.append(DependencyGraphEdge(
                source=fe_root,
                target=be_root,
                kind="api_call",
                evidence=f"{fe_file} -> {be_file} ({lk.get('frontend_path', '')})",
            ))

    # Add detected databases as nodes
    for db in (profile_databases or []):
        db_id = f"db:{db}"
        nodes.setdefault(db_id, DependencyGraphNode(id=db_id, name=db, kind="database", app_root="."))
        for svc in services_out:
            if svc.project_type in ("backend", "fullstack"):
                edges.append(DependencyGraphEdge(
                    source=svc.app_root,
                    target=db_id,
                    kind="database",
                    evidence=f"Database driver/config marker for {db}",
                ))

    # Overall detected_project_type
    svc_types = {s.project_type for s in services_out if s.project_type not in ("unknown", "container")}
    if len(services_out) > 1 and len(svc_types) >= 1:
        if has_compose and len(services_out) >= 2:
            overall_type = "microservices" if len(svc_types) > 2 else "monorepo"
        else:
            overall_type = "monorepo"
    elif has_compose and not svc_types:
        overall_type = "microservices"
    elif svc_types:
        overall_type = next(iter(svc_types))
    else:
        overall_type = "unknown"

    # Runtime requirements
    rt_reqs: list[RuntimeRequirement] = []
    seen_rts: set[str] = set()
    for d in all_detections:
        if d.category == "runtime" or d.name in RUNTIME_REGISTRY:
            rt_key = d.name
            if rt_key in seen_rts:
                continue
            seen_rts.add(rt_key)
            try:
                spec = get_runtime_spec(rt_key)
                img_status = "no_pinned_image" if not spec.image else (
                    "unknown" if local_images is None else ("present" if spec.image in local_images else "missing")
                )
                rt_reqs.append(RuntimeRequirement(
                    runtime=spec.id,
                    version=d.version,
                    source=d.evidence[0].file if d.evidence else "",
                    support_status=spec.support_status,
                    image=spec.image,
                    image_status=img_status,
                    confirmed=d.status == "confirmed",
                ))
            except ValueError:
                pass

    # Preview capability
    fe_ports = [p.port for p in all_expected_ports if any(s.name == p.service and s.project_type in ("frontend", "fullstack", "static") for s in services_out)]
    be_ports = [p.port for p in all_expected_ports if any(s.name == p.service and s.project_type == "backend" for s in services_out)]
    confirmed_ports = sorted({p.port for p in all_expected_ports if p.confirmed})
    if any(s.project_type == "static" for s in services_out):
        preview = PreviewCapability(supported=True, mode="static", reason="Static HTML entry point detected.", confirmed_ports=confirmed_ports)
    elif fe_ports or any(s.project_type in ("frontend", "fullstack") for s in services_out):
        preview = PreviewCapability(supported=True, mode="web", reason="Web frontend framework detected.", confirmed_ports=confirmed_ports)
    elif be_ports or any(s.project_type == "backend" for s in services_out):
        preview = PreviewCapability(supported=True, mode="api", reason="Backend HTTP API service detected.", confirmed_ports=confirmed_ports)
    else:
        preview = PreviewCapability(supported=False, mode="none", reason="No web or API preview target detected.", confirmed_ports=[])

    # Confidence calculation
    if not clean_files:
        confidence = 0.0
    elif not all_detections:
        confidence = 0.15
    else:
        avg_conf = sum(d.confidence for d in all_detections) / len(all_detections)
        penalty = 0.1 * min(len(malformed_items), 3)
        confidence = round(max(0.1, min(1.0, avg_conf - penalty)), 2)
    conf_level = "high" if confidence >= 0.8 else ("medium" if confidence >= 0.5 else "low")

    all_evidence = [ev for d in all_detections for ev in d.evidence]
    for d in all_detections:
        msg = f"{d.name} ({d.category}) from {d.evidence[0].file}" if d.evidence else d.name
        if d.status == "confirmed":
            confirmed_facts.append(msg)
        else:
            inferred_values.append(msg)
    for p in all_expected_ports:
        msg = f"Port {p.port} for {p.service} ({p.source})"
        (confirmed_facts if p.confirmed else inferred_values).append(msg)

    return ProjectExecutionBlueprint(
        workspace_id=workspace_id,
        workspace_name=workspace_name,
        detected_project_type=overall_type,
        technologies=all_detections,
        frameworks=sorted({
            d.name for d in all_detections
            if d.category in ("frontend_framework", "backend_framework", "mobile_framework", "desktop_framework")
        }),
        runtime_requirements=rt_reqs,
        package_managers=sorted({d.name for d in all_detections if d.category == "package_manager"}),
        build_systems=sorted({d.name for d in all_detections if d.category == "build_system"}),
        application_roots=app_roots,
        entry_points=ep_objects,
        dependency_graph=DependencyGraph(nodes=list(nodes.values()), edges=edges),
        services=services_out,
        startup_commands=all_startup_cmds,
        expected_ports=all_expected_ports,
        preview_capability=preview,
        detection_confidence=confidence,
        confidence_level=conf_level,  # type: ignore[arg-type]
        evidence=all_evidence[:100],
        confirmed_facts=confirmed_facts[:50],
        inferred_values=inferred_values[:50],
        unsupported_or_ambiguous=unsupported_out,
    )
