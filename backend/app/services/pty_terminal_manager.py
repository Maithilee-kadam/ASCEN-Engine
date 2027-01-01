"""Persistent interactive Docker PTY terminal session manager.

Provides real pseudo-terminal (PTY) shells inside isolated, resource-limited
Docker containers so users get VS Code-style terminals (persistent `cd`,
virtualenvs, ANSI colors, Tab completion, arrow history, `Ctrl+C`, REPLs)
without ever executing commands directly on the host OS.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional
import uuid

from fastapi import WebSocket

from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.core.logging import logger
from app.sandbox.docker_runner import docker_runner, filter_safe_env
from app.sandbox.runtime_registry import RUNTIME_REGISTRY, RuntimeSpec, get_runtime_spec, is_allowlisted_image

try:
    import docker
    from docker.errors import APIError, DockerException, ImageNotFound, NotFound as DockerNotFound
except ImportError:  # pragma: no cover - optional fallback if SDK missing
    docker = None  # type: ignore[assignment]
    APIError = Exception  # type: ignore[assignment,misc]
    DockerException = Exception  # type: ignore[assignment,misc]
    ImageNotFound = Exception  # type: ignore[assignment,misc]
    DockerNotFound = Exception  # type: ignore[assignment,misc]


DEV_TERMINAL_IMAGE = "ascen-dev-terminal:latest"
PTY_FORWARDED_PORTS = (3000, 3001, 4200, 5000, 5173, 5174, 8000, 8080)
DEV_TERMINAL_SPEC = RuntimeSpec(
    id="dev",
    label="Dev Shell (Python + Node + Java + Maven + Git)",
    image=DEV_TERMINAL_IMAGE,
    support_status="tested",
    languages=("python", "javascript", "typescript", "java", "c", "cpp", "bash"),
    package_managers=("pip", "npm", "npx", "maven"),
    shell=("bash",),
    cache_env={
        "PIP_CACHE_DIR": "/tmp/.pip",
        "PYTHONUSERBASE": "/tmp/.pip/user",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "npm_config_cache": "/tmp/.npm",
        "npm_config_prefix": "/tmp/.npm-global",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
    },
    default_tmpfs_size="512m",
    notes="Unified isolated container with Python 3.12, Node.js 20, npm, git, curl, nano, jq, and gcc.",
)

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9\-_]{1,48}$")
_SAFE_TMPFS_DEFAULT = "256m"
_DEV_TMPFS_SIZES = ("128m", "256m", "512m")
_CONTAINER_KEEPALIVE_CMD = [
    "sh",
    "-c",
    "trap 'exit 0' TERM INT; while :; do sleep 3600; done",
]
_INTERACTIVE_SHELL_CMD = [
    "sh",
    "-c",
    "if command -v bash >/dev/null 2>&1; then exec bash; else exec sh; fi",
]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_memory_bytes(spec: str) -> str:
    val = (spec or "512m").strip().lower()
    if re.fullmatch(r"\d+[bkmg]?", val):
        return val
    return "512m"


def _parse_nano_cpus(spec: str) -> int:
    try:
        cpus = float(spec or "1.0")
    except (TypeError, ValueError):
        cpus = 1.0
    cpus = max(0.1, min(cpus, 8.0))
    return int(cpus * 1_000_000_000)


def _clamp_dim(value: int, *, low: int, high: int, default: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(num, high))


def _sanitize_session_id(raw: Optional[str]) -> str:
    val = (raw or "").strip()
    if val and _SAFE_SESSION_ID_RE.match(val):
        return val
    return f"term-{uuid.uuid4().hex[:10]}"


def _unwrap_raw_socket(sock_obj: Any) -> Any:
    """Returns the underlying raw socket / Windows NpipeSocket object."""
    if hasattr(sock_obj, "_sock") and sock_obj._sock is not None:
        return sock_obj._sock
    return sock_obj


def _read_chunk_from_socket(sock_obj: Any, size: int = 4096) -> bytes:
    """Reads bytes cleanly from either a POSIX socket or Windows NpipeSocket."""
    raw = _unwrap_raw_socket(sock_obj)
    if hasattr(raw, "recv"):
        return raw.recv(size)
    return sock_obj.read(size)


def _write_all_to_socket(sock_obj: Any, data: bytes) -> None:
    """Writes all bytes cleanly to either a POSIX socket or Windows NpipeSocket."""
    if not data:
        return
    raw = _unwrap_raw_socket(sock_obj)
    if hasattr(raw, "sendall"):
        raw.sendall(data)
    elif hasattr(raw, "send"):
        sent = 0
        while sent < len(data):
            n = raw.send(data[sent:])
            if not n:
                raise BrokenPipeError("PTY socket closed while writing.")
            sent += n
    else:
        sock_obj.write(data)


def _close_socket_quietly(sock_obj: Any) -> None:
    for target in (_unwrap_raw_socket(sock_obj), sock_obj):
        if target is None:
            continue
        try:
            target.close()
        except Exception:
            pass


def _resolve_terminal_runtime(runtime: Optional[str], *, dev_image_present: bool = True) -> tuple[str, Any]:
    key = (runtime or "dev").strip().lower()
    if key in ("dev", "bash", "sh", "shell", "linux", "default"):
        if dev_image_present:
            return "dev", DEV_TERMINAL_SPEC
        return "python", RUNTIME_REGISTRY["python"]
    spec = get_runtime_spec(key)
    if spec is None or not spec.image or not is_allowlisted_image(spec.image):
        if dev_image_present:
            return "dev", DEV_TERMINAL_SPEC
        return "python", RUNTIME_REGISTRY["python"]
    return key, spec


@dataclass
class PtySession:
    session_id: str
    user_id: str
    workspace_id: str
    runtime: str
    image: str
    container_id: str
    container_name: str
    exec_id: str
    allow_network: bool
    cols: int
    rows: int
    ports: dict[str, int] = field(default_factory=dict)
    created_at: str = field(default_factory=_utcnow_iso)
    last_activity: float = field(default_factory=time.monotonic)
    alive: bool = True
    exit_code: Optional[int] = None
    sock: Any = None
    active_ws: Optional[WebSocket] = None
    loop: Optional[asyncio.AbstractEventLoop] = None
    reader_thread: Optional[threading.Thread] = None
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    buffer_lock: threading.Lock = field(default_factory=threading.Lock)
    output_buffer: deque[bytes] = field(default_factory=deque)
    output_buffer_bytes: int = 0

    def append_output(self, chunk: bytes, max_bytes: int) -> None:
        if not chunk:
            return
        with self.buffer_lock:
            self.output_buffer.append(chunk)
            self.output_buffer_bytes += len(chunk)
            while self.output_buffer_bytes > max_bytes and self.output_buffer:
                dropped = self.output_buffer.popleft()
                self.output_buffer_bytes -= len(dropped)

    def snapshot_output(self) -> bytes:
        with self.buffer_lock:
            return b"".join(self.output_buffer)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "runtime": self.runtime,
            "image": self.image,
            "allow_network": self.allow_network,
            "ports": dict(self.ports),
            "cols": self.cols,
            "rows": self.rows,
            "alive": self.alive,
            "attached": self.active_ws is not None,
            "exit_code": self.exit_code,
            "created_at": self.created_at,
        }


class PtyTerminalManager:
    """Manages persistent Docker PTY sessions keyed by (user_id, workspace_id, session_id)."""

    def __init__(self) -> None:
        self._sessions: dict[tuple[str, str, str], PtySession] = {}
        self._lock = asyncio.Lock()
        self._client: Any = None

    def _get_docker_client(self) -> Any:
        if docker is None:
            raise RuntimeError("Python docker SDK is not installed on the backend.")
        if self._client is None:
            self._client = docker.from_env(timeout=15)
        try:
            self._client.ping()
        except Exception:
            # Re-initialize once in case Docker Desktop restarted
            try:
                self._client.close()
            except Exception:
                pass
            self._client = docker.from_env(timeout=15)
            self._client.ping()
        return self._client

    def list_runtimes(self) -> dict[str, Any]:
        avail = docker_runner.detect_availability()
        local_images = docker_runner.list_local_images() if avail.get("available") else set()
        runtimes = [DEV_TERMINAL_SPEC.to_dict(local_images=local_images)]
        for key in (
            "python",
            "node",
            "golang",
            "rust",
            "gcc",
            "java",
            "ruby",
            "php",
            "dotnet",
            "dart",
        ):
            spec = RUNTIME_REGISTRY.get(key)
            if not spec or not spec.image:
                continue
            runtimes.append(spec.to_dict(local_images=local_images))
        return {
            "docker": avail,
            "runtimes": runtimes,
        }

    def list_sessions(self, *, user_id: str, workspace_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for (uid, wid, _sid), sess in list(self._sessions.items()):
            if uid == user_id and wid == workspace_id and sess.alive:
                out.append(sess.to_dict())
        out.sort(key=lambda item: item["created_at"])
        return out

    def get_session(self, *, user_id: str, workspace_id: str, session_id: str) -> Optional[PtySession]:
        return self._sessions.get((user_id, workspace_id, session_id))

    def _check_limits(self, *, user_id: str, workspace_id: str) -> None:
        cfg = get_settings()
        ws_count = sum(
            1
            for (uid, wid, _sid), sess in self._sessions.items()
            if uid == user_id and wid == workspace_id and sess.alive
        )
        user_count = sum(
            1 for (uid, _wid, _sid), sess in self._sessions.items() if uid == user_id and sess.alive
        )
        if ws_count >= int(cfg.TERMINAL_PTY_MAX_SESSIONS_PER_WORKSPACE):
            raise ValidationError(
                f"Maximum {cfg.TERMINAL_PTY_MAX_SESSIONS_PER_WORKSPACE} open terminal tabs reached for this workspace. Close an unused tab first."
            )
        if user_count >= int(cfg.TERMINAL_PTY_MAX_SESSIONS_PER_USER):
            raise ValidationError(
                f"Maximum {cfg.TERMINAL_PTY_MAX_SESSIONS_PER_USER} open terminal tabs reached for your account. Close an unused tab first."
            )

    def _build_container_env(self, spec: Any) -> dict[str, str]:
        safe_cache = filter_safe_env(dict(spec.cache_env or {}), allow_runtime_overrides=True)
        env = {
            "HOME": "/tmp",
            "TERM": "xterm-256color",
            "COLORTERM": "truecolor",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PS1": r"\[\033[1;32m\]ascen\[\033[0m\]:\[\033[1;34m\]\w\[\033[0m\]\$ ",
            **safe_cache,
        }
        if spec.id == "dev":
            env["PATH"] = "/usr/local/bin:/opt/java/openjdk/bin:/usr/share/maven/bin:/tmp/.pip/user/bin:/tmp/.npm-global/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"
            env["JAVA_HOME"] = "/opt/java/openjdk"
            env["MAVEN_HOME"] = "/usr/share/maven"
            env["MAVEN_CONFIG"] = "/tmp/.m2"
            env["MAVEN_OPTS"] = "-Duser.home=/tmp -Dmaven.repo.local=/tmp/.m2/repository -Djansi.mode=off"
            env["HOST"] = "0.0.0.0"
        return env

    def _spawn_container_and_pty_sync(
        self,
        *,
        user_id: str,
        workspace_id: str,
        workspace_dir: Path,
        session_id: str,
        runtime_key: str,
        spec: Any,
        allow_network: bool,
        cols: int,
        rows: int,
    ) -> PtySession:
        cfg = get_settings()
        validated_dir = docker_runner.validate_workspace_path(user_id, workspace_dir)
        client = self._get_docker_client()

        # Verify image is present locally (never silently pull arbitrary/missing images)
        try:
            client.images.get(spec.image)
        except ImageNotFound:
            raise RuntimeError(
                f"Docker image '{spec.image}' is not pulled locally yet. Run: docker pull {spec.image}"
            )

        container_name = f"ascen-pty-{user_id[:8]}-{workspace_id[:8]}-{session_id[:12]}-{uuid.uuid4().hex[:6]}"
        container_name = re.sub(r"[^a-zA-Z0-9_.\-]", "-", container_name)
        tmpfs_size = spec.default_tmpfs_size if spec.default_tmpfs_size in _DEV_TMPFS_SIZES else _SAFE_TMPFS_DEFAULT
        container_env = self._build_container_env(spec)
        mem_limit = "1024m" if runtime_key == "dev" else _parse_memory_bytes(cfg.SANDBOX_MEMORY_LIMIT)
        pids_limit = max(128, int(cfg.SANDBOX_PIDS_LIMIT)) if runtime_key == "dev" else max(64, int(cfg.SANDBOX_PIDS_LIMIT))

        # Bind mount workspace read-write; host path was strictly validated above.
        bind_src = str(validated_dir.resolve())
        if os.name == "nt":
            bind_src = bind_src.replace("\\", "/")

        port_bindings = (
            {f"{p}/tcp": ("127.0.0.1", None) for p in PTY_FORWARDED_PORTS}
            if allow_network
            else None
        )

        container = client.containers.run(
            image=spec.image,
            command=_CONTAINER_KEEPALIVE_CMD,
            name=container_name,
            detach=True,
            tty=False,
            stdin_open=False,
            working_dir="/workspace",
            volumes={bind_src: {"bind": "/workspace", "mode": "rw"}},
            ports=port_bindings,
            environment=container_env,
            user="65534:65534",
            read_only=True,
            tmpfs={"/tmp": f"rw,nosuid,size={tmpfs_size}"},
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            ipc_mode="none",
            network_mode="bridge" if allow_network else "none",
            mem_limit=mem_limit,
            memswap_limit=mem_limit,
            nano_cpus=_parse_nano_cpus(cfg.SANDBOX_CPU_LIMIT),
            pids_limit=pids_limit,
            labels={
                "ascen.kind": "pty_terminal",
                "ascen.user_id": user_id,
                "ascen.workspace_id": workspace_id,
                "ascen.session_id": session_id,
                "ascen.runtime": runtime_key,
            },
        )

        port_map: dict[str, int] = {}
        if allow_network:
            try:
                container.reload()
                raw_ports = (container.attrs.get("NetworkSettings") or {}).get("Ports") or {}
                for c_port_key, host_bindings in raw_ports.items():
                    if not host_bindings:
                        continue
                    c_port = str(c_port_key).split("/", 1)[0]
                    h_port = host_bindings[0].get("HostPort")
                    if c_port and h_port:
                        port_map[c_port] = int(h_port)
            except Exception as exc:
                logger.debug("PTY port map read skipped err=%s", type(exc).__name__)

        try:
            exec_meta = client.api.exec_create(
                container.id,
                _INTERACTIVE_SHELL_CMD,
                stdin=True,
                stdout=True,
                stderr=True,
                tty=True,
                workdir="/workspace",
                user="65534:65534",
                environment=container_env,
            )
            exec_id = exec_meta["Id"]
            sock = client.api.exec_start(exec_id, socket=True, tty=True)
            try:
                client.api.exec_resize(exec_id, height=rows, width=cols)
            except Exception:
                pass
        except Exception:
            try:
                container.remove(force=True)
            except Exception:
                pass
            raise

        return PtySession(
            session_id=session_id,
            user_id=user_id,
            workspace_id=workspace_id,
            runtime=runtime_key,
            image=spec.image,
            container_id=container.id,
            container_name=container_name,
            exec_id=exec_id,
            allow_network=bool(allow_network),
            cols=cols,
            rows=rows,
            ports=port_map,
            sock=sock,
        )

    def _start_reader_thread(self, sess: PtySession, loop: asyncio.AbstractEventLoop) -> None:
        max_buf = int(get_settings().TERMINAL_PTY_OUTPUT_BUFFER_BYTES)

        def _pump() -> None:
            try:
                while sess.alive and sess.sock is not None:
                    try:
                        chunk = _read_chunk_from_socket(sess.sock, 4096)
                    except OSError:
                        break
                    except Exception:
                        break
                    if not chunk:
                        break
                    sess.last_activity = time.monotonic()
                    sess.append_output(chunk, max_buf)
                    ws = sess.active_ws
                    target_loop = sess.loop or loop
                    if ws is not None and target_loop is not None and not target_loop.is_closed():
                        text = chunk.decode("utf-8", errors="replace")
                        try:
                            asyncio.run_coroutine_threadsafe(
                                ws.send_json({"type": "output", "data": text}),
                                target_loop,
                            )
                        except Exception:
                            pass
            finally:
                exit_code = None
                try:
                    client = self._get_docker_client()
                    info = client.api.exec_inspect(sess.exec_id)
                    exit_code = info.get("ExitCode")
                except Exception:
                    pass
                was_alive = sess.alive
                sess.alive = False
                sess.exit_code = exit_code if exit_code is not None else 0
                _close_socket_quietly(sess.sock)
                sess.sock = None
                ws = sess.active_ws
                target_loop = sess.loop or loop
                if was_alive and ws is not None and target_loop is not None and not target_loop.is_closed():
                    try:
                        asyncio.run_coroutine_threadsafe(
                            ws.send_json({"type": "exit", "code": sess.exit_code}),
                            target_loop,
                        )
                    except Exception:
                        pass
                # Clean up exited container in background
                try:
                    self._remove_container_sync(sess.container_id)
                except Exception:
                    pass
                self._sessions.pop((sess.user_id, sess.workspace_id, sess.session_id), None)

        thread = threading.Thread(target=_pump, name=f"pty-{sess.session_id}", daemon=True)
        sess.reader_thread = thread
        thread.start()

    def _remove_container_sync(self, container_id: str) -> None:
        if not container_id:
            return
        try:
            client = self._get_docker_client()
            client.api.remove_container(container_id, force=True, v=True)
        except DockerNotFound:
            pass
        except Exception as exc:
            logger.debug("PTY container cleanup skipped id=%s err=%s", container_id[:12], type(exc).__name__)

    def _has_dev_image_sync(self) -> bool:
        try:
            client = self._get_docker_client()
            client.images.get(DEV_TERMINAL_IMAGE)
            return True
        except Exception:
            return False

    async def get_or_create_session(
        self,
        *,
        user_id: str,
        workspace_id: str,
        workspace_dir: Path,
        session_id: Optional[str],
        runtime: Optional[str],
        allow_network: bool,
        cols: int,
        rows: int,
    ) -> tuple[PtySession, bool]:
        """Returns `(session, created_new)`."""
        await self.cleanup_idle()
        sid = _sanitize_session_id(session_id)
        safe_cols = _clamp_dim(cols, low=20, high=400, default=100)
        safe_rows = _clamp_dim(rows, low=5, high=200, default=28)
        dev_present = await asyncio.to_thread(self._has_dev_image_sync)
        rt_key, spec = _resolve_terminal_runtime(runtime, dev_image_present=dev_present)

        key = (user_id, workspace_id, sid)
        async with self._lock:
            existing = self._sessions.get(key)
            if existing is not None and existing.alive:
                existing.last_activity = time.monotonic()
                return existing, False

            self._check_limits(user_id=user_id, workspace_id=workspace_id)
            sess = await asyncio.to_thread(
                self._spawn_container_and_pty_sync,
                user_id=user_id,
                workspace_id=workspace_id,
                workspace_dir=workspace_dir,
                session_id=sid,
                runtime_key=rt_key,
                spec=spec,
                allow_network=allow_network,
                cols=safe_cols,
                rows=safe_rows,
            )
            self._sessions[key] = sess
            loop = asyncio.get_running_loop()
            sess.loop = loop
            self._start_reader_thread(sess, loop)
            return sess, True

    async def write_input(self, sess: PtySession, data: str) -> None:
        if not sess.alive or sess.sock is None or not data:
            return
        payload = data.encode("utf-8", errors="ignore")
        if not payload:
            return
        sess.last_activity = time.monotonic()

        def _do_write() -> None:
            with sess.write_lock:
                if sess.alive and sess.sock is not None:
                    _write_all_to_socket(sess.sock, payload)

        await asyncio.to_thread(_do_write)

    async def resize(self, sess: PtySession, cols: int, rows: int) -> None:
        if not sess.alive:
            return
        safe_cols = _clamp_dim(cols, low=20, high=400, default=sess.cols)
        safe_rows = _clamp_dim(rows, low=5, high=200, default=sess.rows)
        sess.cols = safe_cols
        sess.rows = safe_rows
        sess.last_activity = time.monotonic()

        def _do_resize() -> None:
            try:
                client = self._get_docker_client()
                client.api.exec_resize(sess.exec_id, height=safe_rows, width=safe_cols)
            except Exception:
                pass

        await asyncio.to_thread(_do_resize)

    async def kill_session(self, *, user_id: str, workspace_id: str, session_id: str) -> bool:
        key = (user_id, workspace_id, session_id)
        async with self._lock:
            sess = self._sessions.pop(key, None)
        if sess is None:
            return False
        sess.alive = False
        sess.active_ws = None
        _close_socket_quietly(sess.sock)
        sess.sock = None
        await asyncio.to_thread(self._remove_container_sync, sess.container_id)
        return True

    async def cleanup_idle(self) -> int:
        ttl = max(60, int(get_settings().TERMINAL_PTY_IDLE_TIMEOUT_SECONDS))
        now = time.monotonic()
        stale: list[tuple[str, str, str]] = []
        for key, sess in list(self._sessions.items()):
            if not sess.alive:
                stale.append(key)
            elif sess.active_ws is None and (now - sess.last_activity) > ttl:
                stale.append(key)
        removed = 0
        for uid, wid, sid in stale:
            if await self.kill_session(user_id=uid, workspace_id=wid, session_id=sid):
                removed += 1
        return removed

    async def shutdown_all(self) -> None:
        keys = list(self._sessions.keys())
        for uid, wid, sid in keys:
            try:
                await self.kill_session(user_id=uid, workspace_id=wid, session_id=sid)
            except Exception:
                pass
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None


pty_terminal_manager = PtyTerminalManager()
