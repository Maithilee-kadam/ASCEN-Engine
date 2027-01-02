"""Stage 5.7 — Complete Generated-Project Environment Orchestration.

Coordinates starting, readiness-probing, health-tracking, connecting, and cleanly
shutting down a generated application's required services (frontend, backend,
database, cache, optional supporting services) inside an isolated internal Docker
network.

Design & security invariants:
- Reuses ``DockerSandboxRunner``, ``RUNTIME_REGISTRY``, ``DATABASE_RUNTIME_REGISTRY``,
  and ``build_service_dependency_graph()`` — NO duplicate Docker execution engine.
- Never reads ``.env`` files or exposes credentials/secrets in records or logs.
- Never modifies ``service_manager.py`` interactive workspace approval workflow.
- Preserves UID/GID ``65534:65534``, ``--read-only``, ``--cap-drop ALL``,
  ``no-new-privileges``, ``--ipc none``, CPU/memory/PID limits, restricted tmpfs,
  internal-only ``ascen-ver-<hash>`` networking, zero Docker socket, zero host
  execution fallback, and zero auto-pull.
- Cleanup is idempotent and runs in ``finally`` after success, failure, timeout,
  partial startup, or cancellation.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.sandbox.docker_runner import (
    DockerSandboxRunner,
    SandboxConfig,
    create_subprocess_compat,
    get_docker_semaphore,
    minimal_docker_env,
    redact_secrets,
    resolve_docker_binary,
    run_process_bounded,
    validate_sandbox_command,
)
from app.sandbox.runtime_registry import (
    ALLOWED_CONTAINER_IMAGES,
    ALLOWED_DB_IMAGES,
    ALLOWED_HARDENED_DB_IMAGES,
    get_database_runtime_spec,
    resolve_hardened_db_spec,
)


class ServiceState(str, enum.Enum):
    NOT_STARTED = "NOT_STARTED"
    STARTING = "STARTING"
    READY = "READY"
    FAILED = "FAILED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    NOT_EXECUTED = "NOT_EXECUTED"


_INTERNAL_NET_RE = re.compile(r"^ascen-ver-[a-f0-9]{12,24}$")
_SAFE_ALIAS_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}$")


def _safe_alias(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "-", str(raw or "svc")).strip("-_")[:32]
    if not cleaned or not cleaned[0].isalnum():
        cleaned = "s-" + (cleaned or "svc")[:28]
    return cleaned


def _env_network_name(run_id: str) -> str:
    digest = hashlib.sha256(f"ascen-env-net:{run_id}".encode("utf-8")).hexdigest()[:16]
    return f"ascen-ver-{digest}"


def _is_approved_service_image(image: str, service_type: str) -> bool:
    img = (image or "").strip()
    if not img:
        return False
    if service_type in ("database", "cache"):
        return img in ALLOWED_DB_IMAGES or img in ALLOWED_HARDENED_DB_IMAGES or img in ALLOWED_CONTAINER_IMAGES
    return img in ALLOWED_CONTAINER_IMAGES


def build_hardened_db_docker_args(
    *,
    db_type: str,
    container_name: str,
    network_name: str,
    network_alias: str,
    local_images: Optional[set[str]] = None,
    ephemeral_env: Optional[dict[str, str]] = None,
) -> list[str]:
    """Builds hardened ``docker run -d --rm`` args for a rootless/read-only DB container.

    Accepts ONLY images with ``supports_hardened_non_root=True`` and
    ``supports_read_only_root=True`` (i.e. ``redis:7.2-alpine`` or pre-built local
    ``ascen-hardened-*`` images). Refuses unmodified official postgres/mysql/mongo.
    Enforces: UID 65534:65534, --read-only, --cap-drop ALL, no-new-privileges,
    --ipc none, scoped tmpfs only, zero published host ports, zero Docker socket.
    """
    spec = resolve_hardened_db_spec(db_type, local_images)
    if not spec or not spec.supports_hardened_non_root or not spec.supports_read_only_root:
        raise ValueError(
            f"Database '{db_type}' has no locally available rootless/read-only hardened image."
        )
    if not _INTERNAL_NET_RE.fullmatch(str(network_name or "")):
        raise ValueError(f"Invalid internal verification network name: {network_name!r}")
    if not _SAFE_ALIAS_RE.fullmatch(str(network_alias or "")):
        raise ValueError(f"Invalid DB network alias: {network_alias!r}")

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
        "--network", network_name,
        "--network-alias", network_alias,
    ]
    for tp in spec.tmpfs_paths:
        if tp in ("/var/lib/postgresql/data", "/var/lib/mysql", "/data/db"):
            args.extend(["--tmpfs", f"{tp}:rw,noexec,nosuid,uid=65534,gid=65534,mode=0700,size=128m"])
        else:
            args.extend(["--tmpfs", f"{tp}:rw,noexec,nosuid,uid=65534,gid=65534,mode=0775,size=64m"])
    # Strictly allow only safe internal ephemeral DB config keys (never host secrets)
    for k, v in (ephemeral_env or {}).items():
        ks = str(k).strip()
        if ks in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD", "MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_RANDOM_ROOT_PASSWORD", "MONGO_INITDB_DATABASE"):
            args.extend(["-e", f"{ks}={v}"])
    if any("docker.sock" in str(a).lower() for a in args):
        raise ValueError("Docker socket exposure is strictly forbidden.")
    args.append(spec.pinned_image)
    if spec.id == "redis":
        args.extend([
            "redis-server", "--bind", "0.0.0.0", "--port", str(spec.default_port),
            "--protected-mode", "no", "--dir", "/tmp", "--appendonly", "no", "--save", "", "--daemonize", "no",
        ])
    return args


def build_service_container_docker_args(
    *,
    container_name: str,
    network_name: str,
    network_alias: str,
    image: str,
    command: str,
    workspace_dir: Path,
    workdir: str = "/workspace",
    memory_limit: str = "512m",
    cpu_limit: str = "1.0",
    pids_limit: int = 64,
    service_env: Optional[dict[str, str]] = None,
) -> list[str]:
    """Builds hardened ``docker run -d --rm`` args for a shared-network backend/frontend service."""
    if image not in ALLOWED_CONTAINER_IMAGES:
        raise ValueError(f"Service image '{image}' is not in ALLOWED_CONTAINER_IMAGES.")
    if not _INTERNAL_NET_RE.fullmatch(str(network_name or "")):
        raise ValueError(f"Invalid internal verification network name: {network_name!r}")
    if not _SAFE_ALIAS_RE.fullmatch(str(network_alias or "")):
        raise ValueError(f"Invalid service network alias: {network_alias!r}")
    clean_cmd = validate_sandbox_command(command)

    docker_bin = resolve_docker_binary() or "docker"
    args = [
        docker_bin, "run", "-d", "--rm",
        "--name", container_name,
        "--cpus", str(cpu_limit),
        "--memory", str(memory_limit),
        "--memory-swap", str(memory_limit),
        "--pids-limit", str(int(pids_limit)),
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "--ipc", "none",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",
        "--network", network_name,
        "--network-alias", network_alias,
        "-e", "HOME=/tmp",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-v", f"{workspace_dir.resolve()}:{workdir}:ro",
        "-w", workdir,
    ]
    # Only non-secret internal wiring variables are allowed
    allowed_wiring = {"PORT", "HOST", "VITE_API_URL", "API_URL", "BACKEND_URL", "REDIS_URL", "DB_HOST", "DB_PORT", "DB_NAME", "DATABASE_URL"}
    for k, v in (service_env or {}).items():
        if k in allowed_wiring and "\x00" not in str(v) and "\n" not in str(v):
            args.extend(["-e", f"{k}={v}"])
    if any("docker.sock" in str(a).lower() for a in args):
        raise ValueError("Docker socket exposure is strictly forbidden.")
    args.extend([image, "sh", "-c", clean_cmd])
    return args


def _build_tcp_http_readiness_probe_command(
    *,
    host: str,
    port: int,
    http_path: Optional[str] = None,
    timeout_seconds: int = 20,
) -> str:
    """Pure stdlib Python TCP or HTTP readiness probe for internal-network service checks."""
    import base64

    script = f"""import socket, time, urllib.request
host = {host!r}
port = {int(port)}
path = {http_path!r}
deadline = time.monotonic() + max(2, {int(timeout_seconds)})
last_err = None
while time.monotonic() < deadline:
    try:
        if path:
            req = urllib.request.urlopen(f"http://{{host}}:{{port}}{{path}}", timeout=2.5)
            code = int(getattr(req, 'status', 200))
            if code < 500:
                print(f"READY_HTTP={{code}}")
                raise SystemExit(0)
        else:
            with socket.create_connection((host, port), timeout=2.0):
                print("READY_TCP=1")
                raise SystemExit(0)
    except SystemExit:
        raise
    except Exception as exc:
        last_err = exc
        time.sleep(0.3)
raise SystemExit(f"Readiness probe failed for {{host}}:{{port}}: {{last_err}}")
"""
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return f"python -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""


def _default_startup_command(svc: dict[str, Any]) -> str:
    stype = str(svc.get("service_type") or "")
    rt = str(svc.get("runtime_type") or "").lower()
    if stype == "database" and rt == "sqlite":
        return "python -c \"import sqlite3; print('SQLITE_READY')\""
    if stype in ("database", "cache") and rt == "redis":
        return 'redis-server --bind 0.0.0.0 --port 6379 --protected-mode no --dir /tmp --appendonly no --save "" --daemonize no'
    if stype == "backend":
        if rt in ("fastapi", "python"):
            return "python -m uvicorn main:app --host 0.0.0.0 --port 8000"
        if rt == "flask":
            return "python -m flask run --host 0.0.0.0 --port 8000 --no-reload"
        if rt in ("express", "node"):
            return "node server.js"
        if rt in ("spring_boot", "java"):
            return "java -jar app.jar --server.address=0.0.0.0 --server.port=8080"
    if stype == "frontend":
        return "python -m http.server 5173 --bind 0.0.0.0"
    return "true"


def _default_health_method(svc: dict[str, Any]) -> str:
    stype = str(svc.get("service_type") or "")
    rt = str(svc.get("runtime_type") or "").lower()
    if stype == "database" and rt == "sqlite":
        return "sqlite_ephemeral_crud_rollback"
    if stype in ("database", "cache") and rt == "redis":
        return "resp2_ping_set_get_del"
    if stype == "backend":
        return "http_readiness_and_api_probe"
    if stype == "frontend":
        return "http_static_or_dev_readiness"
    return "process_exit_status"


@dataclass
class ServiceInstanceRecord:
    service_id: str
    service_name: str
    service_type: str  # frontend | backend | database | cache | supporting
    runtime_type: str
    startup_command: str
    runtime_image: str
    dependencies: list[str] = field(default_factory=list)
    required: bool = True
    health_check_method: str = "http_readiness"
    readiness_timeout_seconds: int = 30
    state: ServiceState = ServiceState.NOT_STARTED
    exit_code: Optional[int] = None
    error_summary: Optional[str] = None
    container_ref: Optional[str] = None
    cleanup_result: str = "not_needed"
    duration_ms: int = 0
    internal_url: Optional[str] = None
    skip_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "service_id": self.service_id,
            "service_name": self.service_name,
            "service_type": self.service_type,
            "runtime_type": self.runtime_type,
            "startup_command": redact_secrets(self.startup_command)[:240],
            "runtime_image": self.runtime_image,
            "dependencies": list(self.dependencies),
            "required": bool(self.required),
            "health_check_method": self.health_check_method,
            "readiness_timeout_seconds": int(self.readiness_timeout_seconds),
            "state": self.state.value,
            "exit_code": self.exit_code,
            "error_summary": redact_secrets(self.error_summary)[:300] if self.error_summary else None,
            "container_ref": self.container_ref,
            "cleanup_result": self.cleanup_result,
            "duration_ms": int(self.duration_ms),
            "internal_url": self.internal_url,
            "skip_reason": redact_secrets(self.skip_reason)[:300] if self.skip_reason else None,
        }


def validate_service_graph(graph: dict[str, Any]) -> dict[str, Any]:
    """Validates dependency graph integrity, allowlisted images, and startup commands."""
    errors: list[str] = []
    if graph.get("circular_dependencies"):
        errors.append(f"Circular service dependency detected: {', '.join(graph['circular_dependencies'])}")
    if graph.get("missing_dependencies"):
        errors.append(f"Missing required service dependency: {'; '.join(graph['missing_dependencies'])}")

    for svc in (graph.get("services") or []):
        sid = str(svc.get("service_id") or "service")
        stype = str(svc.get("service_type") or "supporting")
        img = str(svc.get("container_image") or "")
        if img and not _is_approved_service_image(img, stype):
            errors.append(f"Service '{sid}' references unallowlisted image '{img}'.")
        cmd = str(svc.get("startup_command") or _default_startup_command(svc))
        try:
            validate_sandbox_command(cmd)
        except Exception as exc:
            errors.append(f"Service '{sid}' has unsafe startup command: {exc}")

    return {"valid": not errors, "errors": errors}


class EnvironmentCleanupHandle:
    """Idempotent cleanup coordinator for containers, internal network, and temp resources."""

    def __init__(
        self,
        *,
        network_name: Optional[str] = None,
        temp_dirs: Optional[list[Path]] = None,
        temp_files: Optional[list[Path]] = None,
    ) -> None:
        self.network_name = network_name
        self.container_refs: list[str] = []
        self.temp_dirs: list[Path] = list(temp_dirs or [])
        self.temp_files: list[Path] = list(temp_files or [])
        self._cleaned = False
        self.summary: dict[str, Any] = {
            "already_cleaned": False,
            "containers_removed": 0,
            "network_removed": False,
            "temp_dirs_removed": 0,
            "temp_files_removed": 0,
            "errors": [],
        }

    def track_container(self, ref: str) -> None:
        if ref and ref not in self.container_refs:
            self.container_refs.append(ref)

    async def cleanup(self) -> dict[str, Any]:
        if self._cleaned:
            return {**self.summary, "already_cleaned": True}
        docker_bin = resolve_docker_binary()
        errors: list[str] = []
        removed_containers = 0
        # Stop dependents in reverse startup order
        for cref in reversed(self.container_refs):
            if not docker_bin:
                break
            try:
                async with get_docker_semaphore():
                    proc = await create_subprocess_compat(
                        docker_bin, "rm", "-f", cref,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        env=minimal_docker_env(),
                    )
                    await run_process_bounded(proc, timeout_seconds=8)
                removed_containers += 1
            except Exception as exc:
                errors.append(f"container:{cref}:{type(exc).__name__}")

        net_removed = False
        if self.network_name and docker_bin and _INTERNAL_NET_RE.fullmatch(self.network_name):
            try:
                async with get_docker_semaphore():
                    proc = await create_subprocess_compat(
                        docker_bin, "network", "rm", self.network_name,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        env=minimal_docker_env(),
                    )
                    await run_process_bounded(proc, timeout_seconds=10)
                    net_removed = proc.returncode == 0
            except Exception as exc:
                errors.append(f"network:{type(exc).__name__}")

        removed_files = 0
        for fp in self.temp_files:
            try:
                if fp.exists() and "ascen_engine.db" not in str(fp):
                    fp.unlink()
                    removed_files += 1
            except Exception as exc:
                errors.append(f"file:{type(exc).__name__}")

        removed_dirs = 0
        for dp in self.temp_dirs:
            try:
                if dp.exists() and dp.is_dir():
                    shutil.rmtree(dp, ignore_errors=True)
                    removed_dirs += 1
            except Exception as exc:
                errors.append(f"dir:{type(exc).__name__}")

        self._cleaned = True
        self.summary = {
            "already_cleaned": False,
            "containers_removed": removed_containers,
            "network_removed": net_removed,
            "temp_dirs_removed": removed_dirs,
            "temp_files_removed": removed_files,
            "errors": errors[:10],
        }
        return dict(self.summary)


class GeneratedEnvironmentOrchestrator:
    """Unified Stage 5.7 generated-project environment orchestrator."""

    def __init__(self, runner: Optional[DockerSandboxRunner] = None) -> None:
        self.runner = runner or DockerSandboxRunner()

    def discover_environment(self, files: dict[str, str], profile: Any) -> dict[str, Any]:
        """Discovers services & dependency graph without ever reading .env files."""
        from app.sandbox.universal_verifier import build_service_dependency_graph

        safe_files = {
            p: c for p, c in files.items()
            if not re.search(r"(?:^|/)\.env(?:\.|$)", p.replace("\\", "/"), re.IGNORECASE)
            or p.lower().endswith((".env.example", ".env.sample", ".env.template"))
        }
        return build_service_dependency_graph(safe_files, profile)

    async def _create_internal_network(self, network_name: str, run_id: str) -> bool:
        docker_bin = resolve_docker_binary()
        if not docker_bin or not _INTERNAL_NET_RE.fullmatch(network_name):
            return False
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "network", "create", "--driver", "bridge", "--internal",
                    "--label", "ascen.managed=true",
                    "--label", "ascen.purpose=env_orchestration",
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

    def _local_images(self) -> set[str]:
        fn = getattr(self.runner, "list_local_images", None)
        if callable(fn):
            res = fn()
            if isinstance(res, set):
                return res
        return set()

    async def _start_detached_container(self, args: list[str], *, timeout_seconds: int = 15) -> tuple[bool, str, Optional[int]]:
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return False, "Docker CLI unavailable.", None
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                out_b, err_b = await run_process_bounded(proc, timeout_seconds=timeout_seconds)
                if proc.returncode == 0:
                    return True, out_b.decode("utf-8", errors="replace").strip()[:16], 0
                return False, redact_secrets(err_b.decode("utf-8", errors="replace"))[:300], proc.returncode
            except Exception as exc:
                return False, redact_secrets(str(exc))[:300], None

    async def orchestrate(
        self,
        *,
        user_id: str,
        files: dict[str, str],
        profile: Any,
        workspace_dir: Optional[Path] = None,
        readiness_timeout_seconds: int = 30,
        cancel_event: Optional[asyncio.Event] = None,
        owns_workspace_dir: bool = False,
        temp_db_files: Optional[list[Path]] = None,
        runtime_stage_status: str = "NOT EXECUTED",
        api_stage_status: str = "NOT EXECUTED",
        build_stage_status: str = "NOT EXECUTED",
        orchestrate_live: bool = False,
        run_browser_e2e: bool = False,
    ) -> dict[str, Any]:
        """Validates, orchestrates startup in dependency order, checks connectivity, and cleans up."""
        t0 = time.monotonic()
        run_id = uuid.uuid4().hex[:12]
        graph = self.discover_environment(files, profile)
        validation = validate_service_graph(graph)

        svc_by_id = {s["service_id"]: s for s in (graph.get("services") or [])}
        deps_by_id: dict[str, list[str]] = {sid: [] for sid in svc_by_id}
        for e in (graph.get("edges") or []):
            if e.get("source") in deps_by_id and e.get("target") in svc_by_id:
                deps_by_id[e["source"]].append(e["target"])

        cleanup_handle = EnvironmentCleanupHandle(
            network_name=None,
            temp_dirs=[workspace_dir] if (owns_workspace_dir and workspace_dir is not None) else [],
            temp_files=list(temp_db_files or []),
        )

        def _make_record(sid: str, state: ServiceState, *, err: Optional[str] = None, skip: Optional[str] = None) -> ServiceInstanceRecord:
            s = svc_by_id[sid]
            return ServiceInstanceRecord(
                service_id=sid,
                service_name=str(s.get("service_name") or sid),
                service_type=str(s.get("service_type") or "supporting"),
                runtime_type=str(s.get("runtime_type") or "unknown"),
                startup_command=str(s.get("startup_command") or _default_startup_command(s)),
                runtime_image=str(s.get("container_image") or ""),
                dependencies=sorted(deps_by_id.get(sid, [])),
                required=bool(s.get("required", True)),
                health_check_method=_default_health_method(s),
                readiness_timeout_seconds=readiness_timeout_seconds,
                state=state,
                error_summary=err,
                skip_reason=skip,
            )

        if not validation["valid"]:
            err_str = "; ".join(validation["errors"])[:400]
            records = [_make_record(sid, ServiceState.NOT_EXECUTED, err=err_str, skip="Invalid service graph.") for sid in svc_by_id]
            cleanup_summary = await cleanup_handle.cleanup()
            return {
                "run_id": run_id,
                "status": "FAILED",
                "internal_network": None,
                "startup_order": list(graph.get("startup_order") or []),
                "validation_errors": validation["errors"],
                "services": [r.to_dict() for r in records],
                "frontend_backend_connectivity": "NOT EXECUTED",
                "cancelled": False,
                "cleanup_summary": cleanup_summary,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "error_summary": err_str,
            }

        avail = self.runner.detect_availability()
        docker_ok = bool(avail.get("available"))
        if not docker_ok or workspace_dir is None:
            reason = (
                f"{avail.get('reason', 'Docker daemon unavailable.')} "
                "Environment orchestration was NOT executed on the host."
                if not docker_ok
                else "No isolated workspace directory provided for environment orchestration."
            )
            records = [_make_record(sid, ServiceState.NOT_EXECUTED, skip=reason) for sid in (graph.get("startup_order") or list(svc_by_id.keys()))]
            cleanup_summary = await cleanup_handle.cleanup()
            return {
                "run_id": run_id,
                "status": "NOT EXECUTED",
                "internal_network": None,
                "startup_order": list(graph.get("startup_order") or []),
                "validation_errors": [],
                "services": [r.to_dict() for r in records],
                "frontend_backend_connectivity": "NOT EXECUTED",
                "cancelled": False,
                "cleanup_summary": cleanup_summary,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "error_summary": reason,
            }

        internal_net: Optional[str] = None
        records_by_id: dict[str, ServiceInstanceRecord] = {}
        cancelled = False
        fe_be_conn = "NOT APPLICABLE"
        browser_e2e_result: Optional[dict[str, Any]] = None
        service_urls: dict[str, str] = {}
        local_images = self._local_images()

        try:
            cand_net = _env_network_name(run_id)
            if await self._create_internal_network(cand_net, run_id):
                internal_net = cand_net
                cleanup_handle.network_name = cand_net

            for sid in (graph.get("startup_order") or []):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    records_by_id[sid] = _make_record(sid, ServiceState.NOT_EXECUTED, skip="Environment orchestration cancelled.")
                    continue

                svc = svc_by_id[sid]
                deps = sorted(deps_by_id.get(sid, []))
                failed_req_dep = next(
                    (d for d in deps if svc_by_id[d].get("required", True) and records_by_id.get(d) and records_by_id[d].state == ServiceState.FAILED),
                    None,
                )
                unexec_req_dep = next(
                    (d for d in deps if svc_by_id[d].get("required", True) and records_by_id.get(d) and records_by_id[d].state == ServiceState.NOT_EXECUTED),
                    None,
                )
                if failed_req_dep:
                    records_by_id[sid] = _make_record(
                        sid, ServiceState.NOT_EXECUTED,
                        skip=f"Blocked because required upstream service '{failed_req_dep}' failed.",
                    )
                    continue
                if unexec_req_dep and svc.get("service_type") in ("backend", "frontend"):
                    records_by_id[sid] = _make_record(
                        sid, ServiceState.NOT_EXECUTED,
                        skip=f"Blocked because required upstream service '{unexec_req_dep}' was NOT EXECUTED.",
                    )
                    continue

                rec = _make_record(sid, ServiceState.STARTING)
                s_t0 = time.monotonic()
                alias = _safe_alias(rec.service_name)
                stype = rec.service_type
                rt = rec.runtime_type.lower()

                if stype in ("database", "cache"):
                    db_spec = get_database_runtime_spec(rt)
                    if rt == "sqlite":
                        # Ephemeral SQLite readiness check inside hardened python:3.12-slim
                        probe = (
                            "python -c \"import sqlite3; c=sqlite3.connect(':memory:'); "
                            "c.execute('CREATE TABLE _e(id INT)'); c.execute('INSERT INTO _e VALUES (1)'); "
                            "c.rollback(); c.close(); print('ENV_SQLITE_OK')\""
                        )
                        try:
                            res = await asyncio.wait_for(
                                self.runner.execute_in_sandbox(
                                    user_id=user_id,
                                    workspace_dir=workspace_dir,
                                    config=SandboxConfig(
                                        image="python:3.12-slim",
                                        command=["sh", "-c", probe],
                                        allow_network=False,
                                        read_only_root=True,
                                        timeout_seconds=readiness_timeout_seconds,
                                        internal_network_name=internal_net,
                                        network_alias=alias,
                                    ),
                                ),
                                timeout=readiness_timeout_seconds + 2,
                            )
                            rec.exit_code = res.exit_code
                            if res.status == "passed":
                                rec.state = ServiceState.READY
                                rec.internal_url = "sqlite://:ephemeral:"
                                rec.cleanup_result = "cleaned"
                            else:
                                rec.state = ServiceState.FAILED
                                rec.error_summary = redact_secrets(str(res.error_message or res.stderr or "SQLite startup failed."))[:300]
                                rec.cleanup_result = "cleaned"
                        except asyncio.TimeoutError:
                            rec.state = ServiceState.FAILED
                            rec.error_summary = f"SQLite readiness timed out after {readiness_timeout_seconds}s."
                            rec.cleanup_result = "cleaned"
                    elif not (resolve_hardened_db_spec(rt, local_images) and resolve_hardened_db_spec(rt, local_images).supports_hardened_non_root):
                        db_spec = get_database_runtime_spec(rt)
                        rec.state = ServiceState.NOT_EXECUTED
                        rec.skip_reason = (
                            db_spec.limitation_reason
                            if db_spec and db_spec.limitation_reason
                            else f"Database '{rt}' cannot run under hardened non-root/read-only sandbox."
                        )
                    elif not internal_net or (resolve_hardened_db_spec(rt, local_images).pinned_image not in local_images):
                        eff_spec = resolve_hardened_db_spec(rt, local_images)
                        rec.state = ServiceState.NOT_EXECUTED
                        rec.skip_reason = (
                            f"Pinned image '{eff_spec.pinned_image}' is not present locally (no auto-pull)."
                            if eff_spec and eff_spec.pinned_image not in local_images
                            else "Internal isolated Docker network could not be created."
                        )
                    elif rt != "redis":
                        # Pre-built hardened rootless postgres/mysql/mongo container launch + TCP readiness
                        eff_spec = resolve_hardened_db_spec(rt, local_images)
                        cname = f"ascen-db-{rt}-{run_id}"
                        db_args = build_hardened_db_docker_args(
                            db_type=rt,
                            container_name=cname,
                            network_name=internal_net,
                            network_alias=alias,
                            local_images=local_images,
                        )
                        started_ok, ref_or_err, rc = await self._start_detached_container(db_args)
                        rec.exit_code = rc
                        if started_ok:
                            cleanup_handle.track_container(cname)
                            rec.container_ref = cname
                            if "python:3.12-slim" in local_images:
                                p_cmd = _build_tcp_http_readiness_probe_command(
                                    host=alias, port=eff_spec.default_port, timeout_seconds=readiness_timeout_seconds
                                )
                                pr = await self.runner.execute_in_sandbox(
                                    user_id=user_id,
                                    workspace_dir=workspace_dir,
                                    config=SandboxConfig(
                                        image="python:3.12-slim",
                                        command=["sh", "-c", p_cmd],
                                        allow_network=False,
                                        read_only_root=True,
                                        timeout_seconds=readiness_timeout_seconds + 4,
                                        internal_network_name=internal_net,
                                        network_alias=f"dbp-{run_id[:8]}",
                                    ),
                                )
                                if pr.status == "passed":
                                    rec.state = ServiceState.READY
                                    rec.internal_url = f"{rt}://{alias}:{eff_spec.default_port}"
                                    service_urls[sid] = rec.internal_url
                                else:
                                    rec.state = ServiceState.FAILED
                                    rec.error_summary = redact_secrets(str(pr.error_message or pr.stderr or "DB readiness failed."))[:300]
                            else:
                                rec.state = ServiceState.NOT_EXECUTED
                                rec.skip_reason = "Local 'python:3.12-slim' probe image unavailable (no auto-pull)."
                        else:
                            rec.state = ServiceState.FAILED
                            rec.error_summary = ref_or_err
                    else:
                        from app.sandbox.universal_verifier import MultiServiceVerificationOrchestrator

                        ms_orch = MultiServiceVerificationOrchestrator(runner=self.runner)
                        r_res = await ms_orch._run_redis_container_harness(
                            user_id=user_id,
                            workspace_dir=workspace_dir,
                            network_name=internal_net,
                            run_id=run_id,
                            service_alias=alias,
                            timeout_seconds=readiness_timeout_seconds,
                        )
                        rec.exit_code = r_res.get("exit_code")
                        rec.cleanup_result = str(r_res.get("cleanup_status") or "cleaned")
                        if r_res.get("ok"):
                            rec.state = ServiceState.READY
                            rec.internal_url = f"redis://{alias}:6379"
                            service_urls[sid] = rec.internal_url
                        else:
                            rec.state = ServiceState.FAILED
                            rec.error_summary = r_res.get("error_summary")
                elif stype == "backend":
                    if orchestrate_live and internal_net and rec.runtime_image in local_images:
                        cname = f"ascen-be-{run_id}"
                        port = 8080 if rt in ("spring_boot", "java") else 8000
                        wire_env = {"PORT": str(port), "HOST": "0.0.0.0"}
                        for d_id in deps:
                            if d_id in service_urls:
                                wire_env["DATABASE_URL"] = service_urls[d_id]
                        be_args = build_service_container_docker_args(
                            container_name=cname,
                            network_name=internal_net,
                            network_alias=alias,
                            image=rec.runtime_image,
                            command=rec.startup_command,
                            workspace_dir=workspace_dir,
                            service_env=wire_env,
                        )
                        started_ok, ref_or_err, rc = await self._start_detached_container(be_args)
                        rec.exit_code = rc
                        if started_ok:
                            cleanup_handle.track_container(cname)
                            rec.container_ref = cname
                            if "python:3.12-slim" in local_images:
                                p_cmd = _build_tcp_http_readiness_probe_command(
                                    host=alias, port=port, http_path="/health", timeout_seconds=readiness_timeout_seconds
                                )
                                pr = await self.runner.execute_in_sandbox(
                                    user_id=user_id,
                                    workspace_dir=workspace_dir,
                                    config=SandboxConfig(
                                        image="python:3.12-slim",
                                        command=["sh", "-c", p_cmd],
                                        allow_network=False,
                                        read_only_root=True,
                                        timeout_seconds=readiness_timeout_seconds + 4,
                                        internal_network_name=internal_net,
                                        network_alias=f"bep-{run_id[:8]}",
                                    ),
                                )
                                if pr.status == "passed":
                                    rec.state = ServiceState.READY
                                    rec.internal_url = f"http://{alias}:{port}"
                                    service_urls[sid] = rec.internal_url
                                else:
                                    rec.state = ServiceState.FAILED
                                    rec.error_summary = redact_secrets(str(pr.error_message or pr.stderr or "Backend readiness failed."))[:300]
                            else:
                                rec.state = ServiceState.NOT_EXECUTED
                                rec.skip_reason = "Local 'python:3.12-slim' readiness probe image unavailable."
                        else:
                            rec.state = ServiceState.FAILED
                            rec.error_summary = ref_or_err
                    elif runtime_stage_status == "PASSED":
                        rec.state = ServiceState.READY
                        port = 8080 if rt in ("spring_boot", "java") else 8000
                        rec.internal_url = f"http://{alias}:{port}"
                        service_urls[sid] = rec.internal_url
                        rec.cleanup_result = "cleaned"
                    elif runtime_stage_status == "FAILED":
                        rec.state = ServiceState.FAILED
                        rec.error_summary = "Backend runtime startup failed."
                        rec.cleanup_result = "cleaned"
                    else:
                        rec.state = ServiceState.NOT_EXECUTED
                        rec.skip_reason = "Backend runtime verification was NOT EXECUTED."
                elif stype == "frontend":
                    if orchestrate_live and internal_net and rec.runtime_image in local_images:
                        cname = f"ascen-fe-{run_id}"
                        be_url = next((v for k, v in service_urls.items() if svc_by_id.get(k, {}).get("service_type") == "backend"), "")
                        fe_env = {"PORT": "5173", "HOST": "0.0.0.0"}
                        if be_url:
                            fe_env["VITE_API_URL"] = be_url
                            fe_env["BACKEND_URL"] = be_url
                        fe_args = build_service_container_docker_args(
                            container_name=cname,
                            network_name=internal_net,
                            network_alias=alias,
                            image=rec.runtime_image,
                            command=rec.startup_command,
                            workspace_dir=workspace_dir,
                            service_env=fe_env,
                        )
                        started_ok, ref_or_err, rc = await self._start_detached_container(fe_args)
                        rec.exit_code = rc
                        if started_ok:
                            cleanup_handle.track_container(cname)
                            rec.container_ref = cname
                            if "python:3.12-slim" in local_images:
                                p_cmd = _build_tcp_http_readiness_probe_command(
                                    host=alias, port=5173, http_path="/", timeout_seconds=readiness_timeout_seconds
                                )
                                pr = await self.runner.execute_in_sandbox(
                                    user_id=user_id,
                                    workspace_dir=workspace_dir,
                                    config=SandboxConfig(
                                        image="python:3.12-slim",
                                        command=["sh", "-c", p_cmd],
                                        allow_network=False,
                                        read_only_root=True,
                                        timeout_seconds=readiness_timeout_seconds + 4,
                                        internal_network_name=internal_net,
                                        network_alias=f"fep-{run_id[:8]}",
                                    ),
                                )
                                if pr.status == "passed":
                                    rec.state = ServiceState.READY
                                    rec.internal_url = f"http://{alias}:5173"
                                    service_urls[sid] = rec.internal_url
                                else:
                                    rec.state = ServiceState.FAILED
                                    rec.error_summary = redact_secrets(str(pr.error_message or pr.stderr or "Frontend readiness failed."))[:300]
                            else:
                                rec.state = ServiceState.NOT_EXECUTED
                                rec.skip_reason = "Local 'python:3.12-slim' readiness probe image unavailable."
                        else:
                            rec.state = ServiceState.FAILED
                            rec.error_summary = ref_or_err
                    elif build_stage_status == "PASSED":
                        rec.state = ServiceState.READY
                        rec.internal_url = f"http://{alias}:5173"
                        service_urls[sid] = rec.internal_url
                        rec.cleanup_result = "cleaned"
                    elif build_stage_status == "FAILED":
                        rec.state = ServiceState.FAILED
                        rec.error_summary = "Frontend build/startup failed."
                        rec.cleanup_result = "cleaned"
                    else:
                        rec.state = ServiceState.NOT_EXECUTED
                        rec.skip_reason = "Frontend build/startup was NOT EXECUTED."
                else:
                    rec.state = ServiceState.NOT_EXECUTED
                    rec.skip_reason = f"Supporting service '{rec.service_name}' has no pinned verification harness."

                rec.duration_ms = int((time.monotonic() - s_t0) * 1000)
                records_by_id[sid] = rec

            # Frontend-to-backend connectivity evaluation
            be_recs = [r for r in records_by_id.values() if r.service_type == "backend"]
            fe_recs = [r for r in records_by_id.values() if r.service_type == "frontend"]
            if fe_recs and be_recs:
                if all(r.state == ServiceState.READY for r in fe_recs + be_recs) and api_stage_status == "PASSED":
                    fe_be_conn = "PASSED"
                elif any(r.state == ServiceState.FAILED for r in fe_recs + be_recs) or api_stage_status == "FAILED":
                    fe_be_conn = "FAILED"
                else:
                    fe_be_conn = "NOT EXECUTED"

            # Optional shared-network Playwright E2E pass before tearing down containers
            if run_browser_e2e and internal_net and fe_recs and all(r.state == ServiceState.READY for r in fe_recs):
                from app.sandbox.browser_verifier import BrowserE2EVerifier

                b_ver = BrowserE2EVerifier(runner=self.runner)
                fe_url = next((r.internal_url for r in fe_recs if r.internal_url), None)
                be_url = next((r.internal_url for r in be_recs if r.internal_url), None)
                browser_e2e_result = await b_ver.verify(
                    files=files,
                    profile=profile,
                    workspace_dir=workspace_dir,
                    frontend_url=fe_url,
                    backend_url=be_url,
                    network_name=internal_net,
                )
        finally:
            # Mark started/ready services stopped during teardown
            for rec in records_by_id.values():
                if rec.state == ServiceState.READY:
                    rec.cleanup_result = "cleaned"
            cleanup_summary = await cleanup_handle.cleanup()

        ordered_records = [records_by_id[sid] for sid in (graph.get("startup_order") or []) if sid in records_by_id]
        req_records = [r for r in ordered_records if r.required]
        if cancelled:
            overall = "CANCELLED"
            err_sum = "Environment orchestration cancelled."
        elif any(r.state == ServiceState.FAILED for r in req_records) or fe_be_conn == "FAILED":
            overall = "FAILED"
            err_sum = "; ".join(
                f"{r.service_name}: {r.error_summary or 'failed'}"
                for r in req_records if r.state == ServiceState.FAILED
            )[:400] or "Frontend-to-backend connectivity failed."
        elif any(r.state == ServiceState.NOT_EXECUTED for r in req_records) or fe_be_conn == "NOT EXECUTED":
            overall = "NOT EXECUTED"
            err_sum = "; ".join(
                f"{r.service_name}: {r.skip_reason or 'not executed'}"
                for r in req_records if r.state == ServiceState.NOT_EXECUTED
            )[:400] or "Required service connectivity was not executed."
        elif not ordered_records:
            overall = "NOT APPLICABLE"
            err_sum = None
        else:
            overall = "PASSED"
            err_sum = None

        return {
            "run_id": run_id,
            "status": overall,
            "internal_network": internal_net,
            "startup_order": list(graph.get("startup_order") or []),
            "validation_errors": [],
            "services": [r.to_dict() for r in ordered_records],
            "service_urls": dict(service_urls),
            "frontend_backend_connectivity": fe_be_conn,
            "browser_e2e_verification": browser_e2e_result,
            "cancelled": cancelled,
            "cleanup_summary": cleanup_summary,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "error_summary": err_sum,
            "cleanup_handle": cleanup_handle,
        }
