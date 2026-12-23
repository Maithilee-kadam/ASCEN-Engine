import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import CodeWorkspace, TerminalExecution
from app.sandbox.docker_runner import (
    RUNTIME_PROFILES,
    DockerSandboxRunner,
    SandboxConfig,
    docker_runner,
    redact_secrets,
    resolve_runtime_profile,
    validate_sandbox_command,
)
from app.services.workspace_service import WorkspaceService, workspace_service
from app.tasks.events import task_event_bus


APPROVAL_TTL_SECONDS = 300


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_command_hash(
    workspace_id: str,
    runtime: str,
    command: str,
    allow_network: bool,
    *,
    user_id: str = "",
    image: str = "",
) -> str:
    payload = f"{user_id}|{workspace_id}|{runtime}|{image}|{command.strip()}|{int(bool(allow_network))}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def serialize_execution(row: TerminalExecution) -> dict[str, Any]:
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "task_id": row.task_id,
        "runtime": row.runtime,
        "image": row.image,
        "command": row.command,
        "status": row.status,
        "isolated": bool(row.isolated),
        "network_enabled": bool(row.network_enabled),
        "exit_code": row.exit_code,
        "stdout": row.stdout,
        "stderr": row.stderr,
        "duration_ms": row.duration_ms,
        "error_message": row.error_message,
        "limitation": row.limitation,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
    }


class TerminalExecutionService:
    """Secure Docker-only terminal execution manager with persisted history.

    Guarantees:
    - Commands NEVER execute directly on the Windows host machine.
    - Explicit approval is required before executing any command.
    - Output (stdout/stderr) is secret-redacted before storage and streaming.
    - When Docker is unavailable, returns honest `sandbox_unavailable` status.
    """

    def __init__(
        self,
        runner: Optional[DockerSandboxRunner] = None,
        ws_service: Optional[WorkspaceService] = None,
    ) -> None:
        self.runner = runner or docker_runner
        self.ws_service = ws_service or workspace_service

    def list_runtimes(self) -> dict[str, Any]:
        avail = self.runner.detect_availability()
        return {
            "docker": avail,
            "runtimes": [
                {"id": key, "label": val["label"], "image": val["image"]}
                for key, val in RUNTIME_PROFILES.items()
            ],
        }

    def list_history(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        rows = (
            db.query(TerminalExecution)
            .filter(
                TerminalExecution.user_id == user_id,
                TerminalExecution.workspace_id == workspace_id,
            )
            .order_by(TerminalExecution.created_at.desc())
            .limit(max(1, min(int(limit), 100)))
            .all()
        )
        return [serialize_execution(r) for r in rows]

    def get_execution(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        execution_id: str,
    ) -> Optional[TerminalExecution]:
        return (
            db.query(TerminalExecution)
            .filter(
                TerminalExecution.id == execution_id,
                TerminalExecution.user_id == user_id,
                TerminalExecution.workspace_id == workspace_id,
            )
            .first()
        )

    async def execute_command(
        self,
        db: Session,
        *,
        ws: CodeWorkspace,
        user_id: str,
        command: str,
        runtime: str = "python",
        timeout_seconds: Optional[int] = None,
        allow_network: bool = False,
        approved: bool = False,
        approval_execution_id: Optional[str] = None,
        command_hash: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_cmd = validate_sandbox_command(command)
        rt_key, profile = resolve_runtime_profile(runtime)
        cfg = get_settings()
        timeout_val = max(
            5,
            min(
                int(timeout_seconds if timeout_seconds is not None else cfg.SANDBOX_DEFAULT_TIMEOUT_SECONDS),
                int(cfg.SANDBOX_MAX_TIMEOUT_SECONDS),
            ),
        )
        expected_hash = compute_command_hash(
            ws.id, rt_key, clean_cmd, allow_network, user_id=user_id, image=profile["image"]
        )

        # Step 1: Always require explicit approval backed by a persisted pending record.
        if not approved:
            row = TerminalExecution(
                workspace_id=ws.id,
                user_id=user_id,
                task_id=task_id,
                runtime=rt_key,
                image=profile["image"],
                command=clean_cmd,
                status="awaiting_approval",
                isolated=False,
                network_enabled=bool(allow_network),
                error_message="Explicit user approval is required before executing this command.",
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            out = serialize_execution(row)
            out["command_hash"] = expected_hash
            out["expires_at"] = (_as_utc(row.created_at) + timedelta(seconds=APPROVAL_TTL_SECONDS)).isoformat()
            return out

        # Step 2: Client-supplied approved=True alone is NEVER trusted.
        # Verify persisted pending execution ID, ownership, workspace, hash, expiry, and single-use status.
        if not approval_execution_id or not command_hash:
            raise ValidationError(
                "Server-verified approval_execution_id and command_hash are required to execute a command."
            )

        row = self.get_execution(
            db,
            user_id=user_id,
            workspace_id=ws.id,
            execution_id=approval_execution_id,
        )
        if not row:
            raise NotFoundError("Pending terminal approval not found for this user and workspace.")

        if row.status != "awaiting_approval":
            raise ValidationError(
                f"Approval request cannot be executed (current status: {row.status})."
            )

        created_utc = _as_utc(row.created_at)
        if created_utc is None or (_utcnow() - created_utc) > timedelta(seconds=APPROVAL_TTL_SECONDS):
            row.status = "cancelled"
            row.error_message = "Approval request expired before execution."
            row.completed_at = _utcnow()
            db.commit()
            raise ValidationError("Approval request has expired. Please submit the command again.")

        stored_hash = compute_command_hash(
            row.workspace_id,
            row.runtime,
            row.command,
            bool(row.network_enabled),
            user_id=row.user_id,
            image=row.image,
        )
        if (
            not hmac.compare_digest(str(command_hash).strip(), stored_hash)
            or not hmac.compare_digest(expected_hash, stored_hash)
            or row.runtime != rt_key
            or row.command != clean_cmd
            or bool(row.network_enabled) != bool(allow_network)
        ):
            raise ValidationError(
                "Approval verification failed: command, runtime, network flag, or hash does not match the pending request."
            )

        # Atomic single-use claim prevents replay/race execution of the same pending approval
        claimed = (
            db.query(TerminalExecution)
            .filter(
                TerminalExecution.id == row.id,
                TerminalExecution.user_id == user_id,
                TerminalExecution.workspace_id == ws.id,
                TerminalExecution.status == "awaiting_approval",
            )
            .update({"status": "running"}, synchronize_session=False)
        )
        db.commit()
        if claimed != 1:
            raise ValidationError("Approval request has already been used or cancelled.")
        db.refresh(row)

        await task_event_bus.broadcast(
            user_id,
            "terminal_started",
            {"workspace_id": ws.id, "execution_id": row.id, "command": clean_cmd, "runtime": rt_key},
        )

        ws_files_dir = self.ws_service.get_files_dir(user_id, ws.id)
        sbx_cfg = SandboxConfig(
            image=profile["image"],
            command=[*profile["shell"], clean_cmd],
            cpu_limit=cfg.SANDBOX_CPU_LIMIT,
            memory_limit=cfg.SANDBOX_MEMORY_LIMIT,
            pids_limit=cfg.SANDBOX_PIDS_LIMIT,
            timeout_seconds=timeout_val,
            allow_network=bool(allow_network),
            read_only_root=True,
            workdir="/workspace",
            writable_mount=True,
            extra_env=dict(profile.get("cache_env") or {}),
            tmpfs_size=str(profile.get("tmpfs_size") or "64m"),
        )

        res = await self.runner.execute_in_sandbox(
            user_id=user_id,
            workspace_dir=ws_files_dir,
            config=sbx_cfg,
            execution_id=row.id,
        )

        row.status = res.status
        row.isolated = bool(res.isolated)
        row.exit_code = res.exit_code
        row.stdout = redact_secrets(res.stdout)
        row.stderr = redact_secrets(res.stderr)
        row.duration_ms = int(res.duration_ms or 0)
        row.error_message = res.error_message
        row.limitation = res.limitation
        row.completed_at = _utcnow()
        db.commit()
        db.refresh(row)

        serialized = serialize_execution(row)
        await task_event_bus.broadcast(
            user_id,
            "terminal_completed",
            serialized,
        )
        return serialized

    async def cancel_execution(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        execution_id: str,
    ) -> dict[str, Any]:
        row = self.get_execution(db, user_id=user_id, workspace_id=workspace_id, execution_id=execution_id)
        if not row:
            raise NotFoundError("Terminal execution not found.")
        if row.status in ("passed", "failed", "timeout", "cancelled", "sandbox_unavailable", "error"):
            return serialize_execution(row)
        await self.runner.cancel_execution(execution_id, user_id=user_id)
        row.status = "cancelled"
        row.error_message = "Execution cancelled by user."
        row.completed_at = _utcnow()
        db.commit()
        db.refresh(row)
        serialized = serialize_execution(row)
        await task_event_bus.broadcast(user_id, "terminal_cancelled", serialized)
        return serialized


terminal_service = TerminalExecutionService()
