import json
from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy.orm import Session

from app.core.exceptions import ValidationError
from app.database.models import User
from app.database.session import get_db
from app.schemas.workspace import (
    WorkspaceDetailResponse,
    WorkspaceFileDeleteRequest,
    WorkspaceFileRenameRequest,
    WorkspaceFileResponse,
    WorkspaceFileWriteRequest,
)
from app.security.dependencies import get_current_user
from app.services.workspace_service import workspace_service

router = APIRouter()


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
