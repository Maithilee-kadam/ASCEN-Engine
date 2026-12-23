from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile, status
from fastapi.responses import FileResponse as FastAPIFileResponse
from sqlalchemy.orm import Session
from app.core.exceptions import AuthenticationError, NotFoundError
from app.database.models import FileRecord, Project, User
from app.database.session import get_db
from app.schemas.file import FileResponse
from app.security.dependencies import get_current_user, get_user_from_token
from app.security.file_validation import resolve_user_storage_path, save_user_file, validate_upload
from app.services.document_service import document_service

router = APIRouter(prefix="/files", tags=["Files"])


def _to_response(record: FileRecord) -> FileResponse:
    preview = (record.extracted_text[:240] + "...") if record.extracted_text and len(record.extracted_text) > 240 else record.extracted_text
    return FileResponse(
        id=record.id,
        original_name=record.original_name,
        mime_type=record.mime_type,
        size_bytes=record.size_bytes,
        category=record.category,
        project_id=record.project_id,
        extracted_preview=preview,
        download_url=f"/api/v1/files/{record.id}/download",
        created_at=record.created_at,
    )


@router.post("/upload", response_model=FileResponse, status_code=status.HTTP_201_CREATED)
async def upload_file(
    file: UploadFile = File(...),
    project_id: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if project_id:
        proj = (
            db.query(Project)
            .filter(Project.id == project_id, Project.user_id == current_user.id)
            .first()
        )
        if not proj:
            raise NotFoundError("Referenced project not found.")

    raw_bytes = await file.read()
    safe_name, ext = validate_upload(file.filename or "upload", file.content_type, raw_bytes)
    stored_name = save_user_file(current_user.id, ext, raw_bytes)
    stored_path = resolve_user_storage_path(current_user.id, stored_name)

    extracted_text: Optional[str] = None
    if ext in (".pdf", ".txt", ".md", ".csv", ".json", ".docx"):
        try:
            extracted_text = document_service.extract_text(stored_path, ext)
        except Exception:
            extracted_text = None

    record = FileRecord(
        user_id=current_user.id,
        project_id=project_id,
        original_name=safe_name,
        stored_name=stored_name,
        mime_type=(file.content_type or "application/octet-stream").split(";", 1)[0].strip(),
        size_bytes=len(raw_bytes),
        category="upload",
        extracted_text=extracted_text,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return _to_response(record)


@router.get("", response_model=list[FileResponse])
def list_files(
    project_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(FileRecord).filter(FileRecord.user_id == current_user.id)
    if project_id:
        q = q.filter(FileRecord.project_id == project_id)
    records = q.order_by(FileRecord.created_at.desc()).all()
    return [_to_response(r) for r in records]


@router.get("/{file_id}/download")
def download_file(
    file_id: str,
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
    download: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    jwt_token = None
    if authorization and authorization.lower().startswith("bearer "):
        jwt_token = authorization.split(" ", 1)[1].strip()
    elif token:
        jwt_token = token
    if not jwt_token:
        raise AuthenticationError("Authentication required to access this file.")

    user = get_user_from_token(jwt_token, db)
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == file_id, FileRecord.user_id == user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    path = resolve_user_storage_path(user.id, record.stored_name)
    if not path.exists():
        raise NotFoundError("Stored file could not be located.")
    safe_inline_mimes = {"image/png", "image/jpeg", "image/webp", "image/gif"}
    is_safe_inline = record.mime_type.split(";", 1)[0].strip().lower() in safe_inline_mimes
    disposition = "attachment" if (download or not is_safe_inline) else "inline"
    return FastAPIFileResponse(
        path=str(path),
        media_type=record.mime_type,
        filename=record.original_name,
        content_disposition_type=disposition,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_file(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == file_id, FileRecord.user_id == current_user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    path = resolve_user_storage_path(current_user.id, record.stored_name)
    if path.exists():
        path.unlink()
    db.delete(record)
    db.commit()
    return None
