import os
from pathlib import Path

import pytest

from app.core.exceptions import ValidationError
from app.services.workspace.fs_store import (
    get_files_dir,
    get_workspace_root,
    is_reparse_or_symlink_safe,
    resolve_workspace_file,
    safe_lstat,
    safe_read_bytes,
    sanitize_log_path,
    sanitize_workspace_rel_path,
    strip_extended_prefix,
    to_extended_path,
)


def test_extended_path_helpers_roundtrip():
    long_rel = os.path.join("a" * 60, "b" * 60, "c" * 60, "d" * 60, "file.txt")
    raw = os.path.abspath(long_rel)
    ext = to_extended_path(raw)
    if os.name == "nt":
        assert ext.startswith("\\\\?\\")
        assert strip_extended_prefix(ext) == raw
    else:
        assert ext == raw


def test_safe_lstat_and_read_bytes_handle_long_path(tmp_path: Path):
    nested = tmp_path / ("d" * 60) / ("e" * 60) / ("f" * 60) / ("g" * 60)
    os.makedirs(to_extended_path(nested, force=True), exist_ok=True)
    target = nested / "deep_file.txt"
    payload = b"hello deep windows path"
    with open(to_extended_path(target, force=True), "wb") as fh:
        fh.write(payload)

    st = safe_lstat(target)
    assert st.st_size == len(payload)
    assert safe_read_bytes(target) == payload
    assert is_reparse_or_symlink_safe(target) is False


def test_is_reparse_or_symlink_safe_handles_missing_path(tmp_path: Path):
    missing = tmp_path / "does_not_exist.txt"
    assert is_reparse_or_symlink_safe(missing) is True


def test_sanitize_log_path_strips_extended_prefix_and_root(tmp_path: Path):
    root = tmp_path / "ws_files"
    file_path = root / "src" / "main.py"
    ext = to_extended_path(file_path, force=True)
    assert sanitize_log_path(ext, root) == "src/main.py"
    assert sanitize_log_path(None, root) == "<none>"
    assert sanitize_log_path("", root) == "<empty>"


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "../secret.txt",
        "src/../../etc/passwd",
        "/etc/passwd",
        "C:\\Windows\\System32\\cmd.exe",
        "src/bad\x00.py",
        ".",
    ],
)
def test_sanitize_workspace_rel_path_blocks_unsafe_inputs(bad_path: str):
    with pytest.raises(ValidationError):
        sanitize_workspace_rel_path(bad_path)


def test_workspace_root_and_file_containment(tmp_path: Path, monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))

    ws_root = get_workspace_root("user-1", "ws-1")
    files_dir = get_files_dir("user-1", "ws-1")
    assert files_dir == ws_root / "files"

    clean_rel, target = resolve_workspace_file("user-1", "ws-1", "src\\app.py")
    assert clean_rel == "src/app.py"
    assert target == (files_dir / "src" / "app.py").resolve()

    with pytest.raises(ValidationError):
        get_workspace_root("../user-2", "ws-1")
    with pytest.raises(ValidationError):
        get_workspace_root("user-1", "../ws-2")
