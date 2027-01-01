from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.agent.workspace_editor import workspace_editor
from app.core.logging import logger
from app.database.models import User
from app.database.session import get_db
from app.sandbox.universal_verifier import universal_verifier
from app.schemas.workspace import (
    WorkspaceActionResponse,
    WorkspaceApplyFileRequest,
    WorkspaceApplyRequest,
    WorkspaceDetailResponse,
    WorkspaceEditRequest,
    WorkspaceRejectFileRequest,
)
from app.security.dependencies import get_current_user
from app.services.workspace_service import workspace_service

router = APIRouter()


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
    workspace_service.sync_active_chat(db, ws, last_task_id=task_id)
    logger.info(
        "[CHANGE] staged workspace=%s task=%s analyzed_files=%d",
        workspace_id,
        task_id or "-",
        len(analyzed or ()),
    )
    return WorkspaceActionResponse(
        status="staged",
        message=staged["summary"],
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
        task_id=task_id,
        analyzed_files=analyzed,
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
    logger.info(
        "[CHANGE] applied_file workspace=%s path=%s verified=%s",
        workspace_id,
        applied_path,
        payload.run_verification,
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
    logger.info("[CHANGE] rejected_file workspace=%s path=%s", workspace_id, rejected_path)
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
    logger.info(
        "[CHANGE] applied_all workspace=%s applied=%d skipped=%d verified=%s",
        workspace_id,
        len(applied),
        len(skipped),
        payload.run_verification,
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
    logger.info("[CHANGE] rejected_all workspace=%s", workspace_id)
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
    logger.info("[CHANGE] undone workspace=%s restored=%d", workspace_id, len(restored))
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
