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
from app.security.api_keys import active_dynamic_secret_values

# Conservative default resource & security limits for isolated container runs
MAX_LOG_CHARS = 12000
ALLOWED_CONTAINER_IMAGES = {
    "python:3.12-slim",
    "node:20-alpine",
    "maven:3.9-eclipse-temurin-17",
    "gradle:8-jdk17",
    "golang:1.22-alpine",
    "rust:1.80-slim",
    "gcc:14",
    "composer:2",
}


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

    def detect_availability(self) -> dict[str, Any]:
        """Checks whether Docker CLI and daemon are available without modifying host state."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return {
                "available": False,
                "mode": "static_only",
                "reason": "Docker CLI is not installed on this host.",
                "safe_alternative": "Non-executing static verification (AST syntax, config JSON/XML parsing, import & API alignment, security scan).",
                "network_default": "disabled",
                "limits": {
                    "cpu": "1.0",
                    "memory": "512m",
                    "pids": 64,
                    "timeout_seconds": 90,
                },
            }
        try:
            proc = subprocess.run(
                [docker_bin, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {
                    "available": True,
                    "mode": "docker_isolated",
                    "server_version": proc.stdout.strip(),
                    "network_default": "disabled",
                    "limits": {
                        "cpu": "1.0",
                        "memory": "512m",
                        "pids": 64,
                        "timeout_seconds": 90,
                    },
                }
            return {
                "available": False,
                "mode": "static_only",
                "reason": "Docker CLI is present, but the Docker daemon is not running or inaccessible.",
                "safe_alternative": "Non-executing static verification (AST syntax, config JSON/XML parsing, import & API alignment, security scan).",
                "network_default": "disabled",
            }
        except Exception:
            return {
                "available": False,
                "mode": "static_only",
                "reason": "Could not query Docker daemon status.",
                "safe_alternative": "Non-executing static verification only.",
                "network_default": "disabled",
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

        mount_mode = "rw" if config.writable_mount else "ro"
        args = [
            "docker", "run",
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
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "--network", "bridge" if config.allow_network else "none",
            "-e", "HOME=/tmp",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-v", f"{workspace_dir.resolve()}:{config.workdir}:{mount_mode}",
            "-w", config.workdir,
        ]
        if config.read_only_root:
            args.append("--read-only")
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
            # Launch with a clean minimal environment (never pass host API keys/JWTs!)
            minimal_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=minimal_env,
            )
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=max(int(config.timeout_seconds), 5),
            )
            duration_ms = int((time.perf_counter() - start) * 1000)
            stdout = redact_secrets((stdout_b or b"").decode("utf-8", errors="replace"))
            stderr = redact_secrets((stderr_b or b"").decode("utf-8", errors="replace"))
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

    async def _force_remove_container(self, container_name: str) -> None:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                docker_bin, "rm", "-f", container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=10)
        except Exception:
            pass


docker_runner = DockerSandboxRunner()
