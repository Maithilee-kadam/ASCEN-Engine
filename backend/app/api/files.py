import re
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile, status
from fastapi.responses import FileResponse as FastAPIFileResponse
from sqlalchemy.orm import Session
from app.core.exceptions import AuthenticationError, NotFoundError, ValidationError
from app.database.models import Conversation, FileRecord, Project, User
from app.database.session import get_db
from app.schemas.file import (
    FileCleanupRequest,
    FileCleanupResponse,
    FileResponse,
    GenerateFilesRequest,
    GenerateFilesResponse,
)
from app.security.dependencies import get_current_user, get_user_from_token
from app.security.file_validation import resolve_user_storage_path, save_user_file, validate_upload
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
    return FileResponse(
        id=record.id,
        original_name=record.original_name,
        mime_type=_resolve_mime_type(record),
        size_bytes=record.size_bytes,
        category=record.category,
        status=record.status or "ready",
        project_id=record.project_id,
        conversation_id=record.conversation_id,
        message_id=record.message_id,
        extension=ext,
        metadata=dict(record.metadata_json or {}),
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
    if payload.project_id:
        proj = (
            db.query(Project)
            .filter(Project.id == payload.project_id, Project.user_id == current_user.id)
            .first()
        )
        if not proj:
            raise NotFoundError("Referenced project not found.")
    _verify_conversation_ownership(db, current_user.id, payload.conversation_id)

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
            project_id=payload.project_id,
        )
        return GenerateFilesResponse(files=[_to_response(rec)], artifacts=[art])

    records, artifacts = file_generation_service.create_files(
        db,
        user_id=current_user.id,
        specs=specs,
        conversation_id=payload.conversation_id,
        project_id=payload.project_id,
    )
    return GenerateFilesResponse(
        files=[_to_response(r) for r in records],
        artifacts=artifacts,
    )


@router.get("", response_model=list[FileResponse])
def list_files(
    project_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    category: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(FileRecord).filter(FileRecord.user_id == current_user.id)
    if project_id:
        q = q.filter(FileRecord.project_id == project_id)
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
        project_id=conv.project_id if conv else None,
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
    path = resolve_user_storage_path(user.id, record.stored_name)
    if not path.exists() or not path.is_file():
        raise NotFoundError("Stored file could not be located.")

    mime_type = _resolve_mime_type(record)
    safe_inline_mimes = {"image/png", "image/jpeg", "image/webp", "image/gif"}
    is_safe_inline = mime_type.lower() in safe_inline_mimes
    disposition = "attachment" if (download or not is_safe_inline) else "inline"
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
    path = resolve_user_storage_path(current_user.id, record.stored_name)
    if path.exists():
        path.unlink()
    db.delete(record)
    db.commit()
    return None
