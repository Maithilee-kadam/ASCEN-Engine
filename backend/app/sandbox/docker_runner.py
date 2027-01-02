import asyncio
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.core.logging import logger
from app.sandbox.runtime_registry import (
    ALLOWED_CONTAINER_IMAGES,
    RUNTIME_PROFILES,
    RUNTIME_REGISTRY,
    get_runtime_spec,
    is_allowlisted_image,
)

# Strictly allowlisted container target paths for optional read-only pre-warmed caches
ALLOWED_CACHE_MOUNT_PATHS: frozenset[str] = frozenset(
    spec.cache_mount_path for spec in RUNTIME_REGISTRY.values() if spec.cache_mount_path
)
from app.security.api_keys import active_dynamic_secret_values

# Conservative default resource & security limits for isolated container runs
MAX_LOG_CHARS = 12000
_SAFE_TMPFS_SIZES = {"64m", "128m", "256m"}
_FORBIDDEN_ENV_KEY_RE = re.compile(r"(?i)(key|secret|token|pass|auth|credential|cookie|jwt)")
_UNTRUSTED_ENV_BLOCK_RE = re.compile(
    r"(?i)^(?:LD_PRELOAD|LD_LIBRARY_PATH|NODE_OPTIONS|PYTHONPATH|PYTHONHOME|PYTHONSTARTUP|"
    r"JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS|MAVEN_OPTS|MAVEN_CONFIG|GRADLE_OPTS|"
    r"GRADLE_USER_HOME|RUBYOPT|PERL5OPT|BASH_ENV|ENV|IFS|PATH|HOME|PIP_CACHE_DIR|PYTHONUSERBASE|"
    r"PIP_INDEX_URL|PIP_TRUSTED_HOST|NPM_CONFIG_CACHE|NPM_CONFIG_REGISTRY|"
    r"CARGO_HOME|GOCACHE|GOPATH|GOMODCACHE|COMPOSER_HOME|BUNDLE_USER_HOME|GEM_HOME|"
    r"DOTNET_CLI_HOME|NUGET_PACKAGES|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|NO_PROXY)$"
)
_DOCKER_OP_SEMAPHORE: Optional[asyncio.Semaphore] = None


def get_docker_semaphore() -> asyncio.Semaphore:
    global _DOCKER_OP_SEMAPHORE
    if _DOCKER_OP_SEMAPHORE is None:
        limit = max(1, int(get_settings().SANDBOX_MAX_CONCURRENT_DOCKER_OPS))
        _DOCKER_OP_SEMAPHORE = asyncio.Semaphore(limit)
    return _DOCKER_OP_SEMAPHORE


def minimal_docker_env() -> dict[str, str]:
    """Minimal subprocess env for Docker CLI calls so host API keys/JWTs never leak."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    # Windows Docker Desktop context lookup only needs standard OS profile pointers if present
    if os.name == "nt":
        for k in ("SystemRoot", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
            val = os.environ.get(k)
            if val:
                env[k] = val
    return env


def filter_safe_env(
    extra_env: Optional[dict[str, str]],
    *,
    allow_runtime_overrides: bool = False,
) -> dict[str, str]:
    """Shared allowlist-style filter for non-secret runtime cache/config env vars."""
    clean: dict[str, str] = {}
    for ek, ev in (extra_env or {}).items():
        key_s = str(ek).strip()
        val_s = str(ev).strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_s):
            continue
        if _FORBIDDEN_ENV_KEY_RE.search(key_s):
            continue
        if not allow_runtime_overrides and _UNTRUSTED_ENV_BLOCK_RE.match(key_s):
            continue
        if "\x00" in val_s or "\n" in val_s or len(val_s) > 256:
            continue
        clean[key_s] = val_s
    return clean


async def read_stream_bounded_ex(
    stream: Optional[asyncio.StreamReader],
    max_bytes: int,
) -> tuple[bytes, bool]:
    """Reads up to `max_bytes` from an async stream, drains remainder, and reports truncation."""
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        if total < max_bytes:
            keep = max_bytes - total
            chunks.append(chunk[:keep])
            total += min(len(chunk), keep)
            if len(chunk) > keep:
                truncated = True
        else:
            truncated = True
    return b"".join(chunks), truncated


async def read_stream_bounded(stream: Optional[asyncio.StreamReader], max_bytes: int) -> bytes:
    """Reads up to `max_bytes` from an async stream and drains any remainder safely."""
    data, _ = await read_stream_bounded_ex(stream, max_bytes)
    return data


async def _write_stdin_safely(
    stream: Optional[asyncio.StreamWriter],
    data: Optional[bytes],
) -> None:
    """Writes stdin bytes and closes stream cleanly without failing on early process exit."""
    if stream is None:
        return
    try:
        if data:
            stream.write(data)
            await stream.drain()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        try:
            stream.close()
            if hasattr(stream, "wait_closed"):
                await stream.wait_closed()
        except Exception:
            pass


def _map_std_stream(val: Any) -> Any:
    if val == asyncio.subprocess.PIPE:
        return subprocess.PIPE
    if val == asyncio.subprocess.STDOUT:
        return subprocess.STDOUT
    if val == asyncio.subprocess.DEVNULL:
        return subprocess.DEVNULL
    return val


class _SelectorFallbackProcess:
    """Thread-backed subprocess wrapper for Windows SelectorEventLoop (uvicorn --reload)."""

    def __init__(
        self,
        args: tuple[Any, ...],
        *,
        stdin: Any = None,
        stdout: Any = None,
        stderr: Any = None,
        env: Optional[dict[str, str]] = None,
    ) -> None:
        self._popen = subprocess.Popen(
            list(args),
            stdin=_map_std_stream(stdin),
            stdout=_map_std_stream(stdout),
            stderr=_map_std_stream(stderr),
            env=env,
        )
        # Keep streams None so run_process_bounded_ex uses communicate()
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self.pid = self._popen.pid
        self.returncode: Optional[int] = self._popen.returncode

    async def communicate(self, input: Optional[bytes] = None) -> tuple[bytes, bytes]:
        out_b, err_b = await asyncio.to_thread(self._popen.communicate, input)
        self.returncode = self._popen.returncode
        return out_b or b"", err_b or b""

    async def wait(self) -> int:
        rc = await asyncio.to_thread(self._popen.wait)
        self.returncode = rc
        return rc

    def kill(self) -> None:
        self._popen.kill()

    def terminate(self) -> None:
        self._popen.terminate()


async def create_subprocess_compat(
    *args: Any,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    env: Optional[dict[str, str]] = None,
) -> Any:
    """Runs asyncio.create_subprocess_exec, falling back to Popen+to_thread on SelectorEventLoop."""
    try:
        return await asyncio.create_subprocess_exec(
            *args,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=env,
        )
    except NotImplementedError:
        return await asyncio.to_thread(
            _SelectorFallbackProcess,
            args,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=env,
        )


async def run_process_bounded_ex(
    proc: asyncio.subprocess.Process,
    *,
    timeout_seconds: float,
    max_bytes: Optional[int] = None,
    stdin_bytes: Optional[bytes] = None,
) -> tuple[bytes, bytes, bool, bool]:
    """Reads stdout/stderr with hard byte caps, optional stdin delivery, and reap on timeout."""
    cap = max_bytes if max_bytes is not None else int(get_settings().SANDBOX_MAX_LOG_BYTES)
    try:
        if getattr(proc, "stdout", None) is None and getattr(proc, "stderr", None) is None and hasattr(proc, "communicate"):
            comm_coro = proc.communicate(input=stdin_bytes) if stdin_bytes is not None else proc.communicate()
            out_raw, err_raw = await asyncio.wait_for(
                comm_coro,
                timeout=max(1.0, float(timeout_seconds)),
            )
            out_s = out_raw or b""
            err_s = err_raw or b""
            return out_s[:cap], err_s[:cap], len(out_s) > cap, len(err_s) > cap

        tasks: list[Any] = [
            read_stream_bounded_ex(proc.stdout, cap),
            read_stream_bounded_ex(proc.stderr, cap),
        ]
        if getattr(proc, "stdin", None) is not None and stdin_bytes is not None:
            tasks.append(_write_stdin_safely(proc.stdin, stdin_bytes))

        results = await asyncio.wait_for(
            asyncio.gather(*tasks),
            timeout=max(1.0, float(timeout_seconds)),
        )
        out_b, out_trunc = results[0]
        err_b, err_trunc = results[1]
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        return out_b, err_b, out_trunc, err_trunc
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                pass
        raise


async def run_process_bounded(
    proc: asyncio.subprocess.Process,
    *,
    timeout_seconds: float,
    max_bytes: Optional[int] = None,
    stdin_bytes: Optional[bytes] = None,
) -> tuple[bytes, bytes]:
    """Reads stdout/stderr with hard byte caps and terminates/reaps on timeout."""
    out_b, err_b, _, _ = await run_process_bounded_ex(
        proc,
        timeout_seconds=timeout_seconds,
        max_bytes=max_bytes,
        stdin_bytes=stdin_bytes,
    )
    return out_b, err_b

_FORBIDDEN_CMD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("docker_socket", re.compile(r"docker\.sock|/var/run/docker", re.IGNORECASE)),
    ("privileged_flag", re.compile(r"--privileged\b|--cap-add\b|--pid\s*=\s*host|--network\s*=\s*host", re.IGNORECASE)),
    ("host_root_mount", re.compile(r"(?:^|\s)-v\s+/(?:\s|:)", re.IGNORECASE)),
    ("destructive_root_rm", re.compile(r"\brm\s+-[a-z]*r[a-z]*f?\s+/(?:\s|$|\*)", re.IGNORECASE)),
    ("fork_bomb", re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;", re.IGNORECASE)),
    ("sudo_escalation", re.compile(r"\b(?:sudo|su\s+-|chroot|nsenter)\b", re.IGNORECASE)),
]


def resolve_docker_binary() -> Optional[str]:
    """Resolves docker CLI binary from PATH or fixed Windows Docker Desktop install locations."""
    found = shutil.which("docker")
    if found:
        return found
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            os.path.join(local_app, "Programs", "DockerDesktop", "resources", "bin", "docker.exe") if local_app else "",
            r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
        ]
        for cand in candidates:
            if cand and os.path.isfile(cand):
                return cand
    return None


def resolve_runtime_profile(runtime: str | None) -> tuple[str, dict[str, Any]]:
    try:
        spec = get_runtime_spec(runtime)
    except ValueError as exc:
        raise ValidationError(str(exc))
    if not spec.image or spec.id not in RUNTIME_PROFILES:
        raise ValidationError(
            f"Runtime '{spec.id}' has no pinned runnable container image ({spec.notes or spec.support_status})."
        )
    return spec.id, RUNTIME_PROFILES[spec.id]


def validate_sandbox_command(command: str) -> str:
    """Validates a shell command string before passing it to an isolated Docker container."""
    clean = (command or "").strip()
    if not clean:
        raise ValidationError("Command cannot be empty.")
    if len(clean) > 2000:
        raise ValidationError("Command exceeds maximum length of 2,000 characters.")
    if "\x00" in clean:
        raise ValidationError("Command contains invalid null bytes.")
    for label, pat in _FORBIDDEN_CMD_PATTERNS:
        if pat.search(clean):
            raise ValidationError(f"Command rejected by sandbox security policy ({label}).")
    return clean


@dataclass
class SandboxConfig:
    image: str = "python:3.12-slim"
    command: list[str] = field(default_factory=list)
    cpu_limit: str = "1.0"
    memory_limit: str = "512m"
    pids_limit: int = 64
    timeout_seconds: int = 90
    allow_network: bool = False
    read_only_root: bool = True
    workdir: str = "/workspace"
    writable_mount: bool = False
    extra_env: dict[str, str] = field(default_factory=dict)
    tmpfs_size: str = "64m"
    stdin_data: Optional[str] = None
    entrypoint: Optional[str] = None
    max_output_bytes: Optional[int] = None
    # Optional read-only pre-warmed dependency cache mounts: tuple of (host_dir, allowlisted_container_target)
    read_only_cache_mounts: tuple[tuple[str, str], ...] = ()
    # Optional verification-scoped internal-only Docker bridge (mutually exclusive with allow_network=True)
    internal_network_name: Optional[str] = None
    network_alias: Optional[str] = None


@dataclass
class ExecutionResult:
    execution_id: str
    status: str  # passed | failed | timeout | cancelled | sandbox_unavailable | error
    isolated: bool
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    error_message: Optional[str] = None
    limitation: Optional[str] = None
    image: Optional[str] = None
    network_enabled: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id,
            "status": self.status,
            "isolated": self.isolated,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "error_message": self.error_message,
            "limitation": self.limitation,
            "network_enabled": self.network_enabled,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "timed_out": self.timed_out,
        }


def redact_secrets(text: str) -> str:
    """Strips known API keys, JWT secrets, and common bearer/key tokens from execution logs."""
    out = text or ""
    settings = get_settings()
    candidates = list(settings.configured_secret_values()) + list(active_dynamic_secret_values())
    for secret in candidates:
        if secret and len(secret) >= 8 and secret in out:
            out = out.replace(secret, "[REDACTED]")
    out = re.sub(r"(?i)(sk-or-v1-|AIza|hf_|co-)[A-Za-z0-9_\-]{12,}", "[REDACTED]", out)
    out = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.]{20,}", r"\1[REDACTED]", out)
    return out[:MAX_LOG_CHARS]


class DockerSandboxRunner:
    """Secure, restricted Docker container execution engine.

    Security guarantees:
    - Never executes generated code directly on the host machine.
    - Never forwards host environment variables, API keys, JWT secrets, or DB paths.
    - Drops all Linux capabilities, enforces no-new-privileges, PID/CPU/memory limits.
    - Disables container networking (`--network none`) unless explicitly approved.
    - Runs as unprivileged user (65534:65534) with read-only root filesystem.
    - Supports execution cancellation (`docker rm -f`) and guaranteed cleanup.
    """

    def __init__(self) -> None:
        self._active_containers: dict[str, str] = {}
        self._active_owners: dict[str, str] = {}
        self._cancelled_ids: set[str] = set()

    def _configured_limits(self) -> dict[str, Any]:
        cfg = get_settings()
        return {
            "cpu": str(cfg.SANDBOX_CPU_LIMIT),
            "memory": str(cfg.SANDBOX_MEMORY_LIMIT),
            "pids": int(cfg.SANDBOX_PIDS_LIMIT),
            "timeout_seconds": int(cfg.SANDBOX_DEFAULT_TIMEOUT_SECONDS),
        }

    def detect_availability(self) -> dict[str, Any]:
        """Checks whether Docker CLI and daemon are available without modifying host state."""
        docker_bin = resolve_docker_binary()
        limits = self._configured_limits()
        if not docker_bin:
            return {
                "available": False,
                "mode": "static_only",
                "reason": "Docker CLI is not installed on this host.",
                "safe_alternative": "Non-executing static verification (AST syntax, config JSON/XML parsing, import & API alignment, security scan).",
                "network_default": "disabled",
                "limits": limits,
            }
        for attempt in range(2):
            try:
                proc = subprocess.run(
                    [docker_bin, "info", "--format", "{{.ServerVersion}}"],
                    capture_output=True,
                    text=True,
                    timeout=12,
                    check=False,
                    env=minimal_docker_env(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return {
                        "available": True,
                        "mode": "docker_isolated",
                        "server_version": proc.stdout.strip(),
                        "network_default": "disabled",
                        "limits": limits,
                    }
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                return {
                    "available": False,
                    "mode": "static_only",
                    "reason": "Docker CLI is present, but the Docker daemon is not running or inaccessible.",
                    "safe_alternative": "Non-executing static verification (AST syntax, config JSON/XML parsing, import & API alignment, security scan).",
                    "network_default": "disabled",
                    "limits": limits,
                }
            except Exception:
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                return {
                    "available": False,
                    "mode": "static_only",
                    "reason": "Could not query Docker daemon status.",
                    "safe_alternative": "Non-executing static verification only.",
                    "network_default": "disabled",
                    "limits": limits,
                }

    async def detect_availability_async(self) -> dict[str, Any]:
        """Non-blocking Docker daemon probe with bounded concurrency."""
        async with get_docker_semaphore():
            return await asyncio.to_thread(self.detect_availability)

    def list_local_images(self) -> Optional[set[str]]:
        """Lists locally present Docker repository:tag image names (read-only; never pulls)."""
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return None
        try:
            proc = subprocess.run(
                [docker_bin, "images", "--format", "{{.Repository}}:{{.Tag}}"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
                env=minimal_docker_env(),
            )
            if proc.returncode != 0:
                return None
            return {ln.strip() for ln in proc.stdout.splitlines() if ln.strip() and "<none>" not in ln}
        except Exception:
            return None

    async def list_local_images_async(self) -> Optional[set[str]]:
        """Non-blocking local image listing with bounded concurrency."""
        async with get_docker_semaphore():
            return await asyncio.to_thread(self.list_local_images)

    async def pull_allowlisted_image(self, image: str, timeout_seconds: int = 300) -> dict[str, Any]:
        """Pulls a strictly allowlisted runtime image. Rejects arbitrary/untrusted image names."""
        clean_img = (image or "").strip()
        if not is_allowlisted_image(clean_img):
            raise ValidationError(f"Image '{clean_img}' is not in the approved ASCEN Engine runtime registry.")
        avail = await self.detect_availability_async()
        if not avail.get("available"):
            return {
                "status": "sandbox_unavailable",
                "image": clean_img,
                "error_message": avail.get("reason", "Docker unavailable."),
            }
        docker_bin = resolve_docker_binary() or "docker"
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "pull", clean_img,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                stdout_b, stderr_b = await run_process_bounded(
                    proc,
                    timeout_seconds=max(30, int(timeout_seconds)),
                )
                return {
                    "status": "pulled" if proc.returncode == 0 else "failed",
                    "image": clean_img,
                    "exit_code": proc.returncode,
                    "stdout": redact_secrets(stdout_b.decode("utf-8", errors="replace")),
                    "stderr": redact_secrets(stderr_b.decode("utf-8", errors="replace")),
                }
            except asyncio.TimeoutError:
                return {
                    "status": "timeout",
                    "image": clean_img,
                    "error_message": f"Image pull exceeded {timeout_seconds}s timeout.",
                }
            except OSError as exc:
                logger.warning(f"Image pull OS error [{clean_img}]: {type(exc).__name__}")
                return {
                    "status": "error",
                    "image": clean_img,
                    "error_message": "Could not execute Docker CLI to pull image.",
                }
            except Exception as exc:
                logger.warning(f"Image pull error [{clean_img}]: {type(exc).__name__}")
                return {
                    "status": "error",
                    "image": clean_img,
                    "error_message": "Image pull failed unexpectedly.",
                }

    def validate_workspace_path(self, user_id: str, workspace_dir: Path) -> Path:
        """Ensures the mount path is strictly inside the authenticated user's storage root."""
        settings = get_settings()
        safe_user = os.path.basename(user_id or "")
        if not safe_user or safe_user != user_id or ".." in user_id:
            raise ValidationError("Invalid user workspace scope.")
        user_root = (settings.storage_path / safe_user).resolve()
        resolved = workspace_dir.resolve()
        try:
            resolved.relative_to(user_root)
        except ValueError:
            raise ValidationError("Execution workspace path escapes user storage scope.")
        if not resolved.exists() or not resolved.is_dir():
            raise ValidationError("Execution workspace directory does not exist.")
        return resolved

    def build_docker_args(
        self,
        *,
        container_name: str,
        workspace_dir: Path,
        config: SandboxConfig,
    ) -> list[str]:
        """Builds a locked-down `docker run` argument vector with zero host secret leakage."""
        if config.image not in ALLOWED_CONTAINER_IMAGES:
            raise ValidationError(f"Unsupported sandbox image: {config.image}")
        if not config.command:
            raise ValidationError("Sandbox execution command cannot be empty.")

        docker_bin = resolve_docker_binary() or "docker"
        tmpfs_sz = config.tmpfs_size if config.tmpfs_size in _SAFE_TMPFS_SIZES else "64m"
        mount_mode = "rw" if config.writable_mount else "ro"
        if config.internal_network_name:
            if config.allow_network:
                raise ValidationError("internal_network_name cannot be combined with allow_network=True.")
            if not re.fullmatch(r"ascen-ver-[a-f0-9]{12,24}", str(config.internal_network_name)):
                raise ValidationError(f"Invalid internal verification network name: {config.internal_network_name}")
            net_arg = str(config.internal_network_name)
        else:
            net_arg = "bridge" if config.allow_network else "none"
        args = [
            docker_bin, "run",
            "--rm",
            "--name", container_name,
            "--cpus", str(config.cpu_limit),
            "--memory", str(config.memory_limit),
            "--memory-swap", str(config.memory_limit),
            "--pids-limit", str(int(config.pids_limit)),
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--user", "65534:65534",
            "--ipc", "none",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,size={tmpfs_sz}",
            "--network", net_arg,
            "-e", "HOME=/tmp",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-v", f"{workspace_dir.resolve()}:{config.workdir}:{mount_mode}",
            "-w", config.workdir,
        ]
        if config.internal_network_name and config.network_alias:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}", str(config.network_alias)):
                raise ValidationError(f"Invalid network alias: {config.network_alias}")
            args.extend(["--network-alias", str(config.network_alias)])
        # Safe non-secret runtime cache/config env vars (trusted registry cache_env)
        for key_s, val_s in filter_safe_env(config.extra_env, allow_runtime_overrides=True).items():
            args.extend(["-e", f"{key_s}={val_s}"])
        if config.read_only_root:
            args.append("--read-only")
        if config.stdin_data is not None:
            args.append("-i")
        if config.entrypoint:
            ep = str(config.entrypoint).strip()
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", ep) or ".." in ep:
                raise ValidationError(f"Invalid container entrypoint: {ep}")
            args.extend(["--entrypoint", ep])
        # Optional strictly-validated read-only pre-warmed dependency cache mounts (:ro only!)
        for host_src_raw, container_tgt_raw in config.read_only_cache_mounts or ():
            host_src_s = str(host_src_raw or "").strip()
            tgt_s = str(container_tgt_raw or "").strip()
            if not host_src_s or not tgt_s:
                raise ValidationError("Invalid empty read-only cache mount specification.")
            if "\x00" in host_src_s or "\x00" in tgt_s or "docker.sock" in host_src_s.lower():
                raise ValidationError("Unsafe read-only cache mount path rejected.")
            if tgt_s not in ALLOWED_CACHE_MOUNT_PATHS:
                raise ValidationError(f"Cache mount target '{tgt_s}' is not in the allowlisted runtime cache paths.")
            if ".." in Path(host_src_s).parts or Path(host_src_s).name.lower().startswith(".env"):
                raise ValidationError("Unsafe host cache mount path rejected.")
            resolved_cache = Path(host_src_s).resolve()
            if not resolved_cache.exists() or not resolved_cache.is_dir():
                raise ValidationError(f"Pre-warmed cache directory does not exist: {resolved_cache.name}")
            args.extend(["-v", f"{resolved_cache}:{tgt_s}:ro"])
        # Defensive check: never expose Docker socket inside execution containers
        if any("docker.sock" in str(a).lower() for a in args):
            raise ValidationError("Docker socket exposure is strictly forbidden.")
        args.append(config.image)
        args.extend(config.command)
        return args

    async def execute_in_sandbox(
        self,
        *,
        user_id: str,
        workspace_dir: Path,
        config: SandboxConfig,
        execution_id: Optional[str] = None,
    ) -> ExecutionResult:
        """Executes a verification command inside an isolated Docker container.

        Never falls back to host execution when Docker is unavailable.
        """
        exec_id = execution_id or uuid.uuid4().hex
        safe_dir = self.validate_workspace_path(user_id, workspace_dir)
        avail = self.detect_availability()
        if not avail.get("available"):
            return ExecutionResult(
                execution_id=exec_id,
                status="sandbox_unavailable",
                isolated=False,
                exit_code=None,
                stdout="",
                stderr="",
                duration_ms=0,
                error_message="Isolated container runtime (Docker) is not available on this host.",
                limitation=(
                    f"{avail.get('reason', 'Docker unavailable.')} "
                    "Generated code was NOT executed on the host for security."
                ),
                image=config.image,
                network_enabled=False,
            )

        container_name = f"ascen-sbx-{exec_id[:16]}"
        args = self.build_docker_args(
            container_name=container_name,
            workspace_dir=safe_dir,
            config=config,
        )
        self._active_containers[exec_id] = container_name
        self._active_owners[exec_id] = user_id
        start = time.perf_counter()
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            # Launch with minimal Docker CLI env + bounded output capture + optional stdin piping
            stdin_bytes = config.stdin_data.encode("utf-8", errors="replace") if config.stdin_data is not None else None
            proc = await create_subprocess_compat(
                *args,
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=minimal_docker_env(),
            )
            stdout_b, stderr_b, out_trunc, err_trunc = await run_process_bounded_ex(
                proc,
                timeout_seconds=max(int(config.timeout_seconds), 1),
                max_bytes=config.max_output_bytes,
                stdin_bytes=stdin_bytes,
            )
            duration_ms = int((time.perf_counter() - start) * 1000)
            stdout_raw = (stdout_b or b"").decode("utf-8", errors="replace")
            stderr_raw = (stderr_b or b"").decode("utf-8", errors="replace")
            if len(stdout_raw) > MAX_LOG_CHARS:
                out_trunc = True
            if len(stderr_raw) > MAX_LOG_CHARS:
                err_trunc = True
            stdout = redact_secrets(stdout_raw)
            stderr = redact_secrets(stderr_raw)
            if exec_id in self._cancelled_ids:
                return ExecutionResult(
                    execution_id=exec_id,
                    status="cancelled",
                    isolated=True,
                    exit_code=proc.returncode,
                    stdout=stdout,
                    stderr=stderr,
                    duration_ms=duration_ms,
                    error_message="Execution cancelled by user.",
                    image=config.image,
                    network_enabled=config.allow_network,
                    stdout_truncated=out_trunc,
                    stderr_truncated=err_trunc,
                )
            return ExecutionResult(
                execution_id=exec_id,
                status="passed" if proc.returncode == 0 else "failed",
                isolated=True,
                exit_code=proc.returncode,
                stdout=stdout,
                stderr=stderr,
                duration_ms=duration_ms,
                error_message=None if proc.returncode == 0 else "Verification command exited with non-zero status.",
                image=config.image,
                network_enabled=config.allow_network,
                stdout_truncated=out_trunc,
                stderr_truncated=err_trunc,
            )
        except asyncio.TimeoutError:
            await self._force_remove_container(container_name)
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            return ExecutionResult(
                execution_id=exec_id,
                status="timeout",
                isolated=True,
                exit_code=None,
                duration_ms=int((time.perf_counter() - start) * 1000),
                error_message=f"Isolated execution exceeded timeout ({config.timeout_seconds}s) and was terminated.",
                image=config.image,
                network_enabled=config.allow_network,
                timed_out=True,
            )
        except Exception as exc:
            await self._force_remove_container(container_name)
            logger.warning(f"Sandbox execution error [{exec_id[:8]}]: {type(exc).__name__}")
            return ExecutionResult(
                execution_id=exec_id,
                status="error",
                isolated=False,
                exit_code=None,
                duration_ms=int((time.perf_counter() - start) * 1000),
                error_message="Isolated sandbox execution failed to start.",
                image=config.image,
                network_enabled=config.allow_network,
            )
        finally:
            self._active_containers.pop(exec_id, None)
            self._active_owners.pop(exec_id, None)
            self._cancelled_ids.discard(exec_id)

    async def cancel_execution(self, execution_id: str, user_id: Optional[str] = None) -> bool:
        """Cancels a running isolated container execution and cleans up the container."""
        container_name = self._active_containers.get(execution_id)
        if not container_name:
            return False
        owner = self._active_owners.get(execution_id)
        if user_id and owner and owner != user_id:
            return False
        self._cancelled_ids.add(execution_id)
        await self._force_remove_container(container_name)
        return True

    async def _force_remove_container(self, container_name: str) -> bool:
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return False
        for attempt in range(2):
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "rm", "-f", container_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                rc = await asyncio.wait_for(proc.wait(), timeout=10)
                if rc == 0:
                    return True
            except Exception:
                if attempt == 1:
                    return False
                await asyncio.sleep(0.2)
        return False


docker_runner = DockerSandboxRunner()
