import io
import os
import re
import uuid
from pathlib import Path
from typing import Any, Optional
from PIL import Image
from app.core.config import get_settings
from app.core.exceptions import ValidationError

ALLOWED_EXTENSIONS: dict[str, set[str]] = {
    ".pdf": {"application/pdf"},
    ".txt": {"text/plain"},
    ".md": {"text/markdown", "text/plain"},
    ".csv": {"text/csv", "application/vnd.ms-excel", "text/plain"},
    ".json": {"application/json", "text/plain"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
    },
    ".xlsx": {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/octet-stream",
    },
    ".png": {"image/png"},
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    ".webp": {"image/webp"},
    ".gif": {"image/gif"},
    ".wav": {"audio/wav", "audio/x-wav", "audio/wave"},
    ".mp3": {"audio/mpeg", "audio/mp3"},
    ".webm": {"audio/webm", "video/webm"},
    ".m4a": {"audio/mp4", "audio/m4a", "audio/x-m4a"},
    ".ogg": {"audio/ogg"},
}

MAGIC_SIGNATURES: dict[str, list[bytes]] = {
    ".pdf": [b"%PDF-"],
    ".png": [b"\x89PNG\r\n\x1a\n"],
    ".jpg": [b"\xff\xd8\xff"],
    ".jpeg": [b"\xff\xd8\xff"],
    ".gif": [b"GIF87a", b"GIF89a"],
    ".docx": [b"PK\x03\x04"],
    ".xlsx": [b"PK\x03\x04"],
    ".webp": [b"RIFF"],
}

DANGEROUS_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".sh", ".ps1", ".dll", ".so", ".dylib",
    ".js", ".mjs", ".php", ".py", ".rb", ".pl", ".jar", ".msi", ".scr", ".vbs",
}


def sanitize_filename(filename: str) -> str:
    base = os.path.basename(filename or "upload")
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return base[:180] or "upload"


def validate_upload(filename: str, content_type: str | None, data: bytes) -> tuple[str, str]:
    """Validates filename extension, MIME type, size limit, and magic bytes.
    Returns (safe_original_name, extension).
    """
    settings = get_settings()
    if not data:
        raise ValidationError("The uploaded file is empty.")
    if len(data) > settings.max_upload_bytes:
        raise ValidationError(
            f"File exceeds the maximum allowed size of {settings.MAX_UPLOAD_SIZE_MB} MB."
        )

    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()

    if ext in DANGEROUS_EXTENSIONS:
        raise ValidationError("This file type is not permitted for security reasons.")
    if ext not in ALLOWED_EXTENSIONS:
        allowed_list = ", ".join(sorted(ALLOWED_EXTENSIONS.keys()))
        raise ValidationError(f"Unsupported file type. Allowed formats: {allowed_list}")

    if content_type:
        normalized_ct = content_type.split(";", 1)[0].strip().lower()
        allowed_mimes = ALLOWED_EXTENSIONS[ext]
        if normalized_ct not in allowed_mimes and normalized_ct != "application/octet-stream":
            raise ValidationError("The file content type does not match its extension.")

    # Verify magic bytes for known binary formats
    if ext in MAGIC_SIGNATURES:
        if not any(data.startswith(sig) for sig in MAGIC_SIGNATURES[ext]):
            raise ValidationError("The uploaded file appears corrupted or does not match its file type.")
        if ext == ".webp" and data[8:12] != b"WEBP":
            raise ValidationError("Invalid WebP image file.")

    return safe_name, ext


def resolve_user_storage_path(user_id: str, stored_name: str) -> Path:
    """Safely resolves a stored file path scoped to a user directory, blocking path traversal."""
    settings = get_settings()
    safe_user = os.path.basename(user_id or "")
    if not safe_user or safe_user != user_id or ".." in user_id or "/" in user_id or "\\" in user_id:
        raise ValidationError("Invalid user storage scope.")
    safe_stored = os.path.basename(stored_name)
    if safe_stored != stored_name or ".." in stored_name or "/" in stored_name or "\\" in stored_name:
        raise ValidationError("Invalid file reference.")
    user_dir = (settings.storage_path / safe_user).resolve()
    target = (user_dir / safe_stored).resolve()
    try:
        target.relative_to(user_dir)
    except ValueError:
        raise ValidationError("Access to the requested file path is denied.")
    return target


def save_user_file(user_id: str, extension: str, data: bytes) -> str:
    settings = get_settings()
    user_dir = (settings.storage_path / user_id).resolve()
    user_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{extension}"
    target = resolve_user_storage_path(user_id, stored_name)
    target.write_bytes(data)
    return stored_name


_IMAGE_FORMAT_MAP: dict[str, tuple[str, str]] = {
    "PNG": ("image/png", ".png"),
    "JPEG": ("image/jpeg", ".jpg"),
    "WEBP": ("image/webp", ".webp"),
    "GIF": ("image/gif", ".gif"),
}

_IMAGE_MAGIC_MAP: dict[str, list[bytes]] = {
    "PNG": [b"\x89PNG\r\n\x1a\n"],
    "JPEG": [b"\xff\xd8\xff"],
    "WEBP": [b"RIFF"],
    "GIF": [b"GIF87a", b"GIF89a"],
}


def validate_image_bytes(
    data: bytes,
    claimed_mime: Optional[str] = None,
    *,
    max_bytes: Optional[int] = None,
) -> dict[str, Any]:
    """Strictly validates generated or downloaded image bytes.

    Checks non-empty size, upper size bound, file magic signature, Pillow decoding,
    supported format (PNG/JPEG/WebP/GIF), and positive pixel dimensions.
    Returns normalized metadata dict.
    """
    settings = get_settings()
    limit = max_bytes or settings.max_upload_bytes
    if not data:
        raise ValidationError("The generated image payload is empty.")
    if len(data) > limit:
        raise ValidationError(
            f"The generated image exceeds the maximum allowed size of {settings.MAX_UPLOAD_SIZE_MB} MB."
        )

    # First check magic header matches a supported raster image format
    if len(data) < 12:
        raise ValidationError("The generated image payload is too small or truncated.")

    try:
        with Image.open(io.BytesIO(data)) as img:
            img_format = (img.format or "").upper()
            if img_format not in _IMAGE_FORMAT_MAP:
                raise ValidationError(f"Unsupported image format: {img_format or 'unknown'}.")
            img.verify()
        with Image.open(io.BytesIO(data)) as img_dim:
            width, height = img_dim.size
            img_format = (img_dim.format or img_format).upper()
    except ValidationError:
        raise
    except Exception:
        raise ValidationError("The returned image data is invalid or corrupted.")

    if width <= 0 or height <= 0:
        raise ValidationError("The generated image has invalid dimensions.")

    expected_sigs = _IMAGE_MAGIC_MAP[img_format]
    if not any(data.startswith(sig) for sig in expected_sigs):
        raise ValidationError("The image file signature does not match its detected format.")
    if img_format == "WEBP" and data[8:12] != b"WEBP":
        raise ValidationError("Invalid WebP image signature.")

    norm_mime, ext = _IMAGE_FORMAT_MAP[img_format]
    if claimed_mime:
        c_low = claimed_mime.split(";", 1)[0].strip().lower()
        # Allow jpeg/jpg synonym or octet-stream if magic bytes+Pillow verified the actual image
        if c_low and not (
            c_low == norm_mime
            or (c_low == "image/jpg" and norm_mime == "image/jpeg")
            or c_low in ("application/octet-stream", "binary/octet-stream")
        ):
            raise ValidationError(
                f"Image content type mismatch (claimed {c_low}, detected {norm_mime})."
            )

    return {
        "mime_type": norm_mime,
        "extension": ext,
        "format": img_format,
        "width": int(width),
        "height": int(height),
        "size_bytes": len(data),
    }


ALLOWED_AUDIO_EXTENSIONS: dict[str, set[str]] = {
    ".webm": {"audio/webm", "video/webm"},
    ".wav": {"audio/wav", "audio/x-wav", "audio/wave"},
    ".mp3": {"audio/mpeg", "audio/mp3"},
    ".ogg": {"audio/ogg", "application/ogg"},
    ".m4a": {"audio/mp4", "audio/m4a", "audio/x-m4a"},
    ".mp4": {"audio/mp4", "video/mp4"},
    ".flac": {"audio/flac", "audio/x-flac"},
    ".aac": {"audio/aac", "audio/x-aac"},
}

MAX_AUDIO_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MIN_AUDIO_RECORDING_BYTES = 200


def validate_audio_upload(
    filename: str,
    content_type: str | None,
    data: bytes,
) -> str:
    """Validates uploaded STT audio recordings (size, format, MIME, non-empty).

    Returns normalized audio MIME type (e.g., 'audio/webm', 'audio/wav').
    """
    if not data:
        raise ValidationError("The audio recording is empty. Please speak and try again.")
    if len(data) < MIN_AUDIO_RECORDING_BYTES:
        raise ValidationError("The recording was too short or empty. Please speak clearly and try again.")
    if len(data) > MAX_AUDIO_UPLOAD_BYTES:
        raise ValidationError("Audio recording exceeds the maximum allowed size of 10 MB.")

    safe_name = sanitize_filename(filename or "recording.webm")
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        raise ValidationError(
            "Unsupported audio format. Allowed formats: WebM, WAV, MP3, OGG, M4A, MP4, FLAC, AAC."
        )

    normalized_ct = (content_type or "").split(";", 1)[0].strip().lower()
    allowed_mimes = ALLOWED_AUDIO_EXTENSIONS[ext]
    if normalized_ct and normalized_ct not in allowed_mimes and normalized_ct != "application/octet-stream":
        raise ValidationError("The uploaded audio content type does not match its file format.")

    if normalized_ct in ("", "application/octet-stream", "video/webm"):
        if ext == ".webm":
            return "audio/webm"
        return sorted(allowed_mimes)[0]
    if normalized_ct == "video/mp4":
        return "audio/mp4"
    return normalized_ct


def validate_audio_bytes(data: bytes, mime_type: str | None = None) -> bool:
    """Validates synthesized TTS audio bytes before sending them to the browser."""
    if not data or len(data) < 64:
        return False
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime in ("audio/wav", "audio/x-wav", "audio/wave"):
        return len(data) > 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if mime in ("audio/mpeg", "audio/mp3"):
        return data.startswith(b"ID3") or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)
    if mime in ("audio/ogg", "application/ogg"):
        return data.startswith(b"OggS")
    if mime in ("audio/flac", "audio/x-flac"):
        return data.startswith(b"fLaC")
    if mime in ("audio/mp4", "audio/m4a", "audio/x-m4a"):
        return len(data) > 12 and data[4:8] == b"ftyp"
    if mime == "audio/webm":
        return data.startswith(b"\x1a\x45\xdf\xa3")
    # Fallback check for generic audio/*: accept only known container headers
    return (
        data[:4] == b"RIFF"
        or data.startswith(b"ID3")
        or data.startswith(b"OggS")
        or data.startswith(b"fLaC")
        or data.startswith(b"\x1a\x45\xdf\xa3")
        or (len(data) > 12 and data[4:8] == b"ftyp")
        or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)
    )


ALLOWED_VIDEO_EXTENSIONS: dict[str, set[str]] = {
    ".mp4": {"video/mp4", "application/mp4"},
    ".webm": {"video/webm", "audio/webm"},
    ".mov": {"video/quicktime", "video/mp4"},
    ".mkv": {"video/x-matroska", "application/octet-stream"},
}


def validate_video_upload(
    filename: str,
    content_type: str | None,
    data: bytes,
) -> tuple[str, str, str]:
    """Validates uploaded video files (size, extension, MIME type, container magic bytes).

    Returns (safe_filename, extension, normalized_mime_type).
    """
    settings = get_settings()
    if not data:
        raise ValidationError("The uploaded video file is empty.")
    if len(data) < 16:
        raise ValidationError("The uploaded video file is too small or corrupted.")
    if len(data) > settings.max_video_upload_bytes:
        raise ValidationError(
            f"Video exceeds the maximum allowed size of {settings.MAX_VIDEO_UPLOAD_SIZE_MB} MB."
        )

    safe_name = sanitize_filename(filename or "video.mp4")
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_VIDEO_EXTENSIONS:
        raise ValidationError(
            "Unsupported video format. Allowed formats: MP4, WebM, MOV, MKV."
        )

    normalized_ct = (content_type or "").split(";", 1)[0].strip().lower()
    allowed_mimes = ALLOWED_VIDEO_EXTENSIONS[ext]
    if normalized_ct and normalized_ct not in allowed_mimes and normalized_ct != "application/octet-stream":
        raise ValidationError("The uploaded video content type does not match its file format.")

    # Container magic byte verification
    is_iso_bmff = len(data) >= 12 and data[4:8] == b"ftyp"
    is_ebml = data.startswith(b"\x1a\x45\xdf\xa3")
    if ext in (".mp4", ".mov") and not is_iso_bmff:
        raise ValidationError("The uploaded MP4/MOV file has an invalid container header.")
    if ext in (".webm", ".mkv") and not is_ebml:
        raise ValidationError("The uploaded WebM/MKV file has an invalid container header.")

    mime_out = normalized_ct if normalized_ct in allowed_mimes else sorted(allowed_mimes)[0]
    if mime_out == "application/octet-stream":
        mime_out = "video/x-matroska" if ext == ".mkv" else "video/mp4"
    return safe_name, ext, mime_out
