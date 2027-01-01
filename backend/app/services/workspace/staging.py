"""Workspace staged-change apply/reject and version-history undo helpers."""

import hashlib
import uuid
from typing import Any, Optional
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import CodeWorkspace, WorkspaceFileVersion
from app.services.workspace.diffing import check_exclusion_reason, utcnow_iso
from app.services.workspace.fs_store import sanitize_workspace_rel_path


def staged_edits_map(ws: CodeWorkspace) -> dict[str, dict[str, Any]]:
    staged = ws.staged_changes_json or {}
    if staged.get("status") != "pending":
        return {}
    return {e["path"]: e for e in (staged.get("edits") or []) if "path" in e}


def apply_staged_changes(
    svc: Any,
    db: Session,
    ws: CodeWorkspace,
    *,
    approved_deletions: Optional[list[str]] = None,
) -> tuple[list[str], list[str]]:
    staged = ws.staged_changes_json or {}
    if staged.get("status") != "pending":
        raise ValidationError("No pending staged changes to apply.")

    approved_del_set = set()
    for p in approved_deletions or []:
        try:
            approved_del_set.add(sanitize_workspace_rel_path(p))
        except ValidationError:
            pass

    change_id = staged.get("change_id") or uuid.uuid4().hex[:16]
    applied: list[str] = []
    skipped_deletions: list[str] = []

    for edit in staged.get("edits") or []:
        action = edit.get("action")
        rel = edit.get("path", "")
        clean_rel, target = svc.resolve_workspace_file(ws.user_id, ws.id, rel)
        previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None

        if action == "delete":
            if clean_rel not in approved_del_set:
                skipped_deletions.append(clean_rel)
                continue
            if target.exists():
                target.unlink()
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="delete",
                    previous_content=previous,
                    new_content=None,
                    summary=edit.get("summary", "Applied AI deletion")[:255],
                )
            )
            applied.append(clean_rel)
        elif action in ("create", "update"):
            new_content = edit.get("updated_content", "")
            reason = check_exclusion_reason(clean_rel, len(new_content.encode("utf-8")))
            if reason:
                raise ValidationError(f"Blocked unsafe change to '{clean_rel}': {reason}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new_content, encoding="utf-8")
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="update" if previous is not None else "create",
                    previous_content=previous,
                    new_content=new_content,
                    summary=edit.get("summary", "Applied AI edit")[:255],
                )
            )
            applied.append(clean_rel)

    ws.staged_changes_json = {
        **staged,
        "status": "applied",
        "applied_at": utcnow_iso(),
        "applied_files": applied,
        "skipped_deletions": skipped_deletions,
    }
    hist = list(ws.conversation_history_json or [])
    hist.append(
        {
            "role": "assistant",
            "content": f"Applied {len(applied)} file change(s)"
            + (
                f" ({len(skipped_deletions)} deletion(s) skipped without explicit approval)."
                if skipped_deletions
                else "."
            ),
            "changed_files": applied,
            "status": "applied",
            "ts": utcnow_iso(),
        }
    )
    ws.conversation_history_json = hist
    svc.sync_active_chat(db, ws, commit=False)
    db.commit()
    svc._reindex(db, ws)
    return applied, skipped_deletions


def reject_staged_changes(svc: Any, db: Session, ws: CodeWorkspace) -> None:
    staged = ws.staged_changes_json or {}
    if staged.get("status") != "pending":
        raise ValidationError("No pending staged changes to reject.")
    ws.staged_changes_json = None
    hist = list(ws.conversation_history_json or [])
    hist.append(
        {
            "role": "assistant",
            "content": "Pending changes rejected. Original project files remain unchanged.",
            "changed_files": [],
            "status": "rejected",
            "ts": utcnow_iso(),
        }
    )
    ws.conversation_history_json = hist
    svc.sync_active_chat(db, ws, commit=False)
    db.commit()
    db.refresh(ws)


def apply_single_staged_file(
    svc: Any,
    db: Session,
    ws: CodeWorkspace,
    *,
    rel_path: str,
    approved_deletion: bool = False,
    expected_base_hash: Optional[str] = None,
) -> str:
    """Applies one staged file change and keeps remaining staged edits pending."""
    staged = dict(ws.staged_changes_json or {})
    if staged.get("status") != "pending":
        raise ValidationError("No pending staged changes to apply.")
    clean_target = sanitize_workspace_rel_path(rel_path)
    edits = list(staged.get("edits") or [])
    match = next((e for e in edits if e.get("path") == clean_target), None)
    if match is None:
        raise NotFoundError(f"No pending staged edit found for '{clean_target}'.")

    action = match.get("action")
    clean_rel, target = svc.resolve_workspace_file(ws.user_id, ws.id, clean_target)
    previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
    check_hash = expected_base_hash or match.get("base_hash")
    if check_hash and previous is not None:
        current_hash = hashlib.sha256(previous.encode("utf-8")).hexdigest()
        if not (current_hash == check_hash or current_hash.startswith(check_hash)):
            raise ValidationError(
                f"Conflict detected for '{clean_rel}': file was modified externally since this diff was staged. "
                "Reject and regenerate the staged change before applying."
            )
    change_id = f"{staged.get('change_id') or uuid.uuid4().hex[:12]}_{uuid.uuid4().hex[:4]}"

    if action == "delete":
        if not approved_deletion:
            raise ValidationError(f"Explicit approval is required to delete '{clean_rel}'.")
        if target.exists():
            target.unlink()
        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_rel,
                action="delete",
                previous_content=previous,
                new_content=None,
                summary=match.get("summary", "Applied AI deletion")[:255],
            )
        )
    elif action in ("create", "update"):
        new_content = match.get("updated_content", "")
        reason = check_exclusion_reason(clean_rel, len(new_content.encode("utf-8")))
        if reason:
            raise ValidationError(f"Blocked unsafe change to '{clean_rel}': {reason}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_content, encoding="utf-8")
        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_rel,
                action="update" if previous is not None else "create",
                previous_content=previous,
                new_content=new_content,
                summary=match.get("summary", "Applied AI edit")[:255],
            )
        )
    else:
        raise ValidationError(f"Unsupported staged action '{action}'.")

    remaining = [e for e in edits if e.get("path") != clean_target]
    if remaining:
        staged["edits"] = remaining
        ws.staged_changes_json = staged
    else:
        ws.staged_changes_json = {
            **staged,
            "edits": [],
            "status": "applied",
            "applied_at": utcnow_iso(),
        }
    hist = list(ws.conversation_history_json or [])
    hist.append(
        {
            "role": "assistant",
            "content": f"Applied staged change for `{clean_rel}`.",
            "changed_files": [clean_rel],
            "status": "applied",
            "ts": utcnow_iso(),
        }
    )
    ws.conversation_history_json = hist
    svc.sync_active_chat(db, ws, commit=False)
    db.commit()
    svc._reindex(db, ws)
    return clean_rel


def reject_single_staged_file(
    svc: Any,
    db: Session,
    ws: CodeWorkspace,
    *,
    rel_path: str,
) -> str:
    """Discards one staged file change without touching the original file on disk."""
    staged = dict(ws.staged_changes_json or {})
    if staged.get("status") != "pending":
        raise ValidationError("No pending staged changes to reject.")
    clean_target = sanitize_workspace_rel_path(rel_path)
    edits = list(staged.get("edits") or [])
    if not any(e.get("path") == clean_target for e in edits):
        raise NotFoundError(f"No pending staged edit found for '{clean_target}'.")

    remaining = [e for e in edits if e.get("path") != clean_target]
    if remaining:
        staged["edits"] = remaining
        ws.staged_changes_json = staged
    else:
        ws.staged_changes_json = None
    hist = list(ws.conversation_history_json or [])
    hist.append(
        {
            "role": "assistant",
            "content": f"Rejected staged change for `{clean_target}`. Original file remains untouched.",
            "changed_files": [],
            "status": "rejected",
            "ts": utcnow_iso(),
        }
    )
    ws.conversation_history_json = hist
    svc.sync_active_chat(db, ws, commit=False)
    db.commit()
    db.refresh(ws)
    return clean_target


def undo_last_change(svc: Any, db: Session, ws: CodeWorkspace) -> list[str]:
    latest = (
        db.query(WorkspaceFileVersion)
        .filter(
            WorkspaceFileVersion.workspace_id == ws.id,
            WorkspaceFileVersion.user_id == ws.user_id,
            WorkspaceFileVersion.action != "restore",
        )
        .order_by(WorkspaceFileVersion.created_at.desc())
        .first()
    )
    if not latest:
        raise ValidationError("No previous file changes available to undo.")

    batch = (
        db.query(WorkspaceFileVersion)
        .filter(
            WorkspaceFileVersion.workspace_id == ws.id,
            WorkspaceFileVersion.user_id == ws.user_id,
            WorkspaceFileVersion.change_id == latest.change_id,
        )
        .all()
    )
    restored: list[str] = []
    for ver in batch:
        clean_rel, target = svc.resolve_workspace_file(ws.user_id, ws.id, ver.file_path)
        if ver.previous_content is None:
            if target.exists():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(ver.previous_content, encoding="utf-8")
        restored.append(clean_rel)
        db.delete(ver)

    ws.staged_changes_json = None
    hist = list(ws.conversation_history_json or [])
    hist.append(
        {
            "role": "assistant",
            "content": f"Undid last change set and restored {len(restored)} file(s).",
            "changed_files": restored,
            "status": "undone",
            "ts": utcnow_iso(),
        }
    )
    ws.conversation_history_json = hist
    svc.sync_active_chat(db, ws, commit=False)
    db.commit()
    svc._reindex(db, ws)
    return restored
