from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database.models import User
from app.database.session import get_db
from app.schemas.workspace import WorkspaceTerminalRunRequest
from app.security.dependencies import get_current_user
from app.services.pty_terminal_manager import pty_terminal_manager
from app.services.terminal_service import terminal_service
from app.services.workspace_service import workspace_service

router = APIRouter()


@router.get("/{workspace_id}/terminal/pty-runtimes")
def list_pty_terminal_runtimes(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return pty_terminal_manager.list_runtimes()


@router.get("/{workspace_id}/terminal/sessions")
def list_pty_terminal_sessions(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return {
        "workspace_id": ws.id,
        "sessions": pty_terminal_manager.list_sessions(
            user_id=current_user.id,
            workspace_id=ws.id,
        ),
    }


@router.delete("/{workspace_id}/terminal/sessions/{session_id}")
async def kill_pty_terminal_session(
    workspace_id: str,
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    killed = await pty_terminal_manager.kill_session(
        user_id=current_user.id,
        workspace_id=ws.id,
        session_id=session_id,
    )
    return {"workspace_id": ws.id, "session_id": session_id, "killed": killed}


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
