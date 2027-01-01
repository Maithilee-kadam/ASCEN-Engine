"""Reusable, security-hardened file generation service for ASCEN Engine.

Supports all 13 chat-generatable formats using existing installed libraries and
Python stdlib (zero extra dependencies):
- .pdf  (pure-Python PDF 1.4 generator, verified with pypdf)
- .docx (python-docx)
- .xlsx (pure-Python OOXML SpreadsheetML)
- .pptx (pure-Python OOXML PresentationML)
- .csv, .txt, .md, .json, .py, .js, .html, .css
- .zip  (safe multi-file project packages & conversation file bundles)

Generated files are stored strictly under the authenticated user's isolated
storage directory, validated before persistence, and tracked in ``FileRecord``.
Generated code is NEVER executed automatically.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from xml.etree import ElementTree as ET

from docx import Document as DocxDocument
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import FileRecord, Message
from app.security.file_validation import resolve_user_storage_path
from app.services.file_generators import (
    build_docx_bytes,
    build_pdf_bytes,
    build_pptx_bytes,
    build_xlsx_bytes,
)

# Canonical MIME types for all supported generated file formats
GENERATED_FILE_FORMATS: dict[str, dict[str, str]] = {
    ".pdf": {"mime": "application/pdf", "label": "PDF Document"},
    ".docx": {
        "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "label": "Word Document",
    },
    ".xlsx": {
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "label": "Excel Spreadsheet",
    },
    ".pptx": {
        "mime": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "label": "PowerPoint Presentation",
    },
    ".csv": {"mime": "text/csv", "label": "CSV Dataset"},
    ".txt": {"mime": "text/plain", "label": "Plain Text"},
    ".md": {"mime": "text/markdown", "label": "Markdown Document"},
    ".json": {"mime": "application/json", "label": "JSON Data"},
    ".py": {"mime": "text/x-python", "label": "Python Source"},
    ".js": {"mime": "application/javascript", "label": "JavaScript Source"},
    ".html": {"mime": "text/html", "label": "HTML Document"},
    ".css": {"mime": "text/css", "label": "CSS Stylesheet"},
    ".zip": {"mime": "application/zip", "label": "ZIP Archive"},
}

# Extensions permitted inside generated project ZIP archives
ZIP_INNER_ALLOWED_EXTENSIONS: set[str] = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".html", ".htm", ".css", ".scss", ".sass", ".less",
    ".json", ".md", ".txt", ".csv", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".xml", ".sql", ".svg",
    ".pdf", ".docx", ".xlsx", ".pptx",
    ".java", ".kt", ".go", ".rs", ".rb", ".php", ".c", ".h", ".cpp", ".hpp", ".cs",
    ".gitignore", ".dockerignore", ".example", ".editorconfig",
}

ZIP_SPECIAL_FILENAMES: set[str] = {
    "Dockerfile",
    "Makefile",
    ".gitignore",
    ".dockerignore",
    ".env.example",
    ".env.sample",
    ".env.template",
    "README",
    "LICENSE",
    "Procfile",
}

ZIP_EXCLUDED_DIRS: set[str] = {
    "node_modules", ".venv", "venv", "env", "__pycache__",
    ".git", ".hg", ".svn", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".next", ".nuxt", ".turbo", "dist", "build", "target", "out",
    "coverage", ".cache", ".idea", ".vscode", ".gradle",
}

ZIP_FORBIDDEN_EXTENSIONS: set[str] = {
    ".exe", ".bat", ".cmd", ".ps1", ".dll", ".so", ".dylib",
    ".msi", ".scr", ".vbs", ".p12", ".pfx", ".pem", ".key",
    ".jks", ".keystore", ".kdbx", ".pyc", ".pyo", ".pyd",
}

_ZIP_SECRET_FILE_RE = re.compile(
    r"(^|/)\.env($|\.(?!example$|sample$|template$).+)|"
    r"(^|/)(credentials|secrets?)\.(json|ya?ml|toml|txt|py|ini)$|"
    r"(^|/)id_(rsa|ed25519|ecdsa|dsa)$|"
    r"(^|/)service[-_]?account.*\.json$",
    re.IGNORECASE,
)

# Resource limits
MAX_GENERATED_FILES_PER_REQUEST = 20
MAX_ZIP_ENTRIES = 250
MAX_ZIP_UNCOMPRESSED_BYTES = 25 * 1024 * 1024  # 25 MB uncompressed cap
MAX_FILE_SIZE_BYTES_DEFAULT = 15 * 1024 * 1024  # 15 MB default cap
MAX_DOCUMENT_CONTENT_CHARS = 500_000  # Safety cap for PDF/DOCX text inputs

_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitize_generated_filename(raw_name: str, expected_ext: str | None = None) -> tuple[str, str]:
    """Validates and sanitizes a generated filename, preventing path traversal and bad extensions.

    Returns ``(safe_filename, normalized_extension)``.
    """
    raw = str(raw_name or "").replace("\x00", "").strip()
    if not raw:
        raise ValidationError("Filename cannot be empty.")

    # Reject explicit path traversal attempts before stripping directories
    if ".." in raw.replace("\\", "/").split("/"):
        raise ValidationError("Invalid filename: path traversal is not permitted.")

    # Strip any directory segments (never expose/honor caller paths)
    base = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    base = re.sub(r"_+", "_", base).strip("._-")
    if not base:
        base = "generated_file"

    suffix = Path(base).suffix.lower()
    if expected_ext:
        exp = expected_ext.lower()
        if not exp.startswith("."):
            exp = f".{exp}"
        if suffix != exp:
            stem = Path(base).stem or "generated_file"
            base = f"{stem}{exp}"
            suffix = exp

    if suffix not in GENERATED_FILE_FORMATS:
        allowed = ", ".join(sorted(GENERATED_FILE_FORMATS.keys()))
        raise ValidationError(f"Unsupported generated file format '{suffix or base}'. Allowed: {allowed}")

    stem = Path(base).stem
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"file_{stem}"
    stem = stem[:140] or "generated_file"
    safe = f"{stem}{suffix}"
    return safe, suffix


def sanitize_zip_entry_path(raw_path: str) -> Optional[str]:
    """Validates a relative archive path for ZIP creation.

    Returns normalized POSIX relative path, or ``None`` if the path belongs to an
    excluded directory/secret file that must be silently skipped. Raises
    ``ValidationError`` on traversal or dangerous executable attempts.
    """
    p = str(raw_path or "").replace("\x00", "").strip().replace("\\", "/")
    if not p:
        return None
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        raise ValidationError(f"Absolute paths are not permitted in ZIP archives: {raw_path!r}")

    segments = [seg for seg in p.split("/") if seg and seg != "."]
    if not segments:
        return None
    if any(seg == ".." for seg in segments):
        raise ValidationError(f"Path traversal detected in ZIP entry: {raw_path!r}")

    # Skip excluded directories (node_modules, .venv, __pycache__, .git, caches, build artifacts)
    if any(seg.lower() in ZIP_EXCLUDED_DIRS for seg in segments[:-1]):
        return None

    # Clean each segment
    clean_segments: list[str] = []
    for seg in segments:
        cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", seg).strip()
        if not cleaned or cleaned in (".", ".."):
            raise ValidationError(f"Invalid path segment in ZIP entry: {raw_path!r}")
        if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
            cleaned = f"file_{cleaned}"
        clean_segments.append(cleaned)

    rel = "/".join(clean_segments)

    # Exclude secrets and environment files (except .env.example / .sample / .template)
    if _ZIP_SECRET_FILE_RE.search(rel):
        return None

    filename = clean_segments[-1]
    suffix = Path(filename).suffix.lower()

    if filename in ZIP_SPECIAL_FILENAMES:
        return rel
    if suffix in ZIP_FORBIDDEN_EXTENSIONS:
        raise ValidationError(f"Disallowed file type inside ZIP archive: {suffix}")
    if suffix not in ZIP_INNER_ALLOWED_EXTENSIONS:
        # Unknown/binary build artifacts are excluded safely
        if suffix in (".log", ".tmp", ".bak", ".swp", ".ds_store"):
            return None
        raise ValidationError(f"Unsupported file extension inside ZIP archive: {suffix or filename}")

    return rel


def validate_zip_bytes(zip_bytes: bytes) -> dict[str, Any]:
    """Verifies ZIP archive integrity and blocks ZIP Slip or ZIP bomb payloads."""
    if not zip_bytes:
        raise ValidationError("Generated ZIP archive is empty.")
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
            corrupt = zf.testzip()
            if corrupt is not None:
                raise ValidationError(f"ZIP integrity check failed on entry: {corrupt}")
            infos = zf.infolist()
            if len(infos) == 0:
                raise ValidationError("Generated ZIP archive contains no files.")
            if len(infos) > MAX_ZIP_ENTRIES + 5:
                raise ValidationError("ZIP archive exceeds maximum allowed entry count.")
            total_uncompressed = 0
            entries: list[str] = []
            for info in infos:
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/") or re.match(r"^[A-Za-z]:", name):
                    raise ValidationError(f"Unsafe ZIP entry detected: {name}")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValidationError("ZIP archive exceeds maximum uncompressed size limit.")
                entries.append(name)
            return {
                "file_count": len(entries),
                "files": entries,
                "uncompressed_bytes": total_uncompressed,
            }
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(f"Invalid ZIP archive: {type(exc).__name__}")


def _validate_ooxml_zip(data: bytes, required_parts: list[str], label: str) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data), mode="r") as zf:
            if zf.testzip() is not None:
                raise ValidationError(f"Generated {label} archive failed integrity check.")
            names = set(zf.namelist())
            for part in required_parts:
                if part not in names:
                    raise ValidationError(f"Generated {label} missing required part: {part}")
            # Verify all XML parts are well-formed
            for name in names:
                if name.endswith((".xml", ".rels")):
                    ET.fromstring(zf.read(name))
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(f"Generated {label} validation failed: {type(exc).__name__}")


def _validate_generated_bytes(ext: str, data: bytes) -> dict[str, Any]:
    """Performs format-specific integrity validation on generated file bytes."""
    settings = get_settings()
    max_bytes = min(settings.max_upload_bytes, MAX_FILE_SIZE_BYTES_DEFAULT)
    if not data:
        raise ValidationError(f"Generated {ext} file is empty.")
    if len(data) > max_bytes:
        raise ValidationError(
            f"Generated file exceeds the maximum allowed size of {max_bytes // (1024 * 1024)} MB."
        )

    extra: dict[str, Any] = {}
    if ext == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise ValidationError("Generated PDF has an invalid header.")
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) < 1:
            raise ValidationError("Generated PDF contains no pages.")
        extra["page_count"] = len(reader.pages)
    elif ext == ".docx":
        _validate_ooxml_zip(data, ["[Content_Types].xml", "word/document.xml"], "DOCX")
        doc = DocxDocument(io.BytesIO(data))
        extra["paragraph_count"] = len(doc.paragraphs)
    elif ext == ".xlsx":
        _validate_ooxml_zip(
            data,
            ["[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml"],
            "XLSX",
        )
    elif ext == ".pptx":
        _validate_ooxml_zip(
            data,
            ["[Content_Types].xml", "ppt/presentation.xml", "ppt/slides/slide1.xml"],
            "PPTX",
        )
    elif ext == ".zip":
        extra.update(validate_zip_bytes(data))
    elif ext == ".json":
        parsed = json.loads(data.decode("utf-8"))
        extra["json_type"] = type(parsed).__name__
    elif ext == ".py":
        try:
            ast.parse(data.decode("utf-8"))
            extra["syntax_valid"] = True
        except SyntaxError as exc:
            extra["syntax_valid"] = False
            extra["syntax_error"] = f"Line {exc.lineno}: {exc.msg}"

    return extra


def _build_csv_bytes(
    *,
    content: Any = "",
    columns: list[str] | None = None,
    rows: list[list[Any]] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    row_count = 0
    if columns or rows:
        if columns:
            writer.writerow([str(c) for c in columns])
        for r in rows or []:
            if isinstance(r, dict) and columns:
                writer.writerow([r.get(c, "") for c in columns])
            elif isinstance(r, (list, tuple)):
                writer.writerow(list(r))
            else:
                writer.writerow([r])
            row_count += 1
    elif isinstance(content, list) and content:
        if isinstance(content[0], dict):
            headers = list(content[0].keys())
            writer.writerow(headers)
            for item in content:
                writer.writerow([item.get(h, "") if isinstance(item, dict) else item for h in headers])
                row_count += 1
        else:
            for item in content:
                writer.writerow(item if isinstance(item, (list, tuple)) else [item])
                row_count += 1
    else:
        raw_text = str(content or "").strip()
        return (raw_text + ("\n" if raw_text else "")).encode("utf-8"), {
            "row_count": len(raw_text.splitlines()) if raw_text else 0
        }

    return buf.getvalue().encode("utf-8"), {"row_count": row_count}


def _build_json_bytes(content: Any) -> bytes:
    if isinstance(content, (dict, list, int, float, bool)) or content is None:
        return json.dumps(content, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    raw = str(content).strip()
    try:
        parsed = json.loads(raw)
        return json.dumps(parsed, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Generated JSON content is invalid: {exc.msg}")


def _build_zip_from_entries(
    entries: list[dict[str, Any]],
    *,
    root_folder: str = "",
    ensure_readme: bool = True,
    readme_title: str = "Generated Project",
) -> tuple[bytes, dict[str, Any]]:
    if not entries:
        raise ValidationError("No files were provided to create the ZIP archive.")

    clean_root = ""
    if root_folder:
        clean_root = re.sub(r"[^A-Za-z0-9_-]", "-", root_folder).strip("-_")[:60]

    normalized: dict[str, bytes] = {}
    skipped: list[str] = []

    for item in entries:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path") or item.get("filename") or item.get("name") or "")
        safe_rel = sanitize_zip_entry_path(raw_path)
        if safe_rel is None:
            if raw_path:
                skipped.append(raw_path)
            continue

        body = item.get("content", "")
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, (dict, list)) and safe_rel.lower().endswith(".json"):
            data = json.dumps(body, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
        else:
            data = str(body).encode("utf-8")

        if len(normalized) >= MAX_ZIP_ENTRIES:
            raise ValidationError(f"ZIP archive exceeds maximum limit of {MAX_ZIP_ENTRIES} files.")
        normalized[safe_rel] = data

    if not normalized:
        raise ValidationError("All candidate files were excluded or invalid; ZIP archive cannot be empty.")

    # Ensure README.md exists for complete project archives
    has_readme = any(p.rsplit("/", 1)[-1].lower() in ("readme.md", "readme.txt", "readme") for p in normalized)
    if ensure_readme and not has_readme:
        file_list = "\n".join(f"- `{p}`" for p in sorted(normalized.keys()))
        readme_text = (
            f"# {readme_title}\n\n"
            "Generated by ASCEN Engine.\n\n"
            "## Included Files\n\n"
            f"{file_list}\n"
        )
        normalized["README.md"] = readme_text.encode("utf-8")

    total_size = sum(len(b) for b in normalized.values())
    if total_size > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise ValidationError("ZIP archive exceeds maximum uncompressed size limit.")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(normalized.keys()):
            arcname = f"{clean_root}/{rel}" if clean_root else rel
            zf.writestr(arcname, normalized[rel])

    zip_bytes = buf.getvalue()
    info = validate_zip_bytes(zip_bytes)
    info["excluded_count"] = len(skipped)
    if skipped:
        info["excluded"] = skipped[:20]
    return zip_bytes, info


@dataclass
class GeneratedFileSpec:
    filename: str
    content: Any = ""
    title: str = ""
    subtitle: str = ""
    sheets: list[dict[str, Any]] | None = None
    slides: list[dict[str, Any]] | None = None
    columns: list[str] | None = None
    rows: list[list[Any]] | None = None
    files: list[dict[str, Any]] | None = None
    root_folder: str = ""
    ensure_readme: bool = True


def build_attachment_artifact(record: FileRecord) -> dict[str, Any]:
    """Formats a ``FileRecord`` into the standardized chat attachment artifact payload."""
    ext = Path(record.original_name).suffix.lower()
    meta = dict(record.metadata_json or {})
    download_url = f"/api/v1/files/{record.id}/download"
    ws_id = record.workspace_id or meta.get("workspace_id")
    artifact = {
        "type": "generated_file",
        "status": record.status or "ready",
        "file_id": record.id,
        "filename": record.original_name,
        "name": record.original_name,
        "extension": ext,
        "format": ext.lstrip(".").upper() or "FILE",
        "format_label": GENERATED_FILE_FORMATS.get(ext, {}).get("label", "File"),
        "mime_type": record.mime_type,
        "size_bytes": record.size_bytes,
        "url": download_url,
        "download_url": download_url,
        "preview_url": f"/api/v1/files/{record.id}/preview",
        "metadata": meta,
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }
    if ws_id:
        artifact["workspace_id"] = str(ws_id)
    return artifact


class FileGenerationService:
    """Generates, validates, persists, packages, and cleans up downloadable files."""

    def render_bytes(self, spec: GeneratedFileSpec) -> tuple[str, str, str, bytes, dict[str, Any], str]:
        """Renders and validates a file in memory without touching disk.

        Returns ``(safe_name, ext, mime_type, raw_bytes, metadata, text_preview)``.
        """
        safe_name, ext = sanitize_generated_filename(spec.filename)
        mime_type = GENERATED_FILE_FORMATS[ext]["mime"]
        meta: dict[str, Any] = {"extension": ext, "format": ext.lstrip(".").upper()}
        preview = ""

        if ext == ".pdf":
            text = spec.content if isinstance(spec.content, str) else json.dumps(spec.content, indent=2)
            if not (text or "").strip():
                raise ValidationError(f"Cannot generate empty PDF file '{safe_name}'. Please provide document content.")
            if len(text) > MAX_DOCUMENT_CONTENT_CHARS:
                raise ValidationError(
                    f"Document content exceeds the maximum allowed length of {MAX_DOCUMENT_CONTENT_CHARS:,} characters."
                )
            raw, gen_meta = build_pdf_bytes(text, title=spec.title, subtitle=spec.subtitle)
            meta.update(gen_meta)
            preview = text[:6000]
        elif ext == ".docx":
            text = spec.content if isinstance(spec.content, str) else json.dumps(spec.content, indent=2)
            if not (text or "").strip():
                raise ValidationError(f"Cannot generate empty Word document '{safe_name}'. Please provide document content.")
            if len(text) > MAX_DOCUMENT_CONTENT_CHARS:
                raise ValidationError(
                    f"Document content exceeds the maximum allowed length of {MAX_DOCUMENT_CONTENT_CHARS:,} characters."
                )
            raw, gen_meta = build_docx_bytes(text, title=spec.title, subtitle=spec.subtitle)
            meta.update(gen_meta)
            preview = text[:6000]
        elif ext == ".xlsx":
            raw, gen_meta = build_xlsx_bytes(
                sheets=spec.sheets,
                columns=spec.columns,
                rows=spec.rows,
                title=spec.title or Path(safe_name).stem,
            )
            meta.update(gen_meta)
            preview = f"Excel workbook ({gen_meta.get('sheet_count', 1)} sheet(s), {gen_meta.get('row_count', 0)} row(s))"
        elif ext == ".pptx":
            text = spec.content if isinstance(spec.content, str) else ""
            raw, gen_meta = build_pptx_bytes(
                slides=spec.slides,
                content=text,
                title=spec.title or Path(safe_name).stem,
                subtitle=spec.subtitle,
            )
            meta.update(gen_meta)
            preview = f"PowerPoint presentation ({gen_meta.get('slide_count', 1)} slide(s))"
        elif ext == ".csv":
            raw, gen_meta = _build_csv_bytes(
                content=spec.content,
                columns=spec.columns,
                rows=spec.rows,
            )
            meta.update(gen_meta)
            preview = raw.decode("utf-8", errors="replace")[:6000]
        elif ext == ".json":
            raw = _build_json_bytes(spec.content)
            preview = raw.decode("utf-8", errors="replace")[:6000]
        elif ext == ".zip":
            raw, gen_meta = _build_zip_from_entries(
                spec.files or [],
                root_folder=spec.root_folder or Path(safe_name).stem,
                ensure_readme=spec.ensure_readme,
                readme_title=spec.title or Path(safe_name).stem,
            )
            meta.update(gen_meta)
            preview = "\n".join((gen_meta.get("files") or [])[:100])
        else:
            # .txt, .md, .py, .js, .html, .css
            text = spec.content if isinstance(spec.content, str) else str(spec.content or "")
            if not text.strip():
                raise ValidationError(f"Cannot generate empty {ext} file '{safe_name}'.")
            raw = (text.rstrip() + "\n").encode("utf-8")
            preview = text[:6000]

        val_meta = _validate_generated_bytes(ext, raw)
        meta.update(val_meta)
        meta["sha256"] = hashlib.sha256(raw).hexdigest()
        return safe_name, ext, mime_type, raw, meta, preview

    def create_file(
        self,
        db: Session,
        *,
        user_id: str,
        spec: GeneratedFileSpec,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> tuple[FileRecord, dict[str, Any]]:
        """Generates, validates, saves to isolated user storage, and persists metadata.

        Cleans up partial disk files automatically if persistence fails.
        """
        safe_name, ext, mime_type, raw, meta, preview = self.render_bytes(spec)
        if workspace_id:
            meta["workspace_id"] = str(workspace_id)

        stored_name = f"{uuid.uuid4().hex}{ext}"
        target = resolve_user_storage_path(user_id, stored_name)
        tmp_target = resolve_user_storage_path(user_id, f".tmp_{uuid.uuid4().hex}{ext}")
        target.parent.mkdir(parents=True, exist_ok=True)

        try:
            tmp_target.write_bytes(raw)
            os.replace(str(tmp_target), str(target))

            record = FileRecord(
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                workspace_id=str(workspace_id) if workspace_id else None,
                original_name=safe_name,
                stored_name=stored_name,
                mime_type=mime_type,
                size_bytes=len(raw),
                category="generated",
                status="ready",
                metadata_json=meta,
                extracted_text=preview or None,
            )
            db.add(record)
            db.commit()
            db.refresh(record)
            return record, build_attachment_artifact(record)
        except Exception:
            db.rollback()
            for candidate in (tmp_target, target):
                try:
                    if candidate.exists():
                        candidate.unlink()
                except OSError:
                    pass
            raise

    def create_files(
        self,
        db: Session,
        *,
        user_id: str,
        specs: list[GeneratedFileSpec],
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> tuple[list[FileRecord], list[dict[str, Any]]]:
        """Generates multiple files in one request, cleaning up on failure."""
        if not specs:
            raise ValidationError("At least one file specification is required.")
        if len(specs) > MAX_GENERATED_FILES_PER_REQUEST:
            raise ValidationError(
                f"Cannot generate more than {MAX_GENERATED_FILES_PER_REQUEST} files in a single request."
            )

        records: list[FileRecord] = []
        artifacts: list[dict[str, Any]] = []
        try:
            for spec in specs:
                rec, art = self.create_file(
                    db,
                    user_id=user_id,
                    spec=spec,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    workspace_id=workspace_id,
                )
                records.append(rec)
                artifacts.append(art)
            return records, artifacts
        except Exception:
            # Clean up any files already created during this batch
            for rec in records:
                try:
                    p = resolve_user_storage_path(user_id, rec.stored_name)
                    if p.exists():
                        p.unlink()
                    db.delete(rec)
                except Exception:
                    pass
            try:
                db.commit()
            except Exception:
                db.rollback()
            raise

    def list_conversation_generated_files(
        self,
        db: Session,
        *,
        user_id: str,
        conversation_id: str,
    ) -> list[FileRecord]:
        """Returns all existing user-owned generated files belonging to a conversation."""
        records_by_id: dict[str, FileRecord] = {}

        direct = (
            db.query(FileRecord)
            .filter(
                FileRecord.user_id == user_id,
                FileRecord.conversation_id == conversation_id,
                FileRecord.category == "generated",
                FileRecord.status == "ready",
            )
            .order_by(FileRecord.created_at.asc())
            .all()
        )
        for rec in direct:
            records_by_id[rec.id] = rec

        # Also inspect historical message artifacts for records created before conversation_id tracking
        msgs = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.is_active.is_(True),
            )
            .order_by(Message.created_at.asc())
            .all()
        )
        extra_ids: list[str] = []
        for msg in msgs:
            for art in msg.artifacts or []:
                if (
                    isinstance(art, dict)
                    and art.get("file_id")
                    and art.get("type") in ("generated_file", "project_bundle", "file", "image")
                ):
                    fid = str(art["file_id"])
                    if fid not in records_by_id:
                        extra_ids.append(fid)

        if extra_ids:
            found = (
                db.query(FileRecord)
                .filter(
                    FileRecord.user_id == user_id,
                    FileRecord.id.in_(extra_ids),
                    FileRecord.category == "generated",
                )
                .all()
            )
            for rec in found:
                records_by_id[rec.id] = rec

        # Only include files that actually exist on disk
        existing: list[FileRecord] = []
        for rec in records_by_id.values():
            try:
                p = resolve_user_storage_path(user_id, rec.stored_name)
                if p.exists() and p.is_file():
                    existing.append(rec)
            except ValidationError:
                continue
        return existing

    def create_conversation_zip(
        self,
        db: Session,
        *,
        user_id: str,
        conversation_id: str,
        filename: str = "conversation_files.zip",
    ) -> tuple[FileRecord, dict[str, Any]]:
        """Packages all generated files from a conversation into a safe downloadable ZIP."""
        files = self.list_conversation_generated_files(
            db, user_id=user_id, conversation_id=conversation_id
        )
        if not files:
            raise NotFoundError("No generated files were found in this conversation to package into a ZIP.")

        safe_zip_name, _ = sanitize_generated_filename(filename or "conversation_files.zip", ".zip")
        used_names: dict[str, int] = {}
        total_bytes = 0

        buf = io.BytesIO()
        included: list[str] = []
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rec in files:
                # Prevent recursively nesting previously created conversation bundles of identical name
                if rec.original_name == safe_zip_name and rec.mime_type == "application/zip":
                    continue
                path = resolve_user_storage_path(user_id, rec.stored_name)
                data = path.read_bytes()
                total_bytes += len(data)
                if total_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValidationError("Combined conversation files exceed the maximum ZIP size limit.")

                arc_name = os.path.basename(rec.original_name)
                arc_name = re.sub(r"[^A-Za-z0-9._-]", "_", arc_name) or "file"
                count = used_names.get(arc_name.lower(), 0)
                if count > 0:
                    stem = Path(arc_name).stem
                    ext = Path(arc_name).suffix
                    arc_name = f"{stem}_{count + 1}{ext}"
                used_names[arc_name.lower()] = count + 1

                zf.writestr(arc_name, data)
                included.append(arc_name)

            if not included:
                raise NotFoundError("No generated files were available to package into a ZIP.")

            readme = (
                "# Conversation Files Archive\n\n"
                "Packaged by ASCEN Engine.\n\n"
                "## Included Files\n\n"
                + "\n".join(f"- `{name}`" for name in included)
                + "\n"
            )
            if "readme.md" not in used_names:
                zf.writestr("README.md", readme.encode("utf-8"))
                included.append("README.md")

        zip_bytes = buf.getvalue()
        meta = validate_zip_bytes(zip_bytes)
        meta["sha256"] = hashlib.sha256(zip_bytes).hexdigest()
        meta["source"] = "conversation_bundle"

        stored_name = f"{uuid.uuid4().hex}.zip"
        target = resolve_user_storage_path(user_id, stored_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.write_bytes(zip_bytes)
            record = FileRecord(
                user_id=user_id,
                conversation_id=conversation_id,
                original_name=safe_zip_name,
                stored_name=stored_name,
                mime_type="application/zip",
                size_bytes=len(zip_bytes),
                category="generated",
                status="ready",
                metadata_json=meta,
                extracted_text="\n".join(included[:100]),
            )
            db.add(record)
            db.commit()
            db.refresh(record)
            return record, build_attachment_artifact(record)
        except Exception:
            db.rollback()
            if target.exists():
                target.unlink()
            raise

    def link_files_to_message(
        self,
        db: Session,
        *,
        user_id: str,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        """Links generated FileRecords to the persisted assistant message ID."""
        if not file_ids:
            return
        db.query(FileRecord).filter(
            FileRecord.user_id == user_id,
            FileRecord.id.in_(file_ids),
        ).update({FileRecord.message_id: message_id}, synchronize_session=False)
        db.commit()

    def cleanup_expired_and_orphaned_files(
        self,
        db: Session,
        *,
        user_id: str,
        max_age_days: int = 30,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Safely removes expired generated file records and unreferenced disk files
        strictly within the specified user's isolated storage directory.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        removed_records = 0
        removed_orphans = 0
        freed_bytes = 0

        user_records = (
            db.query(FileRecord)
            .filter(FileRecord.user_id == user_id)
            .all()
        )
        active_stored_names: set[str] = set()

        for rec in user_records:
            created = rec.created_at
            if created and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            is_expired = (
                rec.category == "generated"
                and created is not None
                and created < cutoff
            )
            if is_expired:
                try:
                    p = resolve_user_storage_path(user_id, rec.stored_name)
                    if p.exists() and p.is_file():
                        freed_bytes += p.stat().st_size
                        if not dry_run:
                            p.unlink()
                except ValidationError:
                    pass
                removed_records += 1
                if not dry_run:
                    db.delete(rec)
            else:
                active_stored_names.add(rec.stored_name)

        if not dry_run and removed_records:
            db.commit()

        # Scan ONLY the user's top-level storage directory for unreferenced orphan files
        settings = get_settings()
        user_dir = (settings.storage_path / user_id).resolve()
        if user_dir.exists() and user_dir.is_dir():
            for entry in user_dir.iterdir():
                if not entry.is_file():
                    continue
                if entry.name.startswith(".tmp_"):
                    freed_bytes += entry.stat().st_size
                    removed_orphans += 1
                    if not dry_run:
                        entry.unlink()
                    continue
                if entry.name not in active_stored_names:
                    # Only clean orphaned files older than 1 hour so in-flight writes are untouched
                    mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                    if mtime < datetime.now(timezone.utc) - timedelta(hours=1):
                        freed_bytes += entry.stat().st_size
                        removed_orphans += 1
                        if not dry_run:
                            entry.unlink()

        return {
            "removed_records": removed_records,
            "removed_orphan_files": removed_orphans,
            "freed_bytes": freed_bytes,
            "dry_run": dry_run,
        }


file_generation_service = FileGenerationService()
