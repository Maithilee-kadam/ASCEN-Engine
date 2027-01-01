"""Workspace ZIP/folder ingestion, incremental file upload, and ZIP export helpers."""

import io
import re
import stat
import uuid
import zipfile
from pathlib import Path
from typing import Any, Optional
from sqlalchemy.orm import Session

from app.core.exceptions import ValidationError
from app.database.models import CodeWorkspace, WorkspaceFileVersion
from app.services.workspace.constants import (
    MAX_SINGLE_FILE_BYTES,
    MAX_TOTAL_WORKSPACE_BYTES,
    MAX_WORKSPACE_FILES,
)
from app.services.workspace.diffing import (
    check_exclusion_reason,
    is_binary_bytes,
    strip_common_root_prefix,
    utcnow_iso,
)
from app.services.workspace.fs_store import sanitize_workspace_rel_path


def persist_ingested_files(
    svc: Any,
    db: Session,
    *,
    user_id: str,
    name: str,
    description: str,
    accepted: dict[str, str],
    excluded: list[dict[str, str]],
    conversation_id: Optional[str] = None,
) -> CodeWorkspace:
    if not accepted:
        raise ValidationError(
            "No safe text/source files were found to import. Check excluded files for details."
        )
    clean_name = (name or "Uploaded Project").strip()[:160] or "Uploaded Project"
    ws = CodeWorkspace(
        user_id=user_id,
        conversation_id=conversation_id,
        name=clean_name,
        description=(description or "").strip(),
        excluded_files_json=excluded[:200],
        conversation_history_json=[],
    )
    db.add(ws)
    db.commit()
    db.refresh(ws)

    files_dir = svc.get_files_dir(user_id, ws.id)
    files_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in accepted.items():
        _, target = svc.resolve_workspace_file(user_id, ws.id, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    profile, manifest = svc.build_project_index(accepted, clean_name)
    ws.profile_json = profile
    ws.file_manifest_json = manifest
    ws.conversation_history_json = [
        {
            "role": "assistant",
            "content": (
                f"Workspace ready. {profile['summary']} "
                f"({len(excluded)} item(s) excluded by security/size rules). "
                "Tell me what feature to add, bug to fix, or refactor you'd like."
            ),
            "changed_files": [],
            "status": "ready",
            "ts": utcnow_iso(),
        }
    ]
    db.commit()
    db.refresh(ws)
    svc.ensure_active_chat(db, ws)
    return ws


def ingest_zip(
    svc: Any,
    db: Session,
    *,
    user_id: str,
    zip_bytes: bytes,
    filename: str,
    name: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> CodeWorkspace:
    if not zip_bytes:
        raise ValidationError("Uploaded ZIP file is empty.")
    if len(zip_bytes) > 50 * 1024 * 1024:
        raise ValidationError("ZIP archive exceeds maximum allowed upload size (50 MB).")
    try:
        zf_obj = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile:
        raise ValidationError("Uploaded file is not a valid ZIP archive.")

    accepted: dict[str, str] = {}
    excluded: list[dict[str, str]] = []
    total_bytes = 0

    with zf_obj as zf:
        infos = zf.infolist()
        raw_names = [i.filename.replace("\\", "/") for i in infos if not i.is_dir()]
        prefix = strip_common_root_prefix(raw_names)

        for info in infos:
            if info.is_dir():
                continue
            raw_name = info.filename.replace("\\", "/")
            unix_mode = info.external_attr >> 16
            if unix_mode and stat.S_ISLNK(unix_mode):
                excluded.append({"path": raw_name[:200], "reason": "Symlink entry blocked for security"})
                continue

            rel = raw_name[len(prefix):] if (prefix and raw_name.startswith(prefix)) else raw_name
            try:
                clean_rel = sanitize_workspace_rel_path(rel)
            except ValidationError as exc:
                excluded.append({"path": raw_name[:200], "reason": exc.message})
                continue

            reason = check_exclusion_reason(clean_rel, info.file_size)
            if reason:
                excluded.append({"path": clean_rel, "reason": reason})
                continue
            if len(accepted) >= MAX_WORKSPACE_FILES:
                excluded.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
                continue
            if total_bytes + info.file_size > MAX_TOTAL_WORKSPACE_BYTES:
                excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                continue

            try:
                data = zf.read(info.filename)
            except Exception:
                excluded.append({"path": clean_rel, "reason": "Failed to read archive entry"})
                continue
            if len(data) > MAX_SINGLE_FILE_BYTES:
                excluded.append({"path": clean_rel, "reason": "Actual extracted file exceeds 1 MB limit"})
                continue
            if total_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
                excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                continue
            if is_binary_bytes(data):
                excluded.append({"path": clean_rel, "reason": "Binary file content detected"})
                continue

            total_bytes += len(data)
            accepted[clean_rel] = data.decode("utf-8", errors="replace")

    inferred = name or (prefix.rstrip("/") if prefix else Path(filename or "project.zip").stem)
    return svc._persist_ingested_files(
        db,
        user_id=user_id,
        name=inferred,
        description=f"Imported from ZIP archive ({filename})",
        accepted=accepted,
        excluded=excluded,
        conversation_id=conversation_id,
    )


def ingest_folder_entries(
    svc: Any,
    db: Session,
    *,
    user_id: str,
    entries: list[tuple[str, bytes]],
    name: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> CodeWorkspace:
    if not entries:
        raise ValidationError("No files were provided in folder upload.")
    raw_paths = [p.replace("\\", "/") for p, _ in entries]
    prefix = strip_common_root_prefix(raw_paths)

    accepted: dict[str, str] = {}
    excluded: list[dict[str, str]] = []
    total_bytes = 0

    for raw_path, data in entries:
        norm = raw_path.replace("\\", "/")
        rel = norm[len(prefix):] if (prefix and norm.startswith(prefix)) else norm
        try:
            clean_rel = sanitize_workspace_rel_path(rel)
        except ValidationError as exc:
            excluded.append({"path": norm[:200], "reason": exc.message})
            continue
        reason = check_exclusion_reason(clean_rel, len(data))
        if reason:
            excluded.append({"path": clean_rel, "reason": reason})
            continue
        if len(accepted) >= MAX_WORKSPACE_FILES:
            excluded.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
            continue
        if total_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
            excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
            continue
        if is_binary_bytes(data):
            excluded.append({"path": clean_rel, "reason": "Binary file content detected"})
            continue
        total_bytes += len(data)
        accepted[clean_rel] = data.decode("utf-8", errors="replace")

    inferred = name or (prefix.rstrip("/") if prefix else "Uploaded Folder")
    return svc._persist_ingested_files(
        db,
        user_id=user_id,
        name=inferred,
        description="Imported from project folder",
        accepted=accepted,
        excluded=excluded,
        conversation_id=conversation_id,
    )


def add_files_to_workspace(
    svc: Any,
    db: Session,
    ws: CodeWorkspace,
    entries: list[tuple[str, bytes]],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Safely attaches additional files into an existing workspace without silent overwrites."""
    if not entries:
        raise ValidationError("No files were provided to add.")
    existing_count = len(ws.file_manifest_json or [])
    existing_bytes = sum(int(m.get("size_bytes") or 0) for m in (ws.file_manifest_json or []))
    added: list[str] = []
    skipped: list[dict[str, str]] = []
    change_id = uuid.uuid4().hex[:16]

    for raw_path, data in entries:
        norm = (raw_path or "").replace("\\", "/")
        try:
            clean_rel = sanitize_workspace_rel_path(norm)
        except ValidationError as exc:
            skipped.append({"path": norm[:200], "reason": exc.message})
            continue
        reason = check_exclusion_reason(clean_rel, len(data))
        if reason:
            skipped.append({"path": clean_rel, "reason": reason})
            continue
        if is_binary_bytes(data):
            skipped.append({"path": clean_rel, "reason": "Binary file content detected"})
            continue
        _, target = svc.resolve_workspace_file(ws.user_id, ws.id, clean_rel)
        if target.exists() and not overwrite:
            skipped.append({"path": clean_rel, "reason": "File already exists (overwrite not approved)"})
            continue
        if not target.exists() and existing_count + len(added) >= MAX_WORKSPACE_FILES:
            skipped.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
            continue
        if existing_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
            skipped.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
            continue

        previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
        text = data.decode("utf-8", errors="replace")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        existing_bytes += len(data)
        added.append(clean_rel)
        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_rel,
                action="update" if previous is not None else "create",
                previous_content=previous,
                new_content=text,
                summary="Uploaded additional file",
            )
        )

    db.commit()
    if added:
        svc._reindex(db, ws)
    return {"added": added, "skipped": skipped}


def export_zip(svc: Any, ws: CodeWorkspace) -> tuple[str, bytes]:
    files = svc.read_all_files(ws)
    safe_slug = re.sub(r"[^A-Za-z0-9_-]", "-", ws.name).strip("-") or "workspace-project"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in sorted(files.items()):
            zf.writestr(f"{safe_slug}/{rel}", content.encode("utf-8"))
    return f"{safe_slug}.zip", buf.getvalue()
