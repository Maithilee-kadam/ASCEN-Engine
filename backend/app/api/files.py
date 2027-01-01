import re
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile, status
from fastapi.responses import FileResponse as FastAPIFileResponse, JSONResponse
from sqlalchemy.orm import Session
from app.core.exceptions import AuthenticationError, NotFoundError, ValidationError
from app.core.logging import logger
from app.database.models import Conversation, FileRecord, User
from app.database.session import get_db
from app.schemas.file import (
    FileCleanupRequest,
    FileCleanupResponse,
    FilePreviewResponse,
    FileResponse,
    GenerateFilesRequest,
    GenerateFilesResponse,
)
from app.security.dependencies import get_current_user, get_user_from_token
from app.security.file_validation import resolve_user_storage_path, save_user_file, validate_upload
from app.services.document_preview_service import build_file_preview
from app.services.document_service import document_service
from app.services.file_generation_service import (
    GENERATED_FILE_FORMATS,
    GeneratedFileSpec,
    file_generation_service,
)

router = APIRouter(prefix="/files", tags=["Files"])

_VALID_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _validate_file_id(file_id: str) -> str:
    cleaned = (file_id or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not _VALID_FILE_ID_RE.match(cleaned)
    ):
        raise ValidationError("Invalid file ID.")
    return cleaned


def _resolve_mime_type(record: FileRecord) -> str:
    ext = Path(record.original_name or "").suffix.lower()
    if record.category == "generated" and ext in GENERATED_FILE_FORMATS:
        return GENERATED_FILE_FORMATS[ext]["mime"]
    mime = (record.mime_type or "application/octet-stream").split(";", 1)[0].strip()
    return mime or "application/octet-stream"


def _to_response(record: FileRecord) -> FileResponse:
    preview = (
        (record.extracted_text[:240] + "...")
        if record.extracted_text and len(record.extracted_text) > 240
        else record.extracted_text
    )
    ext = Path(record.original_name or "").suffix.lower() or None
    meta = dict(record.metadata_json or {})
    return FileResponse(
        id=record.id,
        original_name=record.original_name,
        mime_type=_resolve_mime_type(record),
        size_bytes=record.size_bytes,
        category=record.category,
        status=record.status or "ready",
        conversation_id=record.conversation_id,
        message_id=record.message_id,
        workspace_id=record.workspace_id or (str(meta["workspace_id"]) if meta.get("workspace_id") else None),
        extension=ext,
        metadata=meta,
        extracted_preview=preview,
        download_url=f"/api/v1/files/{record.id}/download",
        created_at=record.created_at,
    )


def _verify_conversation_ownership(db: Session, user_id: str, conversation_id: Optional[str]) -> Optional[Conversation]:
    if not conversation_id:
        return None
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .first()
    )
    if not conv:
        raise NotFoundError("Referenced conversation not found.")
    return conv


@router.post("/upload", response_model=FileResponse, status_code=status.HTTP_201_CREATED)
async def upload_file(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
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
        original_name=safe_name,
        stored_name=stored_name,
        mime_type=(file.content_type or "application/octet-stream").split(";", 1)[0].strip(),
        size_bytes=len(raw_bytes),
        category="upload",
        status="ready",
        metadata_json={"extension": ext},
        extracted_text=extracted_text,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return _to_response(record)


@router.post("/generate", response_model=GenerateFilesResponse, status_code=status.HTTP_201_CREATED)
def generate_files(
    payload: GenerateFilesRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _verify_conversation_ownership(db, current_user.id, payload.conversation_id)

    if payload.workspace_id:
        from app.database.models import CodeWorkspace
        ws_ok = (
            db.query(CodeWorkspace.id)
            .filter(CodeWorkspace.id == str(payload.workspace_id), CodeWorkspace.user_id == current_user.id)
            .first()
        )
        if not ws_ok:
            raise NotFoundError("Referenced workspace not found.")

    specs = [
        GeneratedFileSpec(
            filename=item.filename,
            content=item.content,
            title=item.title or "",
            subtitle=item.subtitle or "",
            sheets=item.sheets,
            slides=item.slides,
            columns=item.columns,
            rows=item.rows,
            files=item.files,
        )
        for item in payload.files
    ]

    if payload.package_as_zip:
        # Render each requested file in memory, then bundle safely into a single ZIP archive
        zip_entries: list[dict] = []
        for spec in specs:
            safe_name, _, _, raw, _, _ = file_generation_service.render_bytes(spec)
            zip_entries.append({"path": safe_name, "content": raw})
        zip_spec = GeneratedFileSpec(
            filename=payload.zip_filename or "generated_bundle.zip",
            files=zip_entries,
            ensure_readme=True,
            title="Generated Files Archive",
        )
        rec, art = file_generation_service.create_file(
            db,
            user_id=current_user.id,
            spec=zip_spec,
            conversation_id=payload.conversation_id,
            workspace_id=payload.workspace_id,
        )
        logger.info(
            f"AUDIT file_generated user={current_user.id[:8]} file={rec.id[:8]} "
            f"ext=.zip size={rec.size_bytes} status=ready"
        )
        return GenerateFilesResponse(files=[_to_response(rec)], artifacts=[art])

    records, artifacts = file_generation_service.create_files(
        db,
        user_id=current_user.id,
        specs=specs,
        conversation_id=payload.conversation_id,
        workspace_id=payload.workspace_id,
    )
    for r in records:
        logger.info(
            f"AUDIT file_generated user={current_user.id[:8]} file={r.id[:8]} "
            f"ext={Path(r.original_name or '').suffix.lower()} size={r.size_bytes} status=ready"
        )
    return GenerateFilesResponse(
        files=[_to_response(r) for r in records],
        artifacts=artifacts,
    )


@router.get("", response_model=list[FileResponse])
def list_files(
    conversation_id: Optional[str] = None,
    category: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(FileRecord).filter(FileRecord.user_id == current_user.id)
    if conversation_id:
        q = q.filter(FileRecord.conversation_id == conversation_id)
    if category in ("upload", "generated"):
        q = q.filter(FileRecord.category == category)
    records = q.order_by(FileRecord.created_at.desc()).all()
    return [_to_response(r) for r in records]


@router.get("/conversation/{conversation_id}", response_model=list[FileResponse])
def list_conversation_files(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _verify_conversation_ownership(db, current_user.id, conversation_id)
    records = file_generation_service.list_conversation_generated_files(
        db, user_id=current_user.id, conversation_id=conversation_id
    )
    return [_to_response(r) for r in records]


@router.post("/conversation/{conversation_id}/zip", response_model=FileResponse, status_code=status.HTTP_201_CREATED)
def package_conversation_zip(
    conversation_id: str,
    filename: str = Query(default="conversation_files.zip", max_length=180),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = _verify_conversation_ownership(db, current_user.id, conversation_id)
    record, _ = file_generation_service.create_conversation_zip(
        db,
        user_id=current_user.id,
        conversation_id=conversation_id,
        filename=filename,
    )
    return _to_response(record)


@router.post("/cleanup", response_model=FileCleanupResponse)
def cleanup_files(
    payload: FileCleanupRequest = FileCleanupRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    result = file_generation_service.cleanup_expired_and_orphaned_files(
        db,
        user_id=current_user.id,
        max_age_days=payload.max_age_days,
        dry_run=payload.dry_run,
    )
    return FileCleanupResponse(**result)


def _verify_workspace_file_access(db: Session, user_id: str, record: FileRecord) -> None:
    """Ensures any file linked to a Code Workspace belongs to the requesting user's workspace."""
    meta_ws_id = (record.metadata_json or {}).get("workspace_id") if isinstance(record.metadata_json, dict) else None
    ws_id = record.workspace_id or meta_ws_id
    if not ws_id:
        return
    from app.database.models import CodeWorkspace
    ws_ok = (
        db.query(CodeWorkspace.id)
        .filter(CodeWorkspace.id == str(ws_id), CodeWorkspace.user_id == user_id)
        .first()
    )
    if not ws_ok:
        raise NotFoundError("File not found.")


@router.get("/{file_id}", response_model=FileResponse)
def get_file_detail(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    safe_id = _validate_file_id(file_id)
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == safe_id, FileRecord.user_id == current_user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    _verify_workspace_file_access(db, current_user.id, record)
    return _to_response(record)


@router.get("/{file_id}/preview", response_model=FilePreviewResponse)
def preview_file(
    file_id: str,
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
        raise AuthenticationError("Authentication required to preview this file.")

    user = get_user_from_token(jwt_token, db)
    safe_id = _validate_file_id(file_id)
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == safe_id, FileRecord.user_id == user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    _verify_workspace_file_access(db, user.id, record)
    path = resolve_user_storage_path(user.id, record.stored_name)
    if not path.exists() or not path.is_file():
        raise NotFoundError("Stored file could not be located.")

    mime_type = _resolve_mime_type(record)
    ext = Path(record.original_name or "").suffix.lower() or None
    preview_data = build_file_preview(
        path,
        original_name=record.original_name,
        mime_type=mime_type,
    )
    logger.info(
        f"AUDIT file_previewed user={user.id[:8]} file={record.id[:8]} "
        f"ext={ext or ''} kind={preview_data.get('kind', 'unknown')}"
    )
    payload = FilePreviewResponse(
        file_id=record.id,
        original_name=record.original_name,
        extension=ext,
        mime_type=mime_type,
        size_bytes=record.size_bytes,
        status=record.status or "ready",
        download_url=f"/api/v1/files/{record.id}/download",
        preview=preview_data,
    )
    return JSONResponse(
        content=payload.model_dump(mode="json"),
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get("/{file_id}/metadata", response_model=FileResponse)
def get_file_metadata(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    safe_id = _validate_file_id(file_id)
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == safe_id, FileRecord.user_id == current_user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    _verify_workspace_file_access(db, current_user.id, record)
    return _to_response(record)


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
    safe_id = _validate_file_id(file_id)
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == safe_id, FileRecord.user_id == user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    _verify_workspace_file_access(db, user.id, record)
    path = resolve_user_storage_path(user.id, record.stored_name)
    if not path.exists() or not path.is_file():
        raise NotFoundError("Stored file could not be located.")

    mime_type = _resolve_mime_type(record)
    safe_inline_mimes = {"image/png", "image/jpeg", "image/webp", "image/gif"}
    is_safe_inline = mime_type.lower() in safe_inline_mimes
    disposition = "attachment" if (download or not is_safe_inline) else "inline"
    logger.info(
        f"AUDIT file_downloaded user={user.id[:8]} file={record.id[:8]} "
        f"ext={Path(record.original_name or '').suffix.lower()} size={record.size_bytes}"
    )
    return FastAPIFileResponse(
        path=str(path),
        media_type=mime_type,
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
    safe_id = _validate_file_id(file_id)
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == safe_id, FileRecord.user_id == current_user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    _verify_workspace_file_access(db, current_user.id, record)
    path = resolve_user_storage_path(current_user.id, record.stored_name)
    if path.exists():
        path.unlink()
    logger.info(
        f"AUDIT file_deleted user={current_user.id[:8]} file={record.id[:8]} "
        f"ext={Path(record.original_name or '').suffix.lower()}"
    )
    db.delete(record)
    db.commit()
    return None
