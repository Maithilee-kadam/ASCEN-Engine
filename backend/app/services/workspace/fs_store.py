"""Windows-safe filesystem helpers for Code Workspace storage.

Handles:
- NTFS extended-length paths (``\\\\?\\``) for paths approaching/exceeding MAX_PATH (260 chars).
- POSIX symlinks and Windows NTFS reparse points (including WSL/Docker LX symlinks) via ``os.lstat``.
- Strict containment within ``STORAGE_DIR/<user_id>/workspaces/<workspace_id>/files``.
- Log-safe relative path formatting that never exposes host usernames or storage roots.
"""

import os
import re
import stat
from pathlib import Path
from typing import Any, Optional

from app.core.config import get_settings
from app.core.exceptions import ValidationError

_EXT_PREFIX = "\\\\?\\"
_EXT_UNC_PREFIX = "\\\\?\\UNC\\"
_MAX_PATH_THRESHOLD = 240
_REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def to_extended_path(path: Path | str, *, force: bool = False) -> str:
    """Returns a Windows ``\\\\?\\`` extended-length path when needed (no-op on POSIX)."""
    raw = str(path)
    if os.name != "nt":
        return raw
    if raw.startswith(_EXT_PREFIX):
        return raw
    abs_p = os.path.abspath(raw)
    if not force and len(abs_p) < _MAX_PATH_THRESHOLD:
        return abs_p
    if abs_p.startswith("\\\\"):
        return _EXT_UNC_PREFIX + abs_p[2:]
    return _EXT_PREFIX + abs_p


def strip_extended_prefix(path: str) -> str:
    """Removes Windows ``\\\\?\\`` or ``\\\\?\\UNC\\`` prefix for display or relative calculations."""
    if path.startswith(_EXT_UNC_PREFIX):
        return "\\\\" + path[len(_EXT_UNC_PREFIX):]
    if path.startswith(_EXT_PREFIX):
        return path[len(_EXT_PREFIX):]
    return path


def safe_lstat(path: Path | str) -> os.stat_result:
    """Calls ``os.lstat`` using Windows extended-length paths when needed."""
    return os.lstat(to_extended_path(path))


def safe_read_bytes(path: Path | str) -> bytes:
    """Reads file bytes using Windows extended-length paths when needed."""
    with open(to_extended_path(path), "rb") as fh:
        return fh.read()


def is_symlink_or_reparse_point(path: Path) -> bool:
    """Returns True for POSIX symlinks and Windows NTFS reparse points (including WSL/Docker LX symlinks).

    Uses ``os.lstat()`` so it never follows links or triggers WinError 1920 on LX symlinks.
    Raises OSError (e.g. FileNotFoundError, PermissionError) if lstat itself fails.
    """
    st = safe_lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(file_attrs & _REPARSE_FLAG)


def is_reparse_or_symlink_safe(path: Path) -> bool:
    """Returns True for symlinks, NTFS reparse points, or un-lstat-able paths."""
    try:
        return is_symlink_or_reparse_point(path)
    except OSError:
        return True


def sanitize_log_path(path: Any, root: Optional[Path] = None) -> str:
    """Formats a filesystem path for logs without leaking host usernames or absolute storage roots."""
    if path is None:
        return "<none>"
    raw = strip_extended_prefix(str(path))
    if not raw:
        return "<empty>"
    try:
        p = Path(raw)
        if root is not None:
            try:
                return p.relative_to(root).as_posix()[:240]
            except ValueError:
                pass
            try:
                return p.resolve(strict=False).relative_to(root.resolve(strict=False)).as_posix()[:240]
            except (ValueError, OSError):
                pass
        return (p.name or "<path>")[:120]
    except Exception:
        return "<path>"


def sanitize_workspace_rel_path(raw_path: str) -> str:
    """Normalizes and strictly validates a relative workspace path (blocks traversal/drive/absolute)."""
    if not raw_path or not isinstance(raw_path, str):
        raise ValidationError("Invalid empty file path.")
    if "\x00" in raw_path:
        raise ValidationError("File path contains invalid null byte.")
    normalized = raw_path.replace("\\", "/").strip()
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValidationError("Absolute file paths are not allowed.")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValidationError("Path traversal is not allowed.")
    for p in parts:
        if len(p) > 160:
            raise ValidationError("Filename segment is too long.")
    return "/".join(parts)


def get_workspace_root(user_id: str, workspace_id: str) -> Path:
    """Returns the resolved root directory for a user's workspace, enforcing storage containment."""
    settings = get_settings()
    safe_user = os.path.basename(user_id or "")
    safe_ws = os.path.basename(workspace_id or "")
    if not safe_user or safe_user != user_id or ".." in user_id:
        raise ValidationError("Invalid user workspace scope.")
    if not safe_ws or safe_ws != workspace_id or ".." in workspace_id:
        raise ValidationError("Invalid workspace identifier.")
    base = settings.storage_path.resolve()
    ws_root = (base / safe_user / "workspaces" / safe_ws).resolve()
    try:
        ws_root.relative_to(base)
    except ValueError:
        raise ValidationError("Workspace path escapes storage root.")
    return ws_root


def get_files_dir(user_id: str, workspace_id: str) -> Path:
    return get_workspace_root(user_id, workspace_id) / "files"


def resolve_workspace_file(user_id: str, workspace_id: str, rel_path: str) -> tuple[str, Path]:
    clean_rel = sanitize_workspace_rel_path(rel_path)
    files_dir = get_files_dir(user_id, workspace_id).resolve()
    target = (files_dir / clean_rel).resolve()
    try:
        target.relative_to(files_dir)
    except ValueError:
        raise ValidationError("Access outside workspace directory is denied.")
    return clean_rel, target
