import json
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile, status
from sqlalchemy.orm import Session

from app.api._refs import validate_conversation_ref
from app.core.exceptions import AuthenticationError, NotFoundError, ValidationError
from app.database.models import CodeWorkspace, FileRecord, User
from app.database.session import get_db
from app.sandbox.service_manager import service_manager
from app.schemas.workspace import WorkspaceDetailResponse
from app.security.dependencies import get_current_user, get_user_from_token
from app.security.file_validation import resolve_user_storage_path
from app.services.workspace_service import workspace_service

router = APIRouter()


@router.post("/from-file/{file_id}", response_model=WorkspaceDetailResponse, status_code=status.HTTP_201_CREATED)
def create_workspace_from_file(
    file_id: str,
    name: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Imports a user-owned generated project ZIP artifact into Code Workspace.

    Reuses WorkspaceService.ingest_zip() (same traversal, symlink, secret, and size checks)
    and returns the existing workspace if the same file_id was already imported by this user.
    """
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == file_id, FileRecord.user_id == current_user.id)
        .first()
    )
    if not record:
        raise NotFoundError("Generated project archive not found.")
    if (record.mime_type or "").lower() != "application/zip" and not (record.original_name or "").lower().endswith(".zip"):
        raise ValidationError("Selected artifact is not a ZIP project archive.")

    marker = f"[source_file_id:{record.id}]"
    existing = (
        db.query(CodeWorkspace)
        .filter(
            CodeWorkspace.user_id == current_user.id,
            CodeWorkspace.description.contains(marker),
        )
        .first()
    )
    if existing:
        return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, existing))

    zip_path = resolve_user_storage_path(current_user.id, record.stored_name)
    if not zip_path.exists():
        raise NotFoundError("Generated project archive file is missing from storage.")
    zip_bytes = zip_path.read_bytes()

    ws = workspace_service.ingest_zip(
        db,
        user_id=current_user.id,
        zip_bytes=zip_bytes,
        filename=record.original_name or "project.zip",
        name=name,
    )
    ws.description = f"{(ws.description or '').strip()} {marker}".strip()
    db.commit()
    db.refresh(ws)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.post("/upload-zip", response_model=WorkspaceDetailResponse, status_code=status.HTTP_201_CREATED)
async def upload_workspace_zip(
    file: UploadFile = File(...),
    name: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        raw = await file.read()
        ws = workspace_service.ingest_zip(
            db,
            user_id=current_user.id,
            zip_bytes=raw,
            filename=file.filename or "project.zip",
            name=name,
        )
        return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))
    finally:
        await file.close()


@router.post("/upload-folder", response_model=WorkspaceDetailResponse, status_code=status.HTTP_201_CREATED)
async def upload_workspace_folder(
    files: list[UploadFile] = File(...),
    paths: str = Form(default="[]"),
    name: Optional[str] = Form(default=None),
    conversation_id: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    validate_conversation_ref(db, current_user.id, conversation_id)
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
