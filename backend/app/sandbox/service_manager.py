"""Lifecycle-managed isolated Docker service container manager.

Security invariants:
- Two-step server-verified, single-use SHA-256 approval (300s TTL, user/workspace scoped).
- Only pinned allowlisted images from `runtime_registry` may be started.
- Non-root (65534:65534), read-only rootfs, dropped Linux capabilities,
  no-new-privileges, IPC none, CPU/memory/PID limits, zero Docker socket.
- Network disabled (`--network none`) by default.
- Separate explicitly approved permissions:
  * `allow_inter_service_network`: attaches ONLY to a workspace-scoped `--internal`
    bridge (`ascen-int-<hash>`), blocking outbound internet (verified ENETUNREACH).
  * `allow_outbound_network`: attaches to a workspace-scoped outbound bridge
    (`ascen-ext-<hash>`), NEVER inferred from port or preview requests.
  * `allow_loopback_preview`: publishes `-p 127.0.0.1:<ephemeral>:<container_port>`.
    On Docker Desktop, `--internal` blocks host `-p` publishing (verified 10061),
    so loopback preview requires explicit `allow_outbound_network=True` approval.
- Zero host execution fallback when Docker is unavailable.
- Collision-resistant network names + `ascen.managed=true` ownership labels for safe
  startup reconciliation, workspace deletion cleanup, and graceful shutdown.
"""

import asyncio
import hashlib
import hmac
import re
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import logger
from app.database.models import CodeWorkspace, RuntimePullApproval, WorkspaceServiceInstance
from app.sandbox.docker_runner import (
    DockerSandboxRunner,
    docker_runner,
    filter_safe_env,
    get_docker_semaphore,
    minimal_docker_env,
    redact_secrets,
    resolve_docker_binary,
    resolve_runtime_profile,
    run_process_bounded,
    validate_sandbox_command,
)
from app.sandbox.runtime_registry import is_allowlisted_image
from app.services.workspace_service import WorkspaceService, workspace_service

APPROVAL_TTL_SECONDS = 300
MAX_PORT_BIND_RETRIES = 5
MAX_CLEANUP_RETRIES = 3
_SAFE_SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}$")
_SAFE_SUBDIR_RE = re.compile(r"^(?:\.|[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)*)$")
_PORT_COLLISION_RE = re.compile(r"(?i)(port is already allocated|address already in use|bind.*failed)")

_WORKSPACE_LOCKS: dict[str, asyncio.Lock] = {}


def _ws_lock(workspace_id: str) -> asyncio.Lock:
    lock = _WORKSPACE_LOCKS.get(workspace_id)
    if lock is None:
        lock = asyncio.Lock()
        _WORKSPACE_LOCKS[workspace_id] = lock
    return lock


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def workspace_network_name(workspace_id: str, *, outbound: bool = False) -> str:
    """Collision-resistant, sanitized Docker network name unique per workspace and egress mode."""
    digest = hashlib.sha256(f"ascen-net:{workspace_id}:{int(outbound)}".encode("utf-8")).hexdigest()[:20]
    prefix = "ascen-ext" if outbound else "ascen-int"
    return f"{prefix}-{digest}"


def compute_service_hash(
    *,
    user_id: str,
    workspace_id: str,
    service_name: str,
    subdir: str,
    runtime: str,
    image: str,
    command: str,
    container_port: Optional[int],
    allow_inter_service_network: bool,
    allow_outbound_network: bool,
    allow_loopback_preview: bool,
    cpu_limit: str,
    memory_limit: str,
    pids_limit: int,
    tmpfs_size: str,
) -> str:
    payload = "|".join([
        user_id,
        workspace_id,
        service_name,
        subdir,
        runtime,
        image,
        command.strip(),
        str(container_port or 0),
        str(int(bool(allow_inter_service_network))),
        str(int(bool(allow_outbound_network))),
        str(int(bool(allow_loopback_preview))),
        str(cpu_limit),
        str(memory_limit),
        str(int(pids_limit)),
        str(tmpfs_size),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _pick_free_loopback_port(exclude: Optional[set[int]] = None) -> int:
    blocked = exclude or set()
    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        if port not in blocked:
            return port
    raise ValidationError("Could not allocate a free loopback port.")


def _serialize_service(row: WorkspaceServiceInstance) -> dict[str, Any]:
    preview_url = (
        f"http://127.0.0.1:{row.host_port}"
        if row.status == "running" and row.host_port and row.allow_loopback_preview
        else None
    )
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "service_name": row.service_name,
        "subdir": row.subdir,
        "runtime": row.runtime,
        "image": row.image,
        "command": row.command,
        "container_name": row.container_name,
        "network_name": row.network_name,
        "network_enabled": bool(row.network_enabled),
        "allow_inter_service_network": bool(row.allow_inter_service_network),
        "allow_outbound_network": bool(row.allow_outbound_network),
        "allow_loopback_preview": bool(row.allow_loopback_preview),
        "container_port": row.container_port,
        "host_port": row.host_port,
        "preview_url": preview_url,
        "status": row.status,
        "health_status": row.health_status,
        "error_message": row.error_message,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "stopped_at": row.stopped_at.isoformat() if row.stopped_at else None,
    }


class WorkspaceServiceManager:
    """Manages isolated lifecycle-managed containers per workspace."""

    def __init__(
        self,
        runner: Optional[DockerSandboxRunner] = None,
        ws_service: Optional[WorkspaceService] = None,
    ) -> None:
        self.runner = runner or docker_runner
        self.ws_service = ws_service or workspace_service

    def list_services(self, db: Session, *, user_id: str, workspace_id: str) -> list[dict[str, Any]]:
        rows = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.workspace_id == workspace_id,
            )
            .order_by(WorkspaceServiceInstance.created_at.desc())
            .limit(30)
            .all()
        )
        return [_serialize_service(r) for r in rows]

    def _get_owned(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> WorkspaceServiceInstance:
        row = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.id == service_id,
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.workspace_id == workspace_id,
            )
            .first()
        )
        if not row:
            raise NotFoundError("Service instance not found for this user and workspace.")
        return row

    async def _ensure_workspace_network(
        self,
        network_name: str,
        *,
        workspace_id: str,
        outbound: bool = False,
    ) -> tuple[bool, bool]:
        """Returns (ok, created_now). Fails closed if creation fails."""
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return False, False
        async with get_docker_semaphore():
            try:
                insp = await asyncio.create_subprocess_exec(
                    docker_bin, "network", "inspect", network_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                await run_process_bounded(insp, timeout_seconds=8)
                if insp.returncode == 0:
                    return True, False

                args = [docker_bin, "network", "create", "--driver", "bridge"]
                if not outbound:
                    args.append("--internal")
                args.extend([
                    "--label", "ascen.managed=true",
                    "--label", f"ascen.workspace_id={workspace_id}",
                    "--label", f"ascen.outbound={'true' if outbound else 'false'}",
                    network_name,
                ])
                create = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                _, err_b = await run_process_bounded(create, timeout_seconds=12)
                if create.returncode == 0:
                    logger.info(f"Created workspace network {network_name} (outbound={outbound})")
                    return True, True
                logger.warning(
                    f"Failed creating workspace network {network_name}: "
                    f"{redact_secrets(err_b.decode('utf-8', errors='replace'))[:200]}"
                )
                return False, False
            except (asyncio.TimeoutError, OSError) as exc:
                logger.warning(f"Network create error [{network_name}]: {type(exc).__name__}")
                return False, False

    async def _remove_network_if_unused(self, network_name: str) -> bool:
        docker_bin = resolve_docker_binary()
        if not docker_bin or not network_name:
            return False
        for attempt in range(MAX_CLEANUP_RETRIES):
            try:
                proc = await asyncio.create_subprocess_exec(
                    docker_bin, "network", "rm", network_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                rc = await asyncio.wait_for(proc.wait(), timeout=8)
                if rc == 0:
                    logger.info(f"Removed unused workspace network {network_name}")
                    return True
            except (asyncio.TimeoutError, OSError):
                pass
            if attempt < MAX_CLEANUP_RETRIES - 1:
                await asyncio.sleep(0.25)
        return False

    def _build_service_docker_args(
        self,
        *,
        container_name: str,
        workspace_id: str,
        user_id: str,
        service_id: str,
        service_name: str,
        workspace_dir: Any,
        subdir: str,
        image: str,
        profile: dict[str, Any],
        command: str,
        allow_inter_service_network: bool,
        allow_outbound_network: bool,
        allow_loopback_preview: bool,
        network_name: Optional[str],
        host_port: Optional[int],
        container_port: Optional[int],
        cpu_limit: str,
        memory_limit: str,
        pids_limit: int,
        tmpfs_size: str,
    ) -> list[str]:
        if not is_allowlisted_image(image):
            raise ValidationError(f"Unsupported service image: {image}")
        if (allow_inter_service_network or allow_outbound_network) and not network_name:
            raise ValidationError("Workspace-scoped network name is required; global default bridge is forbidden.")
        if allow_loopback_preview and not allow_outbound_network:
            raise ValidationError(
                "Docker Desktop blocks host loopback port publishing on --internal networks. "
                "Loopback preview requires explicit allow_outbound_network=true approval."
            )
        docker_bin = resolve_docker_binary() or "docker"
        workdir = "/workspace" if subdir in ("", ".") else f"/workspace/{subdir.strip('/')}"
        safe_tmpfs = tmpfs_size if tmpfs_size in ("64m", "128m", "256m") else "128m"
        net_arg = network_name if (allow_inter_service_network or allow_outbound_network) else "none"

        args = [
            docker_bin, "run",
            "-d",
            "--name", container_name,
            "--label", "ascen.managed=true",
            "--label", f"ascen.user_id={user_id}",
            "--label", f"ascen.workspace_id={workspace_id}",
            "--label", f"ascen.service_id={service_id}",
            "--cpus", str(cpu_limit),
            "--memory", str(memory_limit),
            "--memory-swap", str(memory_limit),
            "--pids-limit", str(int(pids_limit)),
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--user", "65534:65534",
            "--ipc", "none",
            "--read-only",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,size={safe_tmpfs}",
            "--network", net_arg,
            "-e", "HOME=/tmp",
            "-v", f"{workspace_dir.resolve()}:/workspace:rw",
            "-w", workdir,
        ]
        if net_arg != "none":
            args.extend(["--network-alias", service_name])
        # STRICT LOOPBACK ONLY for web preview — never bind 0.0.0.0
        if allow_loopback_preview and host_port and container_port:
            args.extend(["-p", f"127.0.0.1:{int(host_port)}:{int(container_port)}"])
        # Shared allowlist filter prevents secret-named env vars from ever entering docker args
        for key_s, val_s in filter_safe_env(profile.get("cache_env")).items():
            args.extend(["-e", f"{key_s}={val_s}"])
        if any("docker.sock" in str(a).lower() for a in args):
            raise ValidationError("Docker socket exposure is strictly forbidden.")
        args.append(image)
        args.extend([*profile["shell"], command])
        return args

    async def start_service(
        self,
        db: Session,
        *,
        ws: CodeWorkspace,
        user_id: str,
        service_name: str,
        command: str,
        runtime: str = "node",
        subdir: str = ".",
        container_port: Optional[int] = None,
        allow_inter_service_network: bool = False,
        allow_outbound_network: bool = False,
        allow_loopback_preview: bool = False,
        approved: bool = False,
        approval_service_id: Optional[str] = None,
        command_hash: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_name = (service_name or "app").strip()
        if not _SAFE_SERVICE_NAME_RE.match(clean_name):
            raise ValidationError("Service name must be 1-49 alphanumeric, hyphen, or underscore characters.")
        clean_sub = (subdir or ".").strip().replace("\\", "/").strip("/") or "."
        if ".." in clean_sub or not _SAFE_SUBDIR_RE.match(clean_sub):
            raise ValidationError("Invalid service subdirectory.")
        clean_cmd = validate_sandbox_command(command)
        rt_key, profile = resolve_runtime_profile(runtime)
        if container_port is not None and not (1 <= int(container_port) <= 65535):
            raise ValidationError("Container port must be between 1 and 65535.")
        if allow_loopback_preview and not container_port:
            raise ValidationError("container_port is required when allow_loopback_preview is enabled.")
        if allow_loopback_preview and not allow_outbound_network:
            raise ValidationError(
                "Docker Desktop blocks host loopback port publishing on --internal networks (verified ENETUNREACH/10061). "
                "To publish a loopback preview port, explicitly request allow_outbound_network=true."
            )

        cfg = get_settings()
        cpu_limit = str(cfg.SANDBOX_CPU_LIMIT)
        memory_limit = str(cfg.SANDBOX_MEMORY_LIMIT)
        pids_limit = int(cfg.SANDBOX_PIDS_LIMIT)
        tmpfs_size = str(profile.get("tmpfs_size") or "128m")
        if tmpfs_size not in ("64m", "128m", "256m"):
            tmpfs_size = "128m"
        any_net = bool(allow_inter_service_network or allow_outbound_network)

        expected_hash = compute_service_hash(
            user_id=user_id,
            workspace_id=ws.id,
            service_name=clean_name,
            subdir=clean_sub,
            runtime=rt_key,
            image=profile["image"],
            command=clean_cmd,
            container_port=int(container_port) if container_port else None,
            allow_inter_service_network=bool(allow_inter_service_network),
            allow_outbound_network=bool(allow_outbound_network),
            allow_loopback_preview=bool(allow_loopback_preview),
            cpu_limit=cpu_limit,
            memory_limit=memory_limit,
            pids_limit=pids_limit,
            tmpfs_size=tmpfs_size,
        )

        # Step 1: persist pending service approval record
        if not approved:
            row = WorkspaceServiceInstance(
                workspace_id=ws.id,
                user_id=user_id,
                service_name=clean_name,
                subdir=clean_sub,
                runtime=rt_key,
                image=profile["image"],
                command=clean_cmd,
                command_hash=expected_hash,
                network_enabled=any_net,
                allow_inter_service_network=bool(allow_inter_service_network),
                allow_outbound_network=bool(allow_outbound_network),
                allow_loopback_preview=bool(allow_loopback_preview),
                config_json={
                    "cpu_limit": cpu_limit,
                    "memory_limit": memory_limit,
                    "pids_limit": pids_limit,
                    "tmpfs_size": tmpfs_size,
                },
                container_port=int(container_port) if container_port else None,
                status="awaiting_approval",
                health_status="unknown",
                error_message="Explicit user approval is required before starting this service container.",
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            out = _serialize_service(row)
            out["command_hash"] = expected_hash
            out["expires_at"] = (_as_utc(row.created_at) + timedelta(seconds=APPROVAL_TTL_SECONDS)).isoformat()
            return out

        # Step 2: verify single-use server-persisted approval
        if not approval_service_id or not command_hash:
            raise ValidationError("approval_service_id and command_hash are required.")
        row = self._get_owned(db, user_id=user_id, workspace_id=ws.id, service_id=approval_service_id)
        if row.status != "awaiting_approval":
            raise ValidationError(f"Service approval cannot be used (current status: {row.status}).")
        created_utc = _as_utc(row.created_at)
        if created_utc is None or (_utcnow() - created_utc) > timedelta(seconds=APPROVAL_TTL_SECONDS):
            row.status = "cancelled"
            row.error_message = "Service approval expired."
            row.stopped_at = _utcnow()
            db.commit()
            raise ValidationError("Service approval has expired.")
        if (
            not hmac.compare_digest(str(command_hash).strip(), row.command_hash)
            or not hmac.compare_digest(expected_hash, row.command_hash)
            or row.runtime != rt_key
            or row.image != profile["image"]
            or row.command != clean_cmd
            or row.subdir != clean_sub
            or row.service_name != clean_name
            or bool(row.allow_inter_service_network) != bool(allow_inter_service_network)
            or bool(row.allow_outbound_network) != bool(allow_outbound_network)
            or bool(row.allow_loopback_preview) != bool(allow_loopback_preview)
            or row.container_port != (int(container_port) if container_port else None)
        ):
            raise ValidationError("Service approval verification failed: parameters or hash mismatch.")

        async with _ws_lock(ws.id):
            # Enforce configurable active-service caps atomically under workspace lock
            ws_active = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.workspace_id == ws.id,
                    WorkspaceServiceInstance.status.in_(("starting", "running")),
                )
                .count()
            )
            if ws_active >= int(cfg.SANDBOX_MAX_SERVICES_PER_WORKSPACE):
                raise ValidationError(
                    f"Workspace active service limit reached ({cfg.SANDBOX_MAX_SERVICES_PER_WORKSPACE}). Stop an existing service first."
                )
            user_active = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.user_id == user_id,
                    WorkspaceServiceInstance.status.in_(("starting", "running")),
                )
                .count()
            )
            if user_active >= int(cfg.SANDBOX_MAX_SERVICES_PER_USER):
                raise ValidationError(
                    f"User active service limit reached ({cfg.SANDBOX_MAX_SERVICES_PER_USER}). Stop an existing service first."
                )

            claimed = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.id == row.id,
                    WorkspaceServiceInstance.user_id == user_id,
                    WorkspaceServiceInstance.workspace_id == ws.id,
                    WorkspaceServiceInstance.status == "awaiting_approval",
                )
                .update(
                    {"status": "starting", "approved_at": _utcnow()},
                    synchronize_session=False,
                )
            )
            db.commit()
            if claimed != 1:
                raise ValidationError("Service approval has already been used.")
            db.refresh(row)

            avail = await self.runner.detect_availability_async()
            if not avail.get("available"):
                row.status = "sandbox_unavailable"
                row.error_message = avail.get("reason", "Docker unavailable.")
                row.stopped_at = _utcnow()
                db.commit()
                db.refresh(row)
                return _serialize_service(row)

            ws_files_dir = self.ws_service.get_files_dir(user_id, ws.id)
            safe_dir = self.runner.validate_workspace_path(user_id, ws_files_dir)

            network_name: Optional[str] = None
            created_network = False
            if any_net:
                network_name = workspace_network_name(ws.id, outbound=bool(allow_outbound_network))
                net_ok, created_network = await self._ensure_workspace_network(
                    network_name,
                    workspace_id=ws.id,
                    outbound=bool(allow_outbound_network),
                )
                if not net_ok:
                    row.status = "failed"
                    row.error_message = "Failed to create isolated workspace Docker network (fail-closed)."
                    row.stopped_at = _utcnow()
                    db.commit()
                    db.refresh(row)
                    return _serialize_service(row)

            tried_ports: set[int] = set()
            last_err = ""
            attempts = MAX_PORT_BIND_RETRIES if (allow_loopback_preview and row.container_port) else 1
            for attempt in range(attempts):
                container_name = f"ascen-svc-{row.id[:12]}-{uuid.uuid4().hex[:6]}"
                host_port = (
                    _pick_free_loopback_port(tried_ports)
                    if (allow_loopback_preview and row.container_port)
                    else None
                )
                if host_port is not None:
                    tried_ports.add(host_port)
                args = self._build_service_docker_args(
                    container_name=container_name,
                    workspace_id=ws.id,
                    user_id=user_id,
                    service_id=row.id,
                    service_name=row.service_name,
                    workspace_dir=safe_dir,
                    subdir=row.subdir,
                    image=row.image,
                    profile=profile,
                    command=row.command,
                    allow_inter_service_network=bool(allow_inter_service_network),
                    allow_outbound_network=bool(allow_outbound_network),
                    allow_loopback_preview=bool(allow_loopback_preview),
                    network_name=network_name,
                    host_port=host_port,
                    container_port=row.container_port,
                    cpu_limit=cpu_limit,
                    memory_limit=memory_limit,
                    pids_limit=pids_limit,
                    tmpfs_size=tmpfs_size,
                )
                try:
                    async with get_docker_semaphore():
                        proc = await asyncio.create_subprocess_exec(
                            *args,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            env=minimal_docker_env(),
                        )
                        _, stderr_b = await run_process_bounded(proc, timeout_seconds=25)
                    if proc.returncode == 0:
                        row.container_name = container_name
                        row.network_name = network_name
                        row.host_port = host_port
                        row.status = "running"
                        row.health_status = "starting"
                        row.error_message = None
                        row.started_at = _utcnow()
                        db.commit()
                        db.refresh(row)
                        logger.info(
                            f"Service started [{row.id[:8]}] ws={ws.id[:8]} "
                            f"net={network_name or 'none'} outbound={allow_outbound_network}"
                        )
                        return _serialize_service(row)

                    last_err = redact_secrets(stderr_b.decode("utf-8", errors="replace"))[:500]
                    await self.runner._force_remove_container(container_name)
                    if host_port is not None and _PORT_COLLISION_RE.search(last_err) and attempt < attempts - 1:
                        logger.info(f"Loopback port {host_port} collision; retrying ({attempt + 1}/{attempts})")
                        continue
                    break
                except (asyncio.TimeoutError, OSError) as exc:
                    logger.warning(f"Service start error [{row.id[:8]}]: {type(exc).__name__}")
                    await self.runner._force_remove_container(container_name)
                    last_err = f"Service container failed to start ({type(exc).__name__})."
                    break
                except Exception as exc:
                    logger.warning(f"Service start unexpected error [{row.id[:8]}]: {type(exc).__name__}")
                    await self.runner._force_remove_container(container_name)
                    last_err = "Isolated service container failed to start."
                    break

            # Roll back newly created network on failure so zero orphan networks remain
            if created_network and network_name:
                await self._remove_network_if_unused(network_name)
            row.status = "failed"
            row.health_status = "stopped"
            row.container_name = None
            row.network_name = None
            row.host_port = None
            row.error_message = last_err or "Service container failed to start."
            row.stopped_at = _utcnow()
            db.commit()
            db.refresh(row)
            return _serialize_service(row)

    async def stop_service(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> dict[str, Any]:
        async with _ws_lock(workspace_id):
            row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
            net_name = row.network_name
            if row.container_name:
                removed = await self.runner._force_remove_container(row.container_name)
                if not removed:
                    row.cleanup_attempts = int(row.cleanup_attempts or 0) + 1
            row.status = "stopped"
            row.health_status = "stopped"
            row.stopped_at = _utcnow()
            db.commit()
            db.refresh(row)
            if net_name:
                others = (
                    db.query(WorkspaceServiceInstance)
                    .filter(
                        WorkspaceServiceInstance.workspace_id == workspace_id,
                        WorkspaceServiceInstance.network_name == net_name,
                        WorkspaceServiceInstance.status.in_(("starting", "running")),
                    )
                    .count()
                )
                if others == 0:
                    await self._remove_network_if_unused(net_name)
            return _serialize_service(row)

    async def restart_service(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> dict[str, Any]:
        row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
        if not row.container_name:
            raise ValidationError("Service has never been started; request approval to start it first.")
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            row.status = "sandbox_unavailable"
            db.commit()
            return _serialize_service(row)
        async with get_docker_semaphore():
            try:
                proc = await asyncio.create_subprocess_exec(
                    docker_bin, "restart", "-t", "5", row.container_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                _, stderr_b = await run_process_bounded(proc, timeout_seconds=20)
                if proc.returncode == 0:
                    row.status = "running"
                    row.health_status = "starting"
                    row.error_message = None
                    row.started_at = _utcnow()
                else:
                    row.status = "failed"
                    row.health_status = "unhealthy"
                    row.error_message = redact_secrets(stderr_b.decode("utf-8", errors="replace"))[:500]
            except asyncio.TimeoutError:
                row.status = "failed"
                row.health_status = "unhealthy"
                row.error_message = "Service restart timed out."
            except OSError as exc:
                row.status = "error"
                row.error_message = f"Could not execute Docker CLI ({type(exc).__name__})."
        db.commit()
        db.refresh(row)
        return _serialize_service(row)

    async def get_logs(self, db: Session, *, user_id: str, workspace_id: str, service_id: str, tail: int = 150) -> dict[str, Any]:
        row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
        if not row.container_name:
            return {"id": row.id, "status": row.status, "logs": ""}
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return {"id": row.id, "status": "sandbox_unavailable", "logs": ""}
        async with get_docker_semaphore():
            try:
                proc = await asyncio.create_subprocess_exec(
                    docker_bin, "logs", "--tail", str(max(10, min(int(tail), 500))), row.container_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(proc, timeout_seconds=8)
                return {
                    "id": row.id,
                    "status": row.status,
                    "logs": redact_secrets(out_b.decode("utf-8", errors="replace")),
                }
            except asyncio.TimeoutError:
                return {"id": row.id, "status": row.status, "logs": "", "error_message": "Log fetch timed out."}
            except OSError as exc:
                return {"id": row.id, "status": "error", "logs": "", "error_message": f"Docker CLI error ({type(exc).__name__})."}

    async def check_health(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> dict[str, Any]:
        row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
        if not row.container_name:
            return _serialize_service(row)
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return {"id": row.id, "status": "sandbox_unavailable", "health_status": "unknown"}
        async with get_docker_semaphore():
            try:
                proc = await asyncio.create_subprocess_exec(
                    docker_bin, "inspect", "--format", "{{.State.Status}}", row.container_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(proc, timeout_seconds=8)
                state = out_b.decode("utf-8", errors="replace").strip().lower()
                if proc.returncode != 0 or not state:
                    row.status = "stopped"
                    row.health_status = "stopped"
                elif state == "running":
                    row.status = "running"
                    row.health_status = "healthy"
                else:
                    row.status = "failed" if state in ("exited", "dead") else state
                    row.health_status = "unhealthy"
            except asyncio.TimeoutError:
                row.health_status = "timeout"
                row.error_message = "Health check timed out."
            except OSError as exc:
                row.health_status = "unknown"
                row.error_message = f"Docker CLI error ({type(exc).__name__})."
        db.commit()
        db.refresh(row)
        return _serialize_service(row)

    async def cleanup_workspace_services(self, db: Session, workspace_id: str) -> dict[str, Any]:
        """Stops/removes all containers & workspace-scoped networks before workspace deletion."""
        removed_containers = 0
        failed_containers: list[str] = []
        networks_to_remove: set[str] = {
            workspace_network_name(workspace_id, outbound=False),
            workspace_network_name(workspace_id, outbound=True),
        }
        async with _ws_lock(workspace_id):
            rows = (
                db.query(WorkspaceServiceInstance)
                .filter(WorkspaceServiceInstance.workspace_id == workspace_id)
                .all()
            )
            for row in rows:
                if row.network_name:
                    networks_to_remove.add(row.network_name)
                if row.container_name and row.status in ("starting", "running", "failed", "error"):
                    ok = await self.runner._force_remove_container(row.container_name)
                    if ok:
                        removed_containers += 1
                    else:
                        failed_containers.append(row.container_name)
                        row.cleanup_attempts = int(row.cleanup_attempts or 0) + 1
                row.status = "stopped"
                row.health_status = "stopped"
                row.stopped_at = _utcnow()
            db.commit()

            # Remove any workspace-scoped networks owned by ASCEN
            for net in sorted(networks_to_remove):
                await self._remove_network_if_unused(net)

        logger.info(
            f"Workspace cleanup ws={workspace_id[:8]} removed={removed_containers} failed={len(failed_containers)}"
        )
        return {"removed_containers": removed_containers, "failed_containers": failed_containers}

    async def reconcile_on_startup(self, db: Session) -> dict[str, Any]:
        """Reconciles persisted DB service rows and removes orphaned ASCEN-labeled resources ONLY."""
        avail = await self.runner.detect_availability_async()
        reconciled = 0
        orphaned_containers = 0
        orphaned_networks = 0

        active_rows = (
            db.query(WorkspaceServiceInstance)
            .filter(WorkspaceServiceInstance.status.in_(("starting", "running")))
            .all()
        )
        valid_container_names: set[str] = set()
        valid_workspace_ids: set[str] = {r[0] for r in db.query(CodeWorkspace.id).all()}
        docker_bin = resolve_docker_binary() if avail.get("available") else None

        for row in active_rows:
            if not docker_bin or not row.container_name:
                row.status = "stopped"
                row.health_status = "stopped"
                row.stopped_at = _utcnow()
                reconciled += 1
                continue
            try:
                proc = await asyncio.create_subprocess_exec(
                    docker_bin, "inspect", "--format", "{{.State.Status}}", row.container_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(proc, timeout_seconds=8)
                state = out_b.decode("utf-8", errors="replace").strip().lower()
                if proc.returncode == 0 and state == "running":
                    valid_container_names.add(row.container_name)
                    row.health_status = "healthy"
                else:
                    row.status = "stopped"
                    row.health_status = "stopped"
                    row.stopped_at = _utcnow()
                    reconciled += 1
            except (asyncio.TimeoutError, OSError):
                row.status = "stopped"
                row.health_status = "unknown"
                reconciled += 1
        # Mark stale awaiting_approval pull records as cancelled after restart
        db.query(RuntimePullApproval).filter(RuntimePullApproval.status == "pulling").update(
            {"status": "failed", "error_message": "Interrupted by backend restart.", "completed_at": _utcnow()},
            synchronize_session=False,
        )
        db.commit()

        # Remove ONLY containers/networks carrying ascen.managed=true that are no longer tracked
        if docker_bin:
            try:
                ps = await asyncio.create_subprocess_exec(
                    docker_bin, "ps", "-a", "--filter", "label=ascen.managed=true", "--format", "{{.Names}}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(ps, timeout_seconds=8)
                for cname in out_b.decode("utf-8", errors="replace").splitlines():
                    cname = cname.strip()
                    if cname and cname not in valid_container_names:
                        if await self.runner._force_remove_container(cname):
                            orphaned_containers += 1
            except (asyncio.TimeoutError, OSError):
                pass

            try:
                ns = await asyncio.create_subprocess_exec(
                    docker_bin, "network", "ls", "--filter", "label=ascen.managed=true", "--format", "{{.Name}}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(ns, timeout_seconds=8)
                active_nets = {
                    r.network_name
                    for r in active_rows
                    if r.container_name in valid_container_names and r.network_name
                }
                for nname in out_b.decode("utf-8", errors="replace").splitlines():
                    nname = nname.strip()
                    if nname and nname not in active_nets:
                        if await self._remove_network_if_unused(nname):
                            orphaned_networks += 1
            except (asyncio.TimeoutError, OSError):
                pass

        logger.info(
            f"Startup reconciliation: stale_rows={reconciled} "
            f"orphaned_containers={orphaned_containers} orphaned_networks={orphaned_networks}"
        )
        return {
            "reconciled": reconciled,
            "orphaned_containers": orphaned_containers,
            "orphaned_networks": orphaned_networks,
        }

    async def shutdown_cleanup(self, db: Session) -> dict[str, Any]:
        """Gracefully stops ASCEN-managed running service containers on backend shutdown."""
        rows = (
            db.query(WorkspaceServiceInstance)
            .filter(WorkspaceServiceInstance.status.in_(("starting", "running")))
            .all()
        )
        ws_ids = sorted({r.workspace_id for r in rows})
        total_removed = 0
        for ws_id in ws_ids:
            try:
                res = await self.cleanup_workspace_services(db, ws_id)
                total_removed += int(res.get("removed_containers", 0))
            except Exception as exc:
                logger.warning(f"Shutdown cleanup failed for ws={ws_id[:8]}: {type(exc).__name__}")
        return {"workspaces_cleaned": len(ws_ids), "removed_containers": total_removed}


service_manager = WorkspaceServiceManager()
