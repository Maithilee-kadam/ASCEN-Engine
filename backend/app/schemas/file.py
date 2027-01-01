from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field


class FileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    original_name: str
    mime_type: str
    size_bytes: int
    category: str
    status: str = "ready"
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    workspace_id: Optional[str] = None
    extension: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    extracted_preview: Optional[str] = None
    download_url: str
    created_at: datetime


class GenerateFileEntry(BaseModel):
    filename: str = Field(min_length=1, max_length=180)
    content: Any = ""
    title: Optional[str] = Field(default=None, max_length=240)
    subtitle: Optional[str] = Field(default=None, max_length=300)
    sheets: Optional[list[dict[str, Any]]] = None
    slides: Optional[list[dict[str, Any]]] = None
    files: Optional[list[dict[str, Any]]] = None
    columns: Optional[list[str]] = None
    rows: Optional[list[list[Any]]] = None


class GenerateFilesRequest(BaseModel):
    files: list[GenerateFileEntry] = Field(min_length=1, max_length=20)
    conversation_id: Optional[str] = None
    workspace_id: Optional[str] = None
    package_as_zip: bool = False
    zip_filename: Optional[str] = Field(default=None, max_length=180)


class GenerateFilesResponse(BaseModel):
    files: list[FileResponse]
    artifacts: list[dict[str, Any]]


class FileCleanupRequest(BaseModel):
    max_age_days: int = Field(default=30, ge=1, le=365)
    dry_run: bool = False


class FileCleanupResponse(BaseModel):
    removed_records: int
    removed_orphan_files: int
    freed_bytes: int
    dry_run: bool


class FilePreviewResponse(BaseModel):
    file_id: str
    original_name: str
    extension: Optional[str] = None
    mime_type: str
    size_bytes: int
    status: str = "ready"
    download_url: str
    preview: dict[str, Any]
