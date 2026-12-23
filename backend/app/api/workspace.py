import json
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile, status
from sqlalchemy.orm import Session
from app.agent.workspace_editor import workspace_editor
from app.core.exceptions import AuthenticationError, NotFoundError, ValidationError
from app.database.models import CodeWorkspace, Conversation, Project, User
from app.database.session import get_db
from app.sandbox.universal_verifier import universal_verifier
from app.schemas.workspace import (
    WorkspaceActionResponse,
    WorkspaceApplyRequest,
    WorkspaceDetailResponse,
    WorkspaceEditRequest,
    WorkspaceFileDeleteRequest,
    WorkspaceFileRenameRequest,
    WorkspaceFileResponse,
    WorkspaceFileWriteRequest,
    WorkspaceSummaryResponse,
    WorkspaceVerifyRequest,
)
from app.security.dependencies import get_current_user, get_user_from_token
from app.services.workspace_service import workspace_service

router = APIRouter(prefix="/workspaces", tags=["Code Workspace"])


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
def delete_workspace(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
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
        db, ws, payload.path, payload.content, summary=payload.summary
    )
    return WorkspaceFileResponse(**data)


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


@router.post("/{workspace_id}/verify", response_model=WorkspaceActionResponse)
async def verify_workspace(
    workspace_id: str,
    payload: WorkspaceVerifyRequest = WorkspaceVerifyRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    files = workspace_service.read_all_files(ws)
    # Only pass workspace_dir if Docker sandbox is actually available (never executes on host)
    ws_dir = None
    if universal_verifier.runner.detect_availability().get("available"):
        ws_dir = workspace_service.get_files_dir(current_user.id, ws.id)
    verification = await universal_verifier.verify(
        user_id=current_user.id,
        files=files,
        project_name=ws.name,
        workspace_dir=ws_dir,
        allow_network=payload.allow_network,
    )
    ws.last_verification_json = verification
    db.commit()
    db.refresh(ws)
    return WorkspaceActionResponse(
        status="verified",
        message=f"Verification finished: {verification.get('overall_status', 'COMPLETED')}.",
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
    )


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
