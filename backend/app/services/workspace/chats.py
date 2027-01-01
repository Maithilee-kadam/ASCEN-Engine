"""Workspace conversation thread persistence, activation, search, and serialization helpers."""

import copy
from datetime import datetime, timezone
from typing import Any, Optional
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import CodeWorkspace, WorkspaceConversation
from app.services.workspace.diffing import utcnow_iso


def initial_greeting_message(ws: CodeWorkspace) -> dict[str, Any]:
    profile = ws.profile_json or {}
    return {
        "role": "assistant",
        "content": (
            f"Started a fresh conversation thread for **{ws.name}** "
            f"({len(ws.file_manifest_json or [])} files indexed). "
            f"{profile.get('summary', '')} What would you like to build or fix next?"
        ).strip(),
        "changed_files": [],
        "status": "ready",
        "ts": utcnow_iso(),
    }


def auto_chat_title(messages: list[dict[str, Any]], fallback: str = "New Chat") -> str:
    for msg in messages or []:
        if isinstance(msg, dict) and msg.get("role") == "user":
            clean = " ".join(str(msg.get("content") or "").strip().split())
            if clean:
                return (clean[:56] + "...") if len(clean) > 59 else clean
    return fallback


def ensure_active_chat(svc: Any, db: Session, ws: CodeWorkspace) -> WorkspaceConversation:
    if ws.active_chat_id:
        existing = (
            db.query(WorkspaceConversation)
            .filter(
                WorkspaceConversation.id == ws.active_chat_id,
                WorkspaceConversation.workspace_id == ws.id,
                WorkspaceConversation.user_id == ws.user_id,
            )
            .first()
        )
        if existing is not None:
            return existing

    latest = (
        db.query(WorkspaceConversation)
        .filter(
            WorkspaceConversation.workspace_id == ws.id,
            WorkspaceConversation.user_id == ws.user_id,
        )
        .order_by(WorkspaceConversation.updated_at.desc())
        .first()
    )
    if latest is not None:
        ws.active_chat_id = latest.id
        ws.conversation_history_json = list(latest.messages_json or [])
        ws.staged_changes_json = (
            copy.deepcopy(latest.staged_changes_json) if latest.staged_changes_json else None
        )
        db.commit()
        db.refresh(ws)
        return latest

    initial_msgs = list(ws.conversation_history_json or [])
    if not initial_msgs:
        initial_msgs = [svc._initial_greeting_message(ws)]
    chat = WorkspaceConversation(
        workspace_id=ws.id,
        user_id=ws.user_id,
        title=svc._auto_chat_title(initial_msgs, fallback="New Chat"),
        messages_json=initial_msgs,
        staged_changes_json=(
            copy.deepcopy(ws.staged_changes_json) if ws.staged_changes_json else None
        ),
    )
    db.add(chat)
    db.flush()
    ws.active_chat_id = chat.id
    ws.conversation_history_json = initial_msgs
    db.commit()
    db.refresh(chat)
    db.refresh(ws)
    return chat


def sync_active_chat(
    svc: Any,
    db: Session,
    ws: CodeWorkspace,
    *,
    chat_id: Optional[str] = None,
    messages: Optional[list[dict[str, Any]]] = None,
    staged_changes: Optional[dict[str, Any]] = None,
    update_staged: bool = False,
    last_task_id: Optional[str] = None,
    commit: bool = True,
) -> WorkspaceConversation:
    target_id = chat_id or ws.active_chat_id
    chat = None
    if target_id:
        chat = (
            db.query(WorkspaceConversation)
            .filter(
                WorkspaceConversation.id == target_id,
                WorkspaceConversation.workspace_id == ws.id,
                WorkspaceConversation.user_id == ws.user_id,
            )
            .first()
        )
    if chat is None:
        chat = svc.ensure_active_chat(db, ws)

    if messages is not None:
        chat.messages_json = list(messages)
    elif chat.id == ws.active_chat_id:
        chat.messages_json = list(ws.conversation_history_json or [])

    if update_staged:
        chat.staged_changes_json = copy.deepcopy(staged_changes) if staged_changes else None
    elif chat.id == ws.active_chat_id:
        chat.staged_changes_json = (
            copy.deepcopy(ws.staged_changes_json) if ws.staged_changes_json else None
        )

    if last_task_id:
        chat.last_task_id = last_task_id

    if chat.title in ("New Chat", "Initial Chat", "New Conversation"):
        auto = svc._auto_chat_title(chat.messages_json or [], fallback=chat.title)
        if auto != chat.title:
            chat.title = auto

    chat.updated_at = datetime.now(timezone.utc)
    if commit:
        db.commit()
        db.refresh(chat)
    return chat


def serialize_chat_summary(chat: WorkspaceConversation) -> dict[str, Any]:
    staged = chat.staged_changes_json or {}
    return {
        "id": chat.id,
        "workspace_id": chat.workspace_id,
        "title": chat.title,
        "message_count": len(chat.messages_json or []),
        "has_staged_changes": staged.get("status") == "pending",
        "last_task_id": chat.last_task_id,
        "created_at": chat.created_at,
        "updated_at": chat.updated_at,
    }


def list_workspace_chats(
    svc: Any, db: Session, ws: CodeWorkspace, query: Optional[str] = None
) -> list[WorkspaceConversation]:
    svc.ensure_active_chat(db, ws)
    rows = (
        db.query(WorkspaceConversation)
        .filter(
            WorkspaceConversation.workspace_id == ws.id,
            WorkspaceConversation.user_id == ws.user_id,
        )
        .order_by(WorkspaceConversation.updated_at.desc())
        .all()
    )
    q = (query or "").strip().lower()
    if not q:
        return rows
    matched: list[WorkspaceConversation] = []
    for row in rows:
        if q in (row.title or "").lower():
            matched.append(row)
            continue
        if any(q in str(m.get("content") or "").lower() for m in (row.messages_json or [])):
            matched.append(row)
    return matched


def get_workspace_chat(
    db: Session, ws: CodeWorkspace, chat_id: str
) -> WorkspaceConversation:
    chat = (
        db.query(WorkspaceConversation)
        .filter(
            WorkspaceConversation.id == chat_id,
            WorkspaceConversation.workspace_id == ws.id,
            WorkspaceConversation.user_id == ws.user_id,
        )
        .first()
    )
    if not chat:
        raise NotFoundError("Workspace conversation not found.")
    return chat


def create_workspace_chat(
    svc: Any, db: Session, ws: CodeWorkspace, *, title: Optional[str] = None
) -> WorkspaceConversation:
    if ws.active_chat_id:
        svc.sync_active_chat(db, ws, commit=False)
    initial_msgs = [svc._initial_greeting_message(ws)]
    clean_title = (title or "").strip()[:200] or "New Chat"
    chat = WorkspaceConversation(
        workspace_id=ws.id,
        user_id=ws.user_id,
        title=clean_title,
        messages_json=initial_msgs,
        staged_changes_json=None,
    )
    db.add(chat)
    db.flush()
    ws.active_chat_id = chat.id
    ws.conversation_history_json = list(initial_msgs)
    ws.staged_changes_json = None
    db.commit()
    db.refresh(chat)
    db.refresh(ws)
    return chat


def activate_workspace_chat(
    svc: Any, db: Session, ws: CodeWorkspace, chat_id: str
) -> WorkspaceConversation:
    if ws.active_chat_id and ws.active_chat_id != chat_id:
        svc.sync_active_chat(db, ws, commit=False)
    target = svc.get_workspace_chat(db, ws, chat_id)
    ws.active_chat_id = target.id
    ws.conversation_history_json = list(target.messages_json or [])
    ws.staged_changes_json = (
        copy.deepcopy(target.staged_changes_json) if target.staged_changes_json else None
    )
    db.commit()
    db.refresh(target)
    db.refresh(ws)
    return target


def rename_workspace_chat(
    svc: Any, db: Session, ws: CodeWorkspace, chat_id: str, title: str
) -> WorkspaceConversation:
    chat = svc.get_workspace_chat(db, ws, chat_id)
    clean = (title or "").strip()[:200]
    if not clean:
        raise ValidationError("Conversation title cannot be empty.")
    chat.title = clean
    db.commit()
    db.refresh(chat)
    return chat


def delete_workspace_chat(
    svc: Any, db: Session, ws: CodeWorkspace, chat_id: str
) -> None:
    chat = svc.get_workspace_chat(db, ws, chat_id)
    was_active = ws.active_chat_id == chat.id
    db.delete(chat)
    db.flush()
    if was_active:
        ws.active_chat_id = None
        next_chat = (
            db.query(WorkspaceConversation)
            .filter(
                WorkspaceConversation.workspace_id == ws.id,
                WorkspaceConversation.user_id == ws.user_id,
            )
            .order_by(WorkspaceConversation.updated_at.desc())
            .first()
        )
        if next_chat is not None:
            ws.active_chat_id = next_chat.id
            ws.conversation_history_json = list(next_chat.messages_json or [])
            ws.staged_changes_json = (
                copy.deepcopy(next_chat.staged_changes_json)
                if next_chat.staged_changes_json
                else None
            )
        else:
            initial_msgs = [svc._initial_greeting_message(ws)]
            fresh = WorkspaceConversation(
                workspace_id=ws.id,
                user_id=ws.user_id,
                title="New Chat",
                messages_json=initial_msgs,
                staged_changes_json=None,
            )
            db.add(fresh)
            db.flush()
            ws.active_chat_id = fresh.id
            ws.conversation_history_json = initial_msgs
            ws.staged_changes_json = None
    db.commit()
    db.refresh(ws)
