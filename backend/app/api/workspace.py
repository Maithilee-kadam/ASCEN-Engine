import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile, status
from sqlalchemy.orm import Session
from app.agent.coding_loop import coding_agent_loop
from app.agent.workspace_editor import workspace_editor
from app.core.config import get_settings
from app.core.exceptions import AscenException, AuthenticationError, NotFoundError, ValidationError
from app.core.logging import logger
from app.database.models import CodeWorkspace, Conversation, Project, RuntimePullApproval, Task, User, VerificationNetworkApproval
from app.database.session import SessionLocal, get_db
from app.router.quota import quota_tracker
from app.sandbox.docker_runner import docker_runner
from app.sandbox.runtime_registry import is_allowlisted_image, list_runtime_registry
from app.sandbox.service_manager import service_manager
from app.sandbox.universal_verifier import universal_verifier
from app.tasks.events import task_event_bus
from app.tasks.manager import task_manager
from app.schemas.workspace import (
    RuntimePullRequest,
    ServiceStartRequest,
    WorkspaceActionResponse,
    WorkspaceAiActionRequest,
    WorkspaceApplyFileRequest,
    WorkspaceApplyRequest,
    WorkspaceDetailResponse,
    WorkspaceEditRequest,
    WorkspaceFileDeleteRequest,
    WorkspaceFileRenameRequest,
    WorkspaceFileResponse,
    WorkspaceFileWriteRequest,
    WorkspaceRejectFileRequest,
    WorkspaceSummaryResponse,
    WorkspaceTerminalRunRequest,
    WorkspaceVerifyRequest,
)
from app.security.dependencies import get_current_user, get_user_from_token
from app.services.terminal_service import terminal_service
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import workspace_service

router = APIRouter(prefix="/workspaces", tags=["Code Workspace"])

# Tracks active background agent runs per workspace to avoid concurrent edit races
_ACTIVE_WORKSPACE_RUNS: dict[str, str] = {}
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _validate_project_ref(db: Session, user_id: str, project_id: Optional[str]) -> None:
    if not project_id:
        return
    proj = db.query(Project).filter(Project.id == project_id, Project.user_id == user_id).first()
    if not proj:
        raise NotFoundError("Referenced project not found.")


def _validate_conversation_ref(db: Session, user_id: str, conversation_id: Optional[str]) -> None:
    if not conversation_id:
        return
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .first()
    )
    if not conv:
        raise NotFoundError("Referenced conversation not found.")


@router.get("", response_model=list[WorkspaceSummaryResponse])
def list_workspaces(
    conversation_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(CodeWorkspace).filter(CodeWorkspace.user_id == current_user.id)
    if conversation_id:
        q = q.filter(CodeWorkspace.conversation_id == conversation_id)
    rows = q.order_by(CodeWorkspace.updated_at.desc()).all()
    return [WorkspaceSummaryResponse(**workspace_service.serialize_summary(r)) for r in rows]


@router.post("/upload-zip", response_model=WorkspaceDetailResponse, status_code=status.HTTP_201_CREATED)
async def upload_workspace_zip(
    file: UploadFile = File(...),
    name: Optional[str] = Form(default=None),
    project_id: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _validate_project_ref(db, current_user.id, project_id)
    try:
        raw = await file.read()
        ws = workspace_service.ingest_zip(
            db,
            user_id=current_user.id,
            zip_bytes=raw,
            filename=file.filename or "project.zip",
            name=name,
            project_id=project_id,
        )
        return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))
    finally:
        await file.close()


@router.post("/upload-folder", response_model=WorkspaceDetailResponse, status_code=status.HTTP_201_CREATED)
async def upload_workspace_folder(
    files: list[UploadFile] = File(...),
    paths: str = Form(default="[]"),
    name: Optional[str] = Form(default=None),
    project_id: Optional[str] = Form(default=None),
    conversation_id: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _validate_project_ref(db, current_user.id, project_id)
    _validate_conversation_ref(db, current_user.id, conversation_id)
    try:
        rel_paths = json.loads(paths)
        if not isinstance(rel_paths, list):
            raise ValueError("paths must be a list")
    except Exception:
        raise ValidationError("Invalid relative paths metadata for folder upload.")

    entries: list[tuple[str, bytes]] = []
    try:
        for idx, up in enumerate(files):
            rel = str(rel_paths[idx]) if idx < len(rel_paths) else (up.filename or f"file_{idx}")
            data = await up.read()
            entries.append((rel, data))
        ws = workspace_service.ingest_folder_entries(
            db,
            user_id=current_user.id,
            entries=entries,
            name=name,
            project_id=project_id,
            conversation_id=conversation_id,
        )
        return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))
    finally:
        for up in files:
            await up.close()


@router.get("/{workspace_id}", response_model=WorkspaceDetailResponse)
def get_workspace(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.delete("/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workspace(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    cleanup = await service_manager.cleanup_workspace_services(db, ws.id)
    if cleanup.get("failed_containers"):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not stop one or more managed service containers; workspace deletion aborted to prevent orphan resources.",
        )
    workspace_service.delete_workspace(db, ws)
    return None


@router.get("/{workspace_id}/file", response_model=WorkspaceFileResponse)
def read_workspace_file(
    workspace_id: str,
    path: str = Query(..., min_length=1, max_length=512),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return WorkspaceFileResponse(**workspace_service.read_single_file(ws, path))


@router.put("/{workspace_id}/file", response_model=WorkspaceFileResponse)
def save_workspace_file(
    workspace_id: str,
    payload: WorkspaceFileWriteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    data = workspace_service.write_manual_file(
        db,
        ws,
        payload.path,
        payload.content,
        summary=payload.summary,
        expected_hash=payload.expected_hash,
    )
    return WorkspaceFileResponse(**data)


@router.get("/{workspace_id}/search")
def search_workspace_code(
    workspace_id: str,
    q: str = Query(..., min_length=1, max_length=200),
    glob: str = Query(default="", max_length=120),
    max_matches: int = Query(default=60, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.search_code(ws, q, path_glob=glob, max_matches=max_matches)


@router.post("/{workspace_id}/files/upload")
async def upload_additional_workspace_files(
    workspace_id: str,
    files: list[UploadFile] = File(...),
    paths: str = Form(default="[]"),
    overwrite: bool = Form(default=False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    try:
        rel_paths = json.loads(paths) if paths else []
        if not isinstance(rel_paths, list):
            raise ValueError("paths must be a list")
    except Exception:
        raise ValidationError("Invalid relative paths metadata for file upload.")

    entries: list[tuple[str, bytes]] = []
    try:
        for idx, up in enumerate(files):
            rel = str(rel_paths[idx]) if idx < len(rel_paths) else (up.filename or f"file_{idx}")
            entries.append((rel, await up.read()))
        result = workspace_service.add_files_to_workspace(db, ws, entries, overwrite=overwrite)
        return {
            **result,
            "workspace": WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        }
    finally:
        for up in files:
            await up.close()


@router.get("/{workspace_id}/agent/runs")
def list_workspace_agent_runs(
    workspace_id: str,
    limit: int = Query(default=20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    rows = (
        db.query(Task)
        .filter(Task.user_id == current_user.id)
        .order_by(Task.created_at.desc())
        .limit(100)
        .all()
    )
    runs = []
    for t in rows:
        ctx = t.context_json or {}
        if ctx.get("workspace_id") != ws.id:
            continue
        runs.append(
            {
                "id": t.id,
                "title": t.title,
                "description": (t.description or "")[:200],
                "status": t.status,
                "progress": t.progress,
                "ai_action": ctx.get("ai_action"),
                "resumable": t.status in ("cancelled", "failed") and ctx.get("mode") == "iterative_coding_loop",
                "error_message": t.error_message,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            }
        )
        if len(runs) >= limit:
            break
    return {"workspace_id": ws.id, "runs": runs}


@router.post("/{workspace_id}/chat/clear", response_model=WorkspaceDetailResponse)
def clear_workspace_chat(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    from app.services.workspace_service import utcnow_iso

    profile = ws.profile_json or {}
    ws.conversation_history_json = [
        {
            "role": "assistant",
            "content": (
                f"Started a fresh conversation thread for **{ws.name}** "
                f"({len(ws.file_manifest_json or [])} files indexed). "
                f"{profile.get('summary', '')} What would you like to build or fix next?"
            ).strip(),
            "changed_files": [],
            "status": "ready",
            "ts": utcnow_iso(),
        }
    ]
    db.commit()
    db.refresh(ws)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.post("/{workspace_id}/file/rename", response_model=WorkspaceDetailResponse)
def rename_workspace_file(
    workspace_id: str,
    payload: WorkspaceFileRenameRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    workspace_service.rename_file(db, ws, payload.old_path, payload.new_path)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.post("/{workspace_id}/file/delete", response_model=WorkspaceDetailResponse)
def delete_workspace_file(
    workspace_id: str,
    payload: WorkspaceFileDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    workspace_service.delete_file(db, ws, payload.path, confirmed=payload.confirmed)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.post("/{workspace_id}/edit", response_model=WorkspaceActionResponse)
async def ai_edit_workspace(
    workspace_id: str,
    payload: WorkspaceEditRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    staged, verification, task_id, analyzed = await workspace_editor.stage_ai_edit(
        db,
        ws=ws,
        user_id=current_user.id,
        instruction=payload.instruction,
        active_file=payload.active_file,
        attached_paths=payload.attached_paths,
    )
    return WorkspaceActionResponse(
        status="staged",
        message=staged["summary"],
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
        task_id=task_id,
        analyzed_files=analyzed,
    )


async def _run_workspace_agent_bg(
    *,
    workspace_id: str,
    user_id: str,
    task_id: str,
    instruction: str,
    active_file: Optional[str],
    attached_paths: list[str],
    resume: bool = False,
) -> None:
    db = SessionLocal()
    try:
        ws = workspace_service.get_user_workspace(db, user_id, workspace_id)
        task_obj = task_manager.get_task(db, user_id, task_id)
        await coding_agent_loop.run(
            db,
            ws=ws,
            user_id=user_id,
            instruction=instruction,
            active_file=active_file,
            attached_paths=attached_paths,
            existing_task=task_obj,
        )
    except AscenException:
        # CodingAgentLoop already persisted terminal status, checkpoint, and emitted agent_error.
        pass
    except asyncio.CancelledError:
        # Preserve external/shutdown cancellation semantics after finally cleanup.
        raise
    except Exception as exc:
        logger.error(
            f"Unexpected workspace agent error [ws={workspace_id[:8]} task={task_id[:8]}]: {type(exc).__name__}"
        )
        safe_msg = "An unexpected error occurred while running the coding agent."
        try:
            db.rollback()
            task_obj = (
                db.query(Task)
                .filter(Task.id == task_id, Task.user_id == user_id)
                .first()
            )
            if task_obj is not None and task_obj.status not in ("completed", "failed", "cancelled"):
                await task_manager.update_status(
                    db,
                    task_obj,
                    "failed",
                    error_message=safe_msg,
                    event_message=safe_msg,
                )
        except Exception as db_exc:
            logger.error(
                f"Failed to persist terminal failed status [task={task_id[:8]}]: {type(db_exc).__name__}"
            )
        try:
            await task_event_bus.broadcast(
                user_id,
                "agent_error",
                {
                    "workspace_id": workspace_id,
                    "task_id": task_id,
                    "error": "internal_error",
                    "message": safe_msg,
                },
            )
        except Exception:
            pass
    finally:
        if _ACTIVE_WORKSPACE_RUNS.get(workspace_id) == task_id:
            _ACTIVE_WORKSPACE_RUNS.pop(workspace_id, None)
        db.close()


@router.post("/{workspace_id}/agent/run", status_code=status.HTTP_202_ACCEPTED)
async def run_workspace_agent(
    workspace_id: str,
    payload: WorkspaceEditRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    if workspace_id in _ACTIVE_WORKSPACE_RUNS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An AI agent task is already running on this workspace. Wait or stop it first.",
        )

    # Create task synchronously so we can return task_id immediately
    task = task_manager.create_task(
        db,
        user_id=current_user.id,
        title=f"Agent: {ws.name[:55]}",
        description=payload.instruction.strip()[:500],
        task_type="code",
        priority=1,
        project_id=ws.project_id,
        conversation_id=ws.conversation_id,
        context_json={"workspace_id": ws.id, "mode": "iterative_coding_loop"},
    )
    # Record initial user message in workspace history once
    from app.services.workspace_service import utcnow_iso

    hist = list(ws.conversation_history_json or [])
    hist.append({
        "role": "user",
        "content": payload.instruction.strip(),
        "changed_files": [],
        "status": "sent",
        "ts": utcnow_iso(),
    })
    ws.conversation_history_json = hist
    db.commit()

    _ACTIVE_WORKSPACE_RUNS[workspace_id] = task.id
    bg = asyncio.create_task(
        _run_workspace_agent_bg(
            workspace_id=ws.id,
            user_id=current_user.id,
            task_id=task.id,
            instruction=payload.instruction.strip(),
            active_file=payload.active_file,
            attached_paths=list(payload.attached_paths or []),
            resume=False,
        )
    )
    _BACKGROUND_TASKS.add(bg)
    bg.add_done_callback(_BACKGROUND_TASKS.discard)
    return {"workspace_id": ws.id, "task_id": task.id, "status": "running"}


@router.post("/{workspace_id}/agent/{task_id}/cancel")
async def cancel_workspace_agent(
    workspace_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    task = task_manager.get_task(db, current_user.id, task_id)
    if (task.context_json or {}).get("workspace_id") not in (None, ws.id):
        raise NotFoundError("Task does not belong to this workspace.")
    cancelled = await task_manager.cancel_task(db, current_user.id, task_id)
    # Do NOT pop _ACTIVE_WORKSPACE_RUNS here; the background task's finally block
    # releases the workspace slot only after cancellation cleanup and DB writes finish.
    return {"workspace_id": ws.id, "task_id": cancelled.id, "status": cancelled.status}


@router.post("/{workspace_id}/agent/{task_id}/resume", status_code=status.HTTP_202_ACCEPTED)
async def resume_workspace_agent(
    workspace_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    task = task_manager.get_task(db, current_user.id, task_id)
    if (task.context_json or {}).get("workspace_id") not in (None, ws.id):
        raise NotFoundError("Task does not belong to this workspace.")
    if ws.id in _ACTIVE_WORKSPACE_RUNS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An AI agent task is already running on this workspace.",
        )

    instruction = (task.checkpoint_json or {}).get("original_request") or task.description or ""
    _ACTIVE_WORKSPACE_RUNS[ws.id] = task.id
    bg = asyncio.create_task(
        _run_workspace_agent_bg(
            workspace_id=ws.id,
            user_id=current_user.id,
            task_id=task.id,
            instruction=instruction,
            active_file=None,
            attached_paths=[],
            resume=True,
        )
    )
    _BACKGROUND_TASKS.add(bg)
    bg.add_done_callback(_BACKGROUND_TASKS.discard)
    return {"workspace_id": ws.id, "task_id": task.id, "status": "resuming"}


@router.get("/{workspace_id}/agent/usage")
def get_workspace_agent_usage(
    workspace_id: str,
    task_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    cfg = get_settings()
    task_totals = {
        "tokens_in": 0,
        "tokens_out": 0,
        "tokens_thinking": 0,
        "tokens_cached": 0,
        "total_tokens": 0,
        "turn_count": 0,
    }
    if task_id:
        task_obj = task_manager.get_task(db, current_user.id, task_id)
        if (task_obj.context_json or {}).get("workspace_id") not in (None, ws.id):
            raise NotFoundError("Task does not belong to this workspace.")
        task_totals = quota_tracker.get_task_token_totals(db, user_id=current_user.id, task_id=task_id)

    daily_used = quota_tracker.get_user_daily_tokens(db, user_id=current_user.id)
    last_resumable_task_id: Optional[str] = None
    candidates = (
        db.query(Task)
        .filter(
            Task.user_id == current_user.id,
            Task.status.in_(["cancelled", "failed"]),
        )
        .order_by(Task.updated_at.desc())
        .limit(30)
        .all()
    )
    for t in candidates:
        ctx = t.context_json or {}
        if ctx.get("workspace_id") == ws.id and ctx.get("mode") == "iterative_coding_loop":
            last_resumable_task_id = t.id
            break

    return {
        "workspace_id": ws.id,
        "task_id": task_id,
        "active_task_id": _ACTIVE_WORKSPACE_RUNS.get(ws.id),
        "last_resumable_task_id": last_resumable_task_id,
        "task": task_totals,
        "daily_tokens_used": daily_used,
        "limits": {
            "max_task_tokens": int(cfg.AGENT_MAX_TASK_TOKENS),
            "max_turns_per_task": int(cfg.AGENT_MAX_TURNS_PER_TASK),
            "max_user_daily_tokens": int(cfg.AGENT_MAX_USER_DAILY_TOKENS),
            "max_repair_attempts": int(cfg.AGENT_MAX_REPAIR_ATTEMPTS),
            "max_tool_output_chars": int(cfg.AGENT_MAX_TOOL_OUTPUT_CHARS),
        },
    }


def _build_ai_action_instruction(payload: WorkspaceAiActionRequest) -> str:
    target = f" in `{payload.path}`" if payload.path else ""
    snippet = ""
    if payload.selected_code and payload.selected_code.strip():
        snippet = f"\n\nSelected code:\n```\n{payload.selected_code.strip()[:12000]}\n```"
    err = ""
    if payload.error_output and payload.error_output.strip():
        err = f"\n\nError output:\n```\n{payload.error_output.strip()[:12000]}\n```"
    extra = f"\n\nAdditional details: {payload.extra_instruction.strip()}" if (payload.extra_instruction and payload.extra_instruction.strip()) else ""

    templates = {
        "explain": (
            f"Read and explain the code{target} clearly (purpose, flow, key symbols, and any subtle risks). "
            "Do NOT modify any files unless explicitly requested."
        ),
        "generate": (
            f"Generate clean, idiomatic code{target} matching the existing project style and stage the changes safely."
        ),
        "refactor": (
            f"Refactor the code{target} to improve clarity, modularity, and maintainability without changing external behavior. "
            "Stage the proposed edits."
        ),
        "fix": (
            f"Diagnose and fix bugs or issues{target}. Stage minimal targeted edits and verify the staged result."
        ),
        "document": (
            f"Add concise, accurate docstrings and clarifying comments to the code{target}. Stage the edits without altering logic."
        ),
        "improve": (
            f"Review the code{target} and apply high-value improvements (edge cases, validation, performance, readability) as staged edits."
        ),
        "explain_error": (
            f"Analyze the execution/verification error below{target}, explain the root cause clearly, and propose a safe staged fix if appropriate."
        ),
    }
    return f"{templates[payload.action]}{snippet}{err}{extra}"


@router.get("/{workspace_id}/summary")
def get_workspace_summary(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.get_project_summary(ws)


@router.get("/{workspace_id}/api-map")
def get_workspace_api_map(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.get_project_api_map(ws)


@router.get("/{workspace_id}/related")
def get_workspace_related_files(
    workspace_id: str,
    path: str = Query(..., min_length=1, max_length=512),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.get_related_files(ws, path)


@router.post("/{workspace_id}/ai-action", status_code=status.HTTP_202_ACCEPTED)
async def run_workspace_ai_action(
    workspace_id: str,
    payload: WorkspaceAiActionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    if workspace_id in _ACTIVE_WORKSPACE_RUNS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An AI agent task is already running on this workspace. Wait or stop it first.",
        )

    instruction = _build_ai_action_instruction(payload)
    task = task_manager.create_task(
        db,
        user_id=current_user.id,
        title=f"AI {payload.action}: {(payload.path or ws.name)[:45]}",
        description=instruction[:500],
        task_type="code",
        priority=1,
        project_id=ws.project_id,
        conversation_id=ws.conversation_id,
        context_json={
            "workspace_id": ws.id,
            "mode": "iterative_coding_loop",
            "ai_action": payload.action,
            "target_path": payload.path,
        },
    )
    from app.services.workspace_service import utcnow_iso

    hist = list(ws.conversation_history_json or [])
    hist.append({
        "role": "user",
        "content": f"[{payload.action.replace('_', ' ').title()}] {payload.path or ws.name}",
        "changed_files": [],
        "status": "sent",
        "ts": utcnow_iso(),
    })
    ws.conversation_history_json = hist
    db.commit()

    _ACTIVE_WORKSPACE_RUNS[workspace_id] = task.id
    bg = asyncio.create_task(
        _run_workspace_agent_bg(
            workspace_id=ws.id,
            user_id=current_user.id,
            task_id=task.id,
            instruction=instruction,
            active_file=payload.path,
            attached_paths=[payload.path] if payload.path else [],
            resume=False,
        )
    )
    _BACKGROUND_TASKS.add(bg)
    bg.add_done_callback(_BACKGROUND_TASKS.discard)
    return {
        "workspace_id": ws.id,
        "task_id": task.id,
        "action": payload.action,
        "status": "running",
    }


@router.get("/{workspace_id}/terminal/runtimes")
def list_terminal_runtimes(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return terminal_service.list_runtimes()


@router.get("/{workspace_id}/terminal/history")
def list_terminal_history(
    workspace_id: str,
    limit: int = Query(default=30, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return {
        "workspace_id": ws.id,
        "executions": terminal_service.list_history(
            db, user_id=current_user.id, workspace_id=ws.id, limit=limit
        ),
    }


@router.post("/{workspace_id}/terminal/run")
async def run_terminal_command(
    workspace_id: str,
    payload: WorkspaceTerminalRunRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await terminal_service.execute_command(
        db,
        ws=ws,
        user_id=current_user.id,
        command=payload.command,
        runtime=payload.runtime,
        timeout_seconds=payload.timeout_seconds,
        allow_network=payload.allow_network,
        approved=payload.approved,
        approval_execution_id=payload.approval_execution_id,
        command_hash=payload.command_hash,
        task_id=payload.task_id,
    )


@router.post("/{workspace_id}/terminal/{execution_id}/cancel")
async def cancel_terminal_command(
    workspace_id: str,
    execution_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await terminal_service.cancel_execution(
        db,
        user_id=current_user.id,
        workspace_id=ws.id,
        execution_id=execution_id,
    )


@router.post("/{workspace_id}/changes/apply-file", response_model=WorkspaceActionResponse)
async def apply_single_workspace_change(
    workspace_id: str,
    payload: WorkspaceApplyFileRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    applied_path = workspace_service.apply_single_staged_file(
        db,
        ws,
        rel_path=payload.path,
        approved_deletion=payload.approved_deletion,
        expected_base_hash=payload.expected_base_hash,
    )
    verification = None
    if payload.run_verification:
        files = workspace_service.read_all_files(ws)
        verification = await universal_verifier.verify(
            user_id=current_user.id,
            files=files,
            project_name=ws.name,
            workspace_dir=None,
            allow_network=False,
        )
        ws.last_verification_json = verification
        db.commit()
        db.refresh(ws)
    return WorkspaceActionResponse(
        status="applied",
        message=f"Applied staged change for {applied_path}.",
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
    )


@router.post("/{workspace_id}/changes/reject-file", response_model=WorkspaceActionResponse)
def reject_single_workspace_change(
    workspace_id: str,
    payload: WorkspaceRejectFileRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    rejected_path = workspace_service.reject_single_staged_file(
        db,
        ws,
        rel_path=payload.path,
    )
    return WorkspaceActionResponse(
        status="rejected",
        message=f"Rejected staged change for {rejected_path}. Original file remains intact.",
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
    )


@router.post("/{workspace_id}/changes/apply", response_model=WorkspaceActionResponse)
async def apply_workspace_changes(
    workspace_id: str,
    payload: WorkspaceApplyRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    applied, skipped = workspace_service.apply_staged_changes(
        db, ws, approved_deletions=payload.approved_deletions
    )
    verification = None
    if payload.run_verification:
        files = workspace_service.read_all_files(ws)
        verification = await universal_verifier.verify(
            user_id=current_user.id,
            files=files,
            project_name=ws.name,
            workspace_dir=None,
            allow_network=False,
        )
        ws.last_verification_json = verification
        db.commit()
        db.refresh(ws)

    msg = f"Applied {len(applied)} change(s)."
    if skipped:
        msg += f" Skipped {len(skipped)} unapproved deletion(s)."
    return WorkspaceActionResponse(
        status="applied",
        message=msg,
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
    )


@router.post("/{workspace_id}/changes/reject", response_model=WorkspaceActionResponse)
def reject_workspace_changes(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    workspace_service.reject_staged_changes(db, ws)
    return WorkspaceActionResponse(
        status="rejected",
        message="Pending changes rejected. Original files remain intact.",
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
    )


@router.post("/{workspace_id}/changes/undo", response_model=WorkspaceActionResponse)
async def undo_workspace_changes(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    restored = workspace_service.undo_last_change(db, ws)
    files = workspace_service.read_all_files(ws)
    verification = await universal_verifier.verify(
        user_id=current_user.id,
        files=files,
        project_name=ws.name,
        workspace_dir=None,
        allow_network=False,
    )
    ws.last_verification_json = verification
    db.commit()
    db.refresh(ws)
    return WorkspaceActionResponse(
        status="undone",
        message=f"Restored {len(restored)} file(s) from version history.",
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
    )


@router.post("/{workspace_id}/verify")
async def verify_workspace(
    workspace_id: str,
    payload: WorkspaceVerifyRequest = WorkspaceVerifyRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    files = workspace_service.read_all_files(ws)
    verification_approval: Optional[VerificationNetworkApproval] = None

    # H2: Network-enabled verification ALWAYS requires two-step server-persisted single-use approval
    if payload.allow_network:
        files_digest = hashlib.sha256(
            json.dumps(sorted(files.items()), ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:24]
        expected_hash = hashlib.sha256(
            f"{current_user.id}|{ws.id}|verify_outbound|{files_digest}".encode("utf-8")
        ).hexdigest()[:32]
        if not payload.approved:
            req = VerificationNetworkApproval(
                workspace_id=ws.id,
                user_id=current_user.id,
                allow_outbound_network=True,
                request_hash=expected_hash,
                status="awaiting_approval",
            )
            db.add(req)
            db.commit()
            db.refresh(req)
            created_utc = req.created_at.replace(tzinfo=timezone.utc) if req.created_at.tzinfo is None else req.created_at
            return {
                "id": req.id,
                "workspace_id": ws.id,
                "status": "awaiting_approval",
                "allow_outbound_network": True,
                "request_hash": expected_hash,
                "expires_at": (created_utc + timedelta(seconds=300)).isoformat(),
                "message": "Explicit server-verified approval is required for outbound network verification.",
            }
        if not payload.approval_id or not payload.request_hash:
            raise ValidationError("approval_id and request_hash are required for network-enabled verification.")
        row = (
            db.query(VerificationNetworkApproval)
            .filter(
                VerificationNetworkApproval.id == payload.approval_id,
                VerificationNetworkApproval.user_id == current_user.id,
                VerificationNetworkApproval.workspace_id == ws.id,
            )
            .first()
        )
        if not row:
            raise NotFoundError("Pending network verification approval not found for this user and workspace.")
        if row.status != "awaiting_approval":
            raise ValidationError(f"Network verification approval cannot be used (current status: {row.status}).")
        created_utc = row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at
        if (datetime.now(timezone.utc) - created_utc) > timedelta(seconds=300):
            row.status = "cancelled"
            row.error_message = "Approval expired."
            row.completed_at = datetime.now(timezone.utc)
            db.commit()
            raise ValidationError("Network verification approval has expired.")
        if (
            not hmac.compare_digest(payload.request_hash.strip(), row.request_hash)
            or not hmac.compare_digest(expected_hash, row.request_hash)
        ):
            raise ValidationError("Network verification approval failed: workspace files or hash changed.")
        claimed = (
            db.query(VerificationNetworkApproval)
            .filter(
                VerificationNetworkApproval.id == row.id,
                VerificationNetworkApproval.user_id == current_user.id,
                VerificationNetworkApproval.workspace_id == ws.id,
                VerificationNetworkApproval.status == "awaiting_approval",
            )
            .update({"status": "running", "approved_at": datetime.now(timezone.utc)}, synchronize_session=False)
        )
        db.commit()
        if claimed != 1:
            raise ValidationError("Network verification approval has already been used.")
        verification_approval = row

    ws_dir = None
    avail = await universal_verifier.runner.detect_availability_async()
    if avail.get("available"):
        ws_dir = workspace_service.get_files_dir(current_user.id, ws.id)
    verification = await universal_verifier.verify(
        user_id=current_user.id,
        files=files,
        project_name=ws.name,
        workspace_dir=ws_dir,
        allow_network=payload.allow_network,
    )
    if verification_approval is not None:
        verification_approval.status = "completed" if verification.get("passed") else "failed"
        verification_approval.completed_at = datetime.now(timezone.utc)
    ws.last_verification_json = verification
    db.commit()
    db.refresh(ws)
    return WorkspaceActionResponse(
        status="verified",
        message=f"Verification finished: {verification.get('overall_status', 'COMPLETED')}.",
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
    )


@router.get("/{workspace_id}/universal/analyze")
async def analyze_workspace_universal(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    files = workspace_service.read_all_files(ws)
    avail = await docker_runner.detect_availability_async()
    local_images = await docker_runner.list_local_images_async() if avail.get("available") else set()
    return analyze_project_universal(files, project_name=ws.name, local_images=local_images)


@router.get("/{workspace_id}/runtimes")
async def list_universal_runtimes(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    avail = await docker_runner.detect_availability_async()
    local_images = await docker_runner.list_local_images_async() if avail.get("available") else None
    return {
        "docker": avail,
        "runtimes": list_runtime_registry(local_images),
    }


@router.post("/{workspace_id}/runtimes/pull")
async def pull_runtime_image(
    workspace_id: str,
    payload: RuntimePullRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    clean_img = payload.image.strip()
    if not is_allowlisted_image(clean_img):
        raise ValidationError(
            f"Image '{clean_img}' is not in the approved ASCEN Engine runtime registry."
        )
    expected_hash = hashlib.sha256(f"{ws.id}|{current_user.id}|{clean_img}".encode("utf-8")).hexdigest()[:24]

    if not payload.approved:
        row = RuntimePullApproval(
            workspace_id=ws.id,
            user_id=current_user.id,
            image=clean_img,
            request_hash=expected_hash,
            status="awaiting_approval",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        expires = (row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at) + timedelta(seconds=300)
        return {
            "id": row.id,
            "workspace_id": ws.id,
            "image": clean_img,
            "status": "awaiting_approval",
            "request_hash": expected_hash,
            "expires_at": expires.isoformat(),
        }

    if not payload.approval_id or not payload.request_hash:
        raise ValidationError("approval_id and request_hash are required to pull an image.")
    row = (
        db.query(RuntimePullApproval)
        .filter(
            RuntimePullApproval.id == payload.approval_id,
            RuntimePullApproval.user_id == current_user.id,
            RuntimePullApproval.workspace_id == ws.id,
        )
        .first()
    )
    if not row:
        raise NotFoundError("Pending image-pull approval not found for this user and workspace.")
    if row.status != "awaiting_approval":
        raise ValidationError(f"Image-pull approval cannot be used (current status: {row.status}).")
    created_utc = row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at
    if (datetime.now(timezone.utc) - created_utc) > timedelta(seconds=300):
        row.status = "cancelled"
        row.error_message = "Approval expired."
        row.completed_at = datetime.now(timezone.utc)
        db.commit()
        raise ValidationError("Image-pull approval has expired.")
    if (
        not hmac.compare_digest(payload.request_hash.strip(), row.request_hash)
        or not hmac.compare_digest(expected_hash, row.request_hash)
        or row.image != clean_img
    ):
        raise ValidationError("Image-pull approval verification failed.")

    claimed = (
        db.query(RuntimePullApproval)
        .filter(
            RuntimePullApproval.id == row.id,
            RuntimePullApproval.user_id == current_user.id,
            RuntimePullApproval.workspace_id == ws.id,
            RuntimePullApproval.status == "awaiting_approval",
        )
        .update({"status": "pulling"}, synchronize_session=False)
    )
    db.commit()
    if claimed != 1:
        raise ValidationError("Image-pull approval has already been used.")
    res = await docker_runner.pull_allowlisted_image(clean_img)
    row.status = res.get("status", "failed")
    row.error_message = res.get("error_message")
    row.completed_at = datetime.now(timezone.utc)
    db.commit()
    return {"id": row.id, "workspace_id": ws.id, **res}


@router.get("/{workspace_id}/services")
def list_workspace_services(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return {
        "workspace_id": ws.id,
        "services": service_manager.list_services(db, user_id=current_user.id, workspace_id=ws.id),
    }


@router.post("/{workspace_id}/services/start")
async def start_workspace_service(
    workspace_id: str,
    payload: ServiceStartRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.start_service(
        db,
        ws=ws,
        user_id=current_user.id,
        service_name=payload.service_name,
        subdir=payload.subdir,
        runtime=payload.runtime,
        command=payload.command,
        container_port=payload.container_port,
        allow_inter_service_network=payload.allow_inter_service_network,
        allow_outbound_network=payload.allow_outbound_network,
        allow_loopback_preview=payload.allow_loopback_preview,
        approved=payload.approved,
        approval_service_id=payload.approval_service_id,
        command_hash=payload.command_hash,
    )


@router.post("/{workspace_id}/services/{service_id}/stop")
async def stop_workspace_service(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.stop_service(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )


@router.post("/{workspace_id}/services/{service_id}/restart")
async def restart_workspace_service(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.restart_service(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )


@router.get("/{workspace_id}/services/{service_id}/logs")
async def get_workspace_service_logs(
    workspace_id: str,
    service_id: str,
    tail: int = Query(default=150, ge=10, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.get_logs(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id, tail=tail
    )


@router.get("/{workspace_id}/services/{service_id}/health")
async def check_workspace_service_health(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.check_health(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )


@router.get("/{workspace_id}/git-status")
def get_workspace_git_status(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.get_workspace_git_status(ws)


@router.get("/{workspace_id}/download")
def download_workspace_zip(
    workspace_id: str,
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    jwt_token = None
    if authorization and authorization.lower().startswith("bearer "):
        jwt_token = authorization.split(" ", 1)[1].strip()
    elif token:
        jwt_token = token
    if not jwt_token:
        raise AuthenticationError("Authentication required to download workspace.")
    user = get_user_from_token(jwt_token, db)
    ws = workspace_service.get_user_workspace(db, user.id, workspace_id)
    zip_name, zip_bytes = workspace_service.export_zip(ws)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{zip_name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "no-store",
        },
    )
