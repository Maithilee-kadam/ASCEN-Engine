import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
import threading
from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.agent.orchestrator import ascen_agent
from app.core.exceptions import AscenException, NotFoundError, ValidationError
from app.database.models import Conversation, FileRecord, Message, Task, User, utcnow
from app.services.file_generation_service import file_generation_service
from app.services.workspace_service import workspace_service
from app.database.session import get_db
from app.schemas.chat import (
    ConversationCreateRequest,
    ConversationDetailResponse,
    ConversationResponse,
    ConversationUpdateRequest,
    EditMessageRequest,
    EditMessageResponse,
    MessageResponse,
    MessageVersionSummary,
    SendMessageRequest,
    SendMessageResponse,
)
from app.security.dependencies import get_current_user

router = APIRouter(prefix="/conversations", tags=["Chat"])

# Non-blocking per-conversation lock preventing duplicate/concurrent edit regenerations
_EDIT_LOCK_GUARD = threading.Lock()
_ACTIVE_CONV_EDITS: set[str] = set()


def _acquire_edit_lock(conversation_id: str) -> None:
    with _EDIT_LOCK_GUARD:
        if conversation_id in _ACTIVE_CONV_EDITS:
            raise AscenException(
                "A message edit or regeneration is already in progress for this conversation.",
                status_code=409,
                error_code="edit_in_progress",
            )
        _ACTIVE_CONV_EDITS.add(conversation_id)


def _release_edit_lock(conversation_id: str) -> None:
    with _EDIT_LOCK_GUARD:
        _ACTIVE_CONV_EDITS.discard(conversation_id)


def _sort_messages(msgs: list[Message]) -> list[Message]:
    return sorted(msgs, key=lambda m: (m.created_at, 0 if m.role == "user" else 1, m.id))


def _active_messages(db: Session, conversation_id: str) -> list[Message]:
    rows = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id, Message.is_active.is_(True))
        .all()
    )
    return _sort_messages(rows)


def _serialize_messages_with_versions(
    db: Session, conversation_id: str, messages: list[Message]
) -> list[MessageResponse]:
    group_ids = {m.edit_group_id for m in messages if m.edit_group_id}
    versions_by_group: dict[str, list[str]] = {}
    if group_ids:
        rows = (
            db.query(Message.id, Message.edit_group_id, Message.created_at)
            .filter(
                Message.conversation_id == conversation_id,
                Message.edit_group_id.in_(group_ids),
            )
            .all()
        )
        grouped: dict[str, list[tuple[datetime, str]]] = {}
        for row_id, g_id, created_at in rows:
            if g_id:
                grouped.setdefault(g_id, []).append((created_at, row_id))
        for g_id, items in grouped.items():
            items.sort(key=lambda item: (item[0], item[1]))
            versions_by_group[g_id] = [item[1] for item in items]

    result: list[MessageResponse] = []
    for m in messages:
        resp = MessageResponse.model_validate(m)
        if m.edit_group_id and m.edit_group_id in versions_by_group:
            v_ids = versions_by_group[m.edit_group_id]
            resp.version_ids = v_ids
            resp.version_count = len(v_ids)
            resp.version_index = (v_ids.index(m.id) + 1) if m.id in v_ids else len(v_ids)
        result.append(resp)
    return result


def _link_assistant_artifacts(
    db: Session, user_id: str, assistant_msg: Message, artifacts: list | None
) -> None:
    gen_file_ids = [
        str(art["file_id"])
        for art in (artifacts or [])
        if isinstance(art, dict)
        and art.get("file_id")
        and art.get("type") in ("generated_file", "project_bundle", "file", "image")
    ]
    if gen_file_ids:
        file_generation_service.link_files_to_message(
            db,
            user_id=user_id,
            message_id=assistant_msg.id,
            file_ids=gen_file_ids,
        )

    exec_artifacts = [
        art
        for art in (assistant_msg.artifacts or [])
        if isinstance(art, dict) and art.get("type") == "code_execution" and art.get("execution_id")
    ]
    if exec_artifacts:
        from app.database.models import ChatCodeExecution

        updated_arts = list(assistant_msg.artifacts or [])
        changed = False
        for i, art in enumerate(updated_arts):
            if isinstance(art, dict) and art.get("type") == "code_execution" and art.get("execution_id"):
                exec_row = (
                    db.query(ChatCodeExecution)
                    .filter(
                        ChatCodeExecution.id == str(art["execution_id"]),
                        ChatCodeExecution.user_id == user_id,
                    )
                    .first()
                )
                if exec_row:
                    exec_row.message_id = assistant_msg.id
                new_art = dict(art)
                new_art["message_id"] = assistant_msg.id
                updated_arts[i] = new_art
                changed = True
        if changed:
            assistant_msg.artifacts = updated_arts
            db.commit()
            db.refresh(assistant_msg)


def _resolve_original_attachments(
    db: Session, user_id: str, conv: Conversation, original_msg: Message
) -> tuple[list[FileRecord], object | None, bool]:
    raw_atts = original_msg.attachments or []
    file_ids: list[str] = []
    ws_id_from_att: str | None = None
    for att in raw_atts:
        if not isinstance(att, dict):
            continue
        if att.get("type") == "workspace_folder":
            if att.get("workspace_id"):
                ws_id_from_att = str(att["workspace_id"])
            continue
        fid = att.get("file_id")
        if fid:
            file_ids.append(str(fid))

    attached_files: list[FileRecord] = []
    if file_ids:
        found = (
            db.query(FileRecord)
            .filter(FileRecord.id.in_(file_ids), FileRecord.user_id == user_id)
            .all()
        )
        by_id = {f.id: f for f in found}
        attached_files = [by_id[fid] for fid in file_ids if fid in by_id]

    attached_ws = None
    ws_explicit = False
    if ws_id_from_att:
        try:
            candidate = workspace_service.get_user_workspace(db, user_id, ws_id_from_att)
            if not candidate.conversation_id or candidate.conversation_id == conv.id:
                attached_ws = candidate
                ws_explicit = True
        except Exception:
            attached_ws = None
    if attached_ws is None:
        attached_ws = workspace_service.get_conversation_workspace(db, user_id, conv.id)
    return attached_files, attached_ws, ws_explicit


def _ensure_after(base_dt: datetime | None, candidate: datetime) -> datetime:
    if base_dt is None:
        return candidate
    b = base_dt if base_dt.tzinfo is not None else base_dt.replace(tzinfo=timezone.utc)
    c = candidate if candidate.tzinfo is not None else candidate.replace(tzinfo=timezone.utc)
    return (b + timedelta(microseconds=1)) if c <= b else c


def _next_message_ts(db: Session, conversation_id: str) -> datetime:
    active = _active_messages(db, conversation_id)
    last_ts = active[-1].created_at if active else None
    return _ensure_after(last_ts, utcnow())


def _park_tail_and_create_edit(
    db: Session,
    conv: Conversation,
    original_msg: Message,
    clean_prompt: str,
) -> tuple[Message, list[Message]]:
    active = _active_messages(db, conv.id)
    idx = next((i for i, m in enumerate(active) if m.id == original_msg.id), -1)
    if idx < 0:
        raise ValidationError("Only messages in the current conversation branch can be edited.")

    prior_msgs = active[:idx]
    tail_msgs = active[idx:]
    group_id = original_msg.edit_group_id or original_msg.id
    original_msg.edit_group_id = group_id

    for m in tail_msgs:
        m.is_active = False
        m.parked_under_version_id = original_msg.id

    last_prior_ts = prior_msgs[-1].created_at if prior_msgs else None
    new_ts = _ensure_after(last_prior_ts, utcnow())

    new_user_msg = Message(
        conversation_id=conv.id,
        role="user",
        content=clean_prompt,
        attachments=copy.deepcopy(original_msg.attachments or []),
        status="completed",
        is_active=True,
        edit_group_id=group_id,
        parked_under_version_id=None,
        created_at=new_ts,
    )
    db.add(new_user_msg)
    db.commit()
    db.refresh(new_user_msg)
    db.refresh(conv)
    return new_user_msg, tail_msgs


def _rollback_failed_edit(
    db: Session,
    conv_id: str,
    original_msg_id: str,
    new_user_msg_id: str | None,
    new_assistant_msg_id: str | None = None,
) -> None:
    try:
        if new_assistant_msg_id:
            db.query(Message).filter(
                Message.id == new_assistant_msg_id, Message.conversation_id == conv_id
            ).delete(synchronize_session=False)
        if new_user_msg_id:
            db.query(Message).filter(
                Message.id == new_user_msg_id, Message.conversation_id == conv_id
            ).delete(synchronize_session=False)

        parked = (
            db.query(Message)
            .filter(
                Message.conversation_id == conv_id,
                Message.parked_under_version_id == original_msg_id,
            )
            .all()
        )
        for m in parked:
            m.is_active = True
            m.parked_under_version_id = None
        db.commit()
    except Exception:
        db.rollback()


def _get_user_conversation(db: Session, user_id: str, conversation_id: str) -> Conversation:
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .first()
    )
    if not conv:
        raise NotFoundError("Conversation not found.")
    return conv


def _auto_title(content: str) -> str:
    clean = " ".join((content or "").strip().split())
    return (clean[:56] + "...") if len(clean) > 59 else (clean or "New Conversation")


@router.get("", response_model=list[ConversationResponse])
def list_conversations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(Conversation).filter(Conversation.user_id == current_user.id)
    return q.order_by(Conversation.updated_at.desc()).all()


@router.post("", response_model=ConversationResponse, status_code=status.HTTP_201_CREATED)
def create_conversation(
    payload: ConversationCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = Conversation(
        user_id=current_user.id,
        title=(payload.title or "New Conversation").strip(),
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


@router.get("/{conversation_id}/status")
async def get_conversation_model_status(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.router.model_metadata import compute_conversation_token_status

    conv = _get_user_conversation(db, current_user.id, conversation_id)
    return await compute_conversation_token_status(db, current_user.id, conv.id)


@router.get("/{conversation_id}", response_model=ConversationDetailResponse)
def get_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = _get_user_conversation(db, current_user.id, conversation_id)
    active = _active_messages(db, conv.id)
    return ConversationDetailResponse(
        id=conv.id,
        title=conv.title,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        messages=_serialize_messages_with_versions(db, conv.id, active),
    )


@router.patch("/{conversation_id}", response_model=ConversationResponse)
def rename_conversation(
    conversation_id: str,
    payload: ConversationUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = _get_user_conversation(db, current_user.id, conversation_id)
    conv.title = payload.title.strip()
    db.commit()
    db.refresh(conv)
    return conv


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = _get_user_conversation(db, current_user.id, conversation_id)
    db.delete(conv)
    db.commit()
    return None


async def _send_message_impl(
    conversation_id: str,
    payload: SendMessageRequest,
    current_user: User,
    db: Session,
    *,
    on_event=None,
) -> SendMessageResponse:
    conv = _get_user_conversation(db, current_user.id, conversation_id)

    workspace_explicit = "workspace_id" in payload.model_fields_set
    attached_ws = None
    if workspace_explicit:
        if payload.workspace_id:
            attached_ws = workspace_service.get_user_workspace(
                db, current_user.id, payload.workspace_id
            )
            if attached_ws.conversation_id and attached_ws.conversation_id != conv.id:
                raise ValidationError(
                    "This project workspace is already attached to a different conversation."
                )
            if not attached_ws.conversation_id:
                attached_ws.conversation_id = conv.id
                db.commit()
                db.refresh(attached_ws)
    else:
        attached_ws = workspace_service.get_conversation_workspace(
            db, current_user.id, conv.id
        )

    attached_files: list[FileRecord] = []
    if payload.attachment_ids:
        attached_files = (
            db.query(FileRecord)
            .filter(
                FileRecord.id.in_(payload.attachment_ids),
                FileRecord.user_id == current_user.id,
            )
            .all()
        )

    attachment_meta = [
        {
            "type": "file",
            "file_id": f.id,
            "name": f.original_name,
            "mime_type": f.mime_type,
            "size_bytes": f.size_bytes,
            "url": f"/api/v1/files/{f.id}/download",
        }
        for f in attached_files
    ]
    if attached_ws is not None and payload.include_workspace_attachment:
        attachment_meta.append(
            {
                "type": "workspace_folder",
                "workspace_id": attached_ws.id,
                "file_id": attached_ws.id,
                "name": attached_ws.name,
                "file_count": len(attached_ws.file_manifest_json or []),
                "mime_type": "application/x-directory",
                "url": f"/api/v1/workspaces/{attached_ws.id}/download",
            }
        )

    user_msg = Message(
        conversation_id=conv.id,
        role="user",
        content=payload.content.strip(),
        attachments=attachment_meta,
        status="completed",
        created_at=_next_message_ts(db, conv.id),
    )
    db.add(user_msg)
    if conv.title == "New Conversation":
        conv.title = _auto_title(payload.content)
    db.commit()
    db.refresh(user_msg)
    db.refresh(conv)

    agent_result = await ascen_agent.handle_user_request(
        db=db,
        user_id=current_user.id,
        conversation=conv,
        prompt=payload.content.strip(),
        attached_files=attached_files,
        mode=payload.mode,
        workspace=attached_ws,
        use_workspace_fallback=not workspace_explicit,
        on_event=on_event,
        allow_network=bool(payload.allow_network),
    )

    user_msg.task_id = agent_result.parent_task_id

    assistant_msg = Message(
        conversation_id=conv.id,
        role="assistant",
        content=agent_result.content if agent_result.status in ("completed", "completed_unverified") else "",
        artifacts=agent_result.artifacts,
        status=agent_result.status,
        error_message=agent_result.error_message,
        task_id=agent_result.parent_task_id,
        created_at=_ensure_after(user_msg.created_at, utcnow()),
    )
    db.add(assistant_msg)
    db.commit()
    db.refresh(assistant_msg)

    _link_assistant_artifacts(db, current_user.id, assistant_msg, agent_result.artifacts)

    db.refresh(conv)

    return SendMessageResponse(
        conversation=ConversationResponse.model_validate(conv),
        user_message=MessageResponse.model_validate(user_msg),
        assistant_message=MessageResponse.model_validate(assistant_msg),
        task_id=agent_result.parent_task_id,
        plan_summary=agent_result.plan_summary,
        model_status=agent_result.model_status,
    )


@router.post("/{conversation_id}/messages", response_model=SendMessageResponse)
async def send_message(
    conversation_id: str,
    payload: SendMessageRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await _send_message_impl(conversation_id, payload, current_user, db)


_SSE_KEEPALIVE_INTERVAL_SECONDS = 15.0


def _sse_event(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, default=str)}\n\n"


async def _await_with_sse_keepalive(coro, interval_seconds: float | None = None):
    """Yields SSE comment keepalives while awaiting a long-running coroutine.

    Returns ``("result", value)`` as the final item or re-raises the coroutine's exception.
    Keeps browsers and dev/reverse proxies (e.g. Vite http-proxy) from dropping silent
    long-running autonomous project-generation streams as idle/network errors.
    """
    interval = (
        _SSE_KEEPALIVE_INTERVAL_SECONDS
        if interval_seconds is None
        else max(0.01, float(interval_seconds))
    )
    task = asyncio.create_task(coro)
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=interval)
            if not done:
                yield ": keepalive\n\n"
        yield ("result", task.result())
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


@router.post("/{conversation_id}/messages/stream")
async def send_message_stream(
    conversation_id: str,
    payload: SendMessageRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Optional SSE streaming chat endpoint.

    Preserves the existing non-streaming POST /{conversation_id}/messages contract untouched.
    Authenticates and verifies conversation ownership BEFORE opening the stream.
    Falls back cleanly to `ascen_agent.handle_user_request()` for workspaces, multimodal
    uploads, file generation, and full-project goals.
    """
    from app.agent.coding_classifier import classify_coding_request
    from app.agent.response_formatter import classify_response_guidance
    from app.core.exceptions import AscenException
    from app.core.logging import logger, redact_secrets
    from app.router.classifier import classify_capability, is_full_project_goal
    from app.router.model_metadata import compute_conversation_token_status
    from app.router.omni_router import omni_router
    from app.services.conversation_memory import conversation_memory_service
    from app.services.file_intent import detect_file_generation_request

    conv = _get_user_conversation(db, current_user.id, conversation_id)
    workspace_explicit = "workspace_id" in payload.model_fields_set
    attached_ws = None
    if workspace_explicit:
        if payload.workspace_id:
            attached_ws = workspace_service.get_user_workspace(
                db, current_user.id, payload.workspace_id
            )
            if attached_ws.conversation_id and attached_ws.conversation_id != conv.id:
                raise ValidationError(
                    "This project workspace is already attached to a different conversation."
                )
            if not attached_ws.conversation_id:
                attached_ws.conversation_id = conv.id
                db.commit()
                db.refresh(attached_ws)
    else:
        attached_ws = workspace_service.get_conversation_workspace(
            db, current_user.id, conv.id
        )

    attached_files: list[FileRecord] = []
    if payload.attachment_ids:
        attached_files = (
            db.query(FileRecord)
            .filter(
                FileRecord.id.in_(payload.attachment_ids),
                FileRecord.user_id == current_user.id,
            )
            .all()
        )

    clean_prompt = payload.content.strip()
    has_media = any(
        (f.mime_type or "").startswith(("image/", "audio/", "video/")) for f in attached_files
    )
    wants_file_gen = detect_file_generation_request(clean_prompt, explicit_mode=payload.mode) is not None
    wants_project = is_full_project_goal(clean_prompt)
    capability = classify_capability(clean_prompt, has_images=False)
    use_non_streaming_agent = (
        attached_ws is not None
        or bool(attached_files)
        or has_media
        or wants_file_gen
        or wants_project
        or payload.mode in ("image", "analyze")
        or capability == "image_generation"
    )

    # Non-streaming / agent-loop path inside SSE envelope: streams live agent_plan,
    # agent_tool_call, and agent_tool_result events while executing (with keepalives).
    if use_non_streaming_agent:
        async def _fallback_gen():
            yield _sse_event("start", {"conversation_id": conv.id, "mode": "agent"})
            queue: asyncio.Queue[Optional[tuple[str, dict]]] = asyncio.Queue()

            async def _on_agent_event(event_name: str, data: dict) -> None:
                await queue.put((event_name, data))

            async def _run_agent_with_events() -> SendMessageResponse:
                try:
                    return await _send_message_impl(
                        conversation_id, payload, current_user, db, on_event=_on_agent_event
                    )
                finally:
                    await queue.put(None)

            task = asyncio.create_task(_run_agent_with_events())
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(
                            queue.get(), timeout=_SSE_KEEPALIVE_INTERVAL_SECONDS
                        )
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if item is None:
                        break
                    ev_name, ev_payload = item
                    yield _sse_event(ev_name, ev_payload)
                res = await task
                yield _sse_event("done", res.model_dump(mode="json"))
            except AscenException as exc:
                yield _sse_event(
                    "error",
                    {"error": exc.message, "status": "failed", "partial_content_saved": False},
                )
            except Exception:
                yield _sse_event(
                    "error",
                    {
                        "error": "Unable to complete your request right now. Please try again.",
                        "status": "failed",
                        "partial_content_saved": False,
                    },
                )
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

        return StreamingResponse(
            _fallback_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    attachment_meta = [
        {
            "type": "file",
            "file_id": f.id,
            "name": f.original_name,
            "mime_type": f.mime_type,
            "size_bytes": f.size_bytes,
            "url": f"/api/v1/files/{f.id}/download",
        }
        for f in attached_files
    ]
    user_msg = Message(
        conversation_id=conv.id,
        role="user",
        content=clean_prompt,
        attachments=attachment_meta,
        status="completed",
        created_at=_next_message_ts(db, conv.id),
    )
    db.add(user_msg)
    if conv.title == "New Conversation":
        conv.title = _auto_title(clean_prompt)
    db.commit()
    db.refresh(user_msg)
    db.refresh(conv)

    # Create ONE assistant message row upfront to guarantee zero duplicates & stable ID
    assistant_msg = Message(
        conversation_id=conv.id,
        role="assistant",
        content="",
        artifacts=[],
        status="streaming",
        created_at=_ensure_after(user_msg.created_at, utcnow()),
    )
    db.add(assistant_msg)
    db.commit()
    db.refresh(assistant_msg)

    async def _stream_gen():
        accumulated: list[str] = []
        finalized = False
        yield _sse_event(
            "start",
            {
                "conversation": ConversationResponse.model_validate(conv).model_dump(mode="json"),
                "user_message": MessageResponse.model_validate(user_msg).model_dump(mode="json"),
                "message_id": assistant_msg.id,
                "mode": "stream",
            },
        )
        try:
            doc_files = [
                f
                for f in attached_files
                if not (f.mime_type or "").startswith(("image/", "audio/", "video/"))
            ]
            doc_context_block = (
                await ascen_agent._build_document_context(db, current_user.id, clean_prompt, doc_files)
                if doc_files
                else None
            )
            memory_bundle = None
            try:
                memory_bundle = await conversation_memory_service.build_memory_context(
                    db,
                    user_id=current_user.id,
                    conversation_id=conv.id,
                    current_prompt=clean_prompt,
                )
            except Exception:
                memory_bundle = None

            history_messages = ascen_agent._build_context_messages(
                db,
                conv,
                clean_prompt,
                doc_files,
                doc_context_override=doc_context_block,
                memory_bundle=memory_bundle,
            )
            coding_intent = classify_coding_request(clean_prompt, has_documents=bool(doc_files))
            if coding_intent.prompt_hint and history_messages and history_messages[0].role == "system":
                history_messages[0] = history_messages[0].__class__(
                    role="system",
                    content=f"{history_messages[0].content}\n\nTask guidance: {coding_intent.prompt_hint}",
                )
            domain_hint = classify_response_guidance(
                clean_prompt, has_workspace=False, has_docs=bool(doc_files), docker_available=None
            )
            if domain_hint and history_messages and history_messages[0].role == "system":
                history_messages[0] = history_messages[0].__class__(
                    role="system",
                    content=f"{history_messages[0].content}\n\n{domain_hint}",
                )

            cap = capability if capability in ("chat", "reasoning", "code") else "chat"
            max_tokens = 4096 if cap in ("code", "reasoning") else 2048
            temp = 0.15 if cap == "code" else (0.3 if cap == "reasoning" else 0.7)

            async for evt in omni_router.route_chat_stream(
                db=db,
                messages=history_messages,
                capability=cap,
                user_id=current_user.id,
                conversation_id=conv.id,
                temperature=temp,
                max_tokens=max_tokens,
            ):
                if await request.is_disconnected():
                    partial = "".join(accumulated).strip()
                    assistant_msg.content = partial
                    assistant_msg.status = "cancelled"
                    assistant_msg.error_message = "Stream stopped because the client disconnected."
                    db.commit()
                    finalized = True
                    return

                etype = evt.get("type")
                if etype == "chunk":
                    delta = str(evt.get("text") or "")
                    if delta:
                        accumulated.append(delta)
                        yield _sse_event("chunk", {"message_id": assistant_msg.id, "delta": delta})
                elif etype == "partial_error":
                    partial = "".join(accumulated).strip()
                    safe_msg = redact_secrets(
                        str(evt.get("message") or "Streaming interrupted before completion.")
                    )[:300]
                    assistant_msg.content = partial
                    assistant_msg.status = "failed"
                    assistant_msg.error_message = safe_msg
                    db.commit()
                    db.refresh(assistant_msg)
                    finalized = True
                    yield _sse_event(
                        "error",
                        {
                            "message_id": assistant_msg.id,
                            "error": safe_msg,
                            "status": "failed",
                            "partial_content_saved": bool(partial),
                            "assistant_message": MessageResponse.model_validate(assistant_msg).model_dump(mode="json"),
                        },
                    )
                    return
                elif etype == "done":
                    resp = evt["response"]
                    final_text = (resp.content or "".join(accumulated)).strip()
                    assistant_msg.content = final_text
                    assistant_msg.status = "completed"
                    assistant_msg.error_message = None
                    db.commit()
                    db.refresh(assistant_msg)
                    db.refresh(conv)
                    model_status = await compute_conversation_token_status(db, current_user.id, conv.id)
                    finalized = True
                    yield _sse_event(
                        "done",
                        {
                            "conversation": ConversationResponse.model_validate(conv).model_dump(mode="json"),
                            "user_message": MessageResponse.model_validate(user_msg).model_dump(mode="json"),
                            "assistant_message": MessageResponse.model_validate(assistant_msg).model_dump(mode="json"),
                            "task_id": None,
                            "plan_summary": [],
                            "model_status": model_status,
                        },
                    )
                    return

        except asyncio.CancelledError:
            partial = "".join(accumulated).strip()
            assistant_msg.content = partial
            assistant_msg.status = "cancelled"
            assistant_msg.error_message = "You stopped this response before it finished."
            db.commit()
            finalized = True
            raise
        except AscenException as exc:
            partial = "".join(accumulated).strip()
            safe_msg = redact_secrets(exc.message)[:300]
            assistant_msg.content = partial
            assistant_msg.status = "failed"
            assistant_msg.error_message = safe_msg
            db.commit()
            db.refresh(assistant_msg)
            finalized = True
            yield _sse_event(
                "error",
                {
                    "message_id": assistant_msg.id,
                    "error": safe_msg,
                    "status": "failed",
                    "partial_content_saved": bool(partial),
                    "assistant_message": MessageResponse.model_validate(assistant_msg).model_dump(mode="json"),
                },
            )
        except Exception as exc:
            logger.warning("Chat stream unexpected error conv=%s type=%s", conv.id[:8], type(exc).__name__)
            db.rollback()
            partial = "".join(accumulated).strip()
            safe_msg = "Unable to complete streaming response right now. Please try again."
            assistant_msg.content = partial
            assistant_msg.status = "failed"
            assistant_msg.error_message = safe_msg
            db.commit()
            db.refresh(assistant_msg)
            finalized = True
            yield _sse_event(
                "error",
                {
                    "message_id": assistant_msg.id,
                    "error": safe_msg,
                    "status": "failed",
                    "partial_content_saved": bool(partial),
                    "assistant_message": MessageResponse.model_validate(assistant_msg).model_dump(mode="json"),
                },
            )
        finally:
            if not finalized:
                partial = "".join(accumulated).strip()
                assistant_msg.content = partial
                assistant_msg.status = "cancelled"
                assistant_msg.error_message = "Streaming ended before completion."
                try:
                    db.commit()
                except Exception:
                    db.rollback()

    return StreamingResponse(
        _stream_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _get_editable_user_message(
    db: Session, conv: Conversation, message_id: str, *, require_active: bool = True
) -> Message:
    msg = (
        db.query(Message)
        .filter(Message.id == message_id, Message.conversation_id == conv.id)
        .first()
    )
    if not msg:
        raise NotFoundError("Message not found.")
    if msg.role != "user":
        raise ValidationError("Only user messages can be edited.")
    if require_active and not msg.is_active:
        raise ValidationError("Only messages in the current conversation branch can be edited.")
    return msg


async def _run_edit_non_streaming(
    db: Session,
    current_user: User,
    conv: Conversation,
    original_msg: Message,
    clean_prompt: str,
    mode: str,
) -> EditMessageResponse:
    attached_files, attached_ws, ws_explicit = _resolve_original_attachments(
        db, current_user.id, conv, original_msg
    )
    original_msg_id = original_msg.id
    new_user_msg, _ = _park_tail_and_create_edit(db, conv, original_msg, clean_prompt)

    try:
        agent_result = await ascen_agent.handle_user_request(
            db=db,
            user_id=current_user.id,
            conversation=conv,
            prompt=clean_prompt,
            attached_files=attached_files,
            mode=mode,
            workspace=attached_ws,
            use_workspace_fallback=not ws_explicit,
        )
    except Exception:
        _rollback_failed_edit(db, conv.id, original_msg_id, new_user_msg.id)
        raise

    if agent_result.status == "failed":
        _rollback_failed_edit(db, conv.id, original_msg_id, new_user_msg.id)
        raise AscenException(
            agent_result.error_message
            or "Unable to regenerate a response right now. Your original message was preserved.",
            status_code=502,
            error_code="regeneration_failed",
        )

    new_user_msg.task_id = agent_result.parent_task_id
    assistant_ts = _ensure_after(new_user_msg.created_at, utcnow())
    assistant_msg = Message(
        conversation_id=conv.id,
        role="assistant",
        content=agent_result.content if agent_result.status in ("completed", "completed_unverified") else "",
        artifacts=agent_result.artifacts,
        status=agent_result.status,
        error_message=agent_result.error_message,
        task_id=agent_result.parent_task_id,
        is_active=True,
        created_at=assistant_ts,
    )
    db.add(assistant_msg)
    db.commit()
    db.refresh(assistant_msg)

    _link_assistant_artifacts(db, current_user.id, assistant_msg, agent_result.artifacts)
    db.refresh(conv)
    db.refresh(new_user_msg)

    active = _active_messages(db, conv.id)
    serialized = _serialize_messages_with_versions(db, conv.id, active)
    serialized_by_id = {m.id: m for m in serialized}

    return EditMessageResponse(
        conversation=ConversationResponse.model_validate(conv),
        user_message=serialized_by_id.get(new_user_msg.id) or MessageResponse.model_validate(new_user_msg),
        assistant_message=serialized_by_id.get(assistant_msg.id) or MessageResponse.model_validate(assistant_msg),
        task_id=agent_result.parent_task_id,
        plan_summary=agent_result.plan_summary,
        model_status=agent_result.model_status,
        messages=serialized,
    )


@router.post(
    "/{conversation_id}/messages/{message_id}/edit",
    response_model=EditMessageResponse,
)
async def edit_message(
    conversation_id: str,
    message_id: str,
    payload: EditMessageRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = _get_user_conversation(db, current_user.id, conversation_id)
    clean_prompt = (payload.content or "").strip()
    if not clean_prompt:
        raise ValidationError("Message content cannot be empty.")

    original_msg = _get_editable_user_message(db, conv, message_id, require_active=True)

    _acquire_edit_lock(conv.id)
    try:
        return await _run_edit_non_streaming(
            db, current_user, conv, original_msg, clean_prompt, payload.mode
        )
    finally:
        _release_edit_lock(conv.id)


@router.post("/{conversation_id}/messages/{message_id}/edit/stream")
async def edit_message_stream(
    conversation_id: str,
    message_id: str,
    payload: EditMessageRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """SSE streaming endpoint for editing a user message and regenerating its response."""
    from app.agent.coding_classifier import classify_coding_request
    from app.agent.response_formatter import classify_response_guidance
    from app.core.logging import logger, redact_secrets
    from app.router.classifier import classify_capability, is_full_project_goal
    from app.router.model_metadata import compute_conversation_token_status
    from app.router.omni_router import omni_router
    from app.services.conversation_memory import conversation_memory_service
    from app.services.file_intent import detect_file_generation_request

    conv = _get_user_conversation(db, current_user.id, conversation_id)
    clean_prompt = (payload.content or "").strip()
    if not clean_prompt:
        raise ValidationError("Message content cannot be empty.")

    original_msg = _get_editable_user_message(db, conv, message_id, require_active=True)
    _acquire_edit_lock(conv.id)

    try:
        attached_files, attached_ws, _ = _resolve_original_attachments(
            db, current_user.id, conv, original_msg
        )
        has_media = any(
            (f.mime_type or "").startswith(("image/", "audio/", "video/"))
            for f in attached_files
        )
        wants_file_gen = (
            detect_file_generation_request(clean_prompt, explicit_mode=payload.mode) is not None
        )
        wants_project = is_full_project_goal(clean_prompt)
        capability = classify_capability(clean_prompt, has_images=False)
        use_non_streaming_agent = (
            attached_ws is not None
            or has_media
            or wants_file_gen
            or wants_project
            or payload.mode in ("image", "analyze")
            or capability == "image_generation"
        )
    except Exception:
        _release_edit_lock(conv.id)
        raise

    if use_non_streaming_agent:
        async def _fallback_edit_gen():
            try:
                yield _sse_event("start", {"conversation_id": conv.id, "mode": "fallback"})
                res = None
                async for item in _await_with_sse_keepalive(
                    _run_edit_non_streaming(
                        db, current_user, conv, original_msg, clean_prompt, payload.mode
                    )
                ):
                    if isinstance(item, str):
                        yield item
                    else:
                        _, res = item
                yield _sse_event("done", res.model_dump(mode="json"))
            except AscenException as exc:
                restored = _serialize_messages_with_versions(
                    db, conv.id, _active_messages(db, conv.id)
                )
                yield _sse_event(
                    "error",
                    {
                        "error": exc.message,
                        "status": "failed",
                        "partial_content_saved": False,
                        "rolled_back": True,
                        "messages": [m.model_dump(mode="json") for m in restored],
                    },
                )
            except Exception:
                restored = _serialize_messages_with_versions(
                    db, conv.id, _active_messages(db, conv.id)
                )
                yield _sse_event(
                    "error",
                    {
                        "error": "Unable to regenerate your response right now. Your original message was preserved.",
                        "status": "failed",
                        "partial_content_saved": False,
                        "rolled_back": True,
                        "messages": [m.model_dump(mode="json") for m in restored],
                    },
                )
            finally:
                _release_edit_lock(conv.id)

        return StreamingResponse(
            _fallback_edit_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    original_msg_id = original_msg.id
    try:
        new_user_msg, _ = _park_tail_and_create_edit(db, conv, original_msg, clean_prompt)
        assistant_ts = _ensure_after(new_user_msg.created_at, utcnow())
        assistant_msg = Message(
            conversation_id=conv.id,
            role="assistant",
            content="",
            artifacts=[],
            status="streaming",
            is_active=True,
            created_at=assistant_ts,
        )
        db.add(assistant_msg)
        db.commit()
        db.refresh(assistant_msg)
        initial_active = _serialize_messages_with_versions(
            db, conv.id, _active_messages(db, conv.id)
        )
        serialized_user = next(
            (m for m in initial_active if m.id == new_user_msg.id),
            MessageResponse.model_validate(new_user_msg),
        )
    except Exception:
        _release_edit_lock(conv.id)
        raise

    async def _edit_stream_gen():
        accumulated: list[str] = []
        finalized = False
        try:
            yield _sse_event(
                "start",
                {
                    "conversation": ConversationResponse.model_validate(conv).model_dump(mode="json"),
                    "user_message": serialized_user.model_dump(mode="json"),
                    "message_id": assistant_msg.id,
                    "replaced_message_id": original_msg_id,
                    "messages": [m.model_dump(mode="json") for m in initial_active],
                    "mode": "stream",
                },
            )
            doc_files = [
                f
                for f in attached_files
                if not (f.mime_type or "").startswith(("image/", "audio/", "video/"))
            ]
            doc_context_block = (
                await ascen_agent._build_document_context(
                    db, current_user.id, clean_prompt, doc_files
                )
                if doc_files
                else None
            )
            memory_bundle = None
            try:
                memory_bundle = await conversation_memory_service.build_memory_context(
                    db,
                    user_id=current_user.id,
                    conversation_id=conv.id,
                    current_prompt=clean_prompt,
                )
            except Exception:
                memory_bundle = None

            history_messages = ascen_agent._build_context_messages(
                db,
                conv,
                clean_prompt,
                doc_files,
                doc_context_override=doc_context_block,
                memory_bundle=memory_bundle,
            )
            coding_intent = classify_coding_request(
                clean_prompt, has_documents=bool(doc_files)
            )
            if (
                coding_intent.prompt_hint
                and history_messages
                and history_messages[0].role == "system"
            ):
                history_messages[0] = history_messages[0].__class__(
                    role="system",
                    content=f"{history_messages[0].content}\n\nTask guidance: {coding_intent.prompt_hint}",
                )
            domain_hint = classify_response_guidance(
                clean_prompt,
                has_workspace=False,
                has_docs=bool(doc_files),
                docker_available=None,
            )
            if domain_hint and history_messages and history_messages[0].role == "system":
                history_messages[0] = history_messages[0].__class__(
                    role="system",
                    content=f"{history_messages[0].content}\n\n{domain_hint}",
                )

            cap = capability if capability in ("chat", "reasoning", "code") else "chat"
            max_tokens = 4096 if cap in ("code", "reasoning") else 2048
            temp = 0.15 if cap == "code" else (0.3 if cap == "reasoning" else 0.7)

            async for evt in omni_router.route_chat_stream(
                db=db,
                messages=history_messages,
                capability=cap,
                user_id=current_user.id,
                conversation_id=conv.id,
                temperature=temp,
                max_tokens=max_tokens,
            ):
                if await request.is_disconnected():
                    partial = "".join(accumulated).strip()
                    if not partial:
                        _rollback_failed_edit(
                            db, conv.id, original_msg_id, new_user_msg.id, assistant_msg.id
                        )
                    else:
                        assistant_msg.content = partial
                        assistant_msg.status = "cancelled"
                        assistant_msg.error_message = (
                            "Stream stopped because the client disconnected."
                        )
                        db.commit()
                    finalized = True
                    return

                etype = evt.get("type")
                if etype == "chunk":
                    delta = str(evt.get("text") or "")
                    if delta:
                        accumulated.append(delta)
                        yield _sse_event(
                            "chunk", {"message_id": assistant_msg.id, "delta": delta}
                        )
                elif etype == "partial_error":
                    partial = "".join(accumulated).strip()
                    safe_msg = redact_secrets(
                        str(evt.get("message") or "Streaming interrupted before completion.")
                    )[:300]
                    if not partial:
                        _rollback_failed_edit(
                            db, conv.id, original_msg_id, new_user_msg.id, assistant_msg.id
                        )
                        restored = _serialize_messages_with_versions(
                            db, conv.id, _active_messages(db, conv.id)
                        )
                        finalized = True
                        yield _sse_event(
                            "error",
                            {
                                "error": safe_msg,
                                "status": "failed",
                                "partial_content_saved": False,
                                "rolled_back": True,
                                "messages": [m.model_dump(mode="json") for m in restored],
                            },
                        )
                    else:
                        assistant_msg.content = partial
                        assistant_msg.status = "failed"
                        assistant_msg.error_message = safe_msg
                        db.commit()
                        db.refresh(assistant_msg)
                        finalized = True
                        yield _sse_event(
                            "error",
                            {
                                "message_id": assistant_msg.id,
                                "error": safe_msg,
                                "status": "failed",
                                "partial_content_saved": True,
                                "rolled_back": False,
                                "assistant_message": MessageResponse.model_validate(
                                    assistant_msg
                                ).model_dump(mode="json"),
                            },
                        )
                    return
                elif etype == "done":
                    resp = evt["response"]
                    final_text = (resp.content or "".join(accumulated)).strip()
                    assistant_msg.content = final_text
                    assistant_msg.status = "completed"
                    assistant_msg.error_message = None
                    db.commit()
                    db.refresh(assistant_msg)
                    db.refresh(conv)
                    model_status = await compute_conversation_token_status(
                        db, current_user.id, conv.id
                    )
                    final_messages = _serialize_messages_with_versions(
                        db, conv.id, _active_messages(db, conv.id)
                    )
                    by_id = {m.id: m for m in final_messages}
                    finalized = True
                    yield _sse_event(
                        "done",
                        {
                            "conversation": ConversationResponse.model_validate(conv).model_dump(
                                mode="json"
                            ),
                            "user_message": (
                                by_id.get(new_user_msg.id)
                                or MessageResponse.model_validate(new_user_msg)
                            ).model_dump(mode="json"),
                            "assistant_message": (
                                by_id.get(assistant_msg.id)
                                or MessageResponse.model_validate(assistant_msg)
                            ).model_dump(mode="json"),
                            "task_id": None,
                            "plan_summary": [],
                            "model_status": model_status,
                            "messages": [m.model_dump(mode="json") for m in final_messages],
                        },
                    )
                    return

        except asyncio.CancelledError:
            partial = "".join(accumulated).strip()
            if not partial:
                _rollback_failed_edit(
                    db, conv.id, original_msg_id, new_user_msg.id, assistant_msg.id
                )
            else:
                assistant_msg.content = partial
                assistant_msg.status = "cancelled"
                assistant_msg.error_message = "You stopped this response before it finished."
                db.commit()
            finalized = True
            raise
        except AscenException as exc:
            partial = "".join(accumulated).strip()
            safe_msg = redact_secrets(exc.message)[:300]
            if not partial:
                _rollback_failed_edit(
                    db, conv.id, original_msg_id, new_user_msg.id, assistant_msg.id
                )
                restored = _serialize_messages_with_versions(
                    db, conv.id, _active_messages(db, conv.id)
                )
                finalized = True
                yield _sse_event(
                    "error",
                    {
                        "error": safe_msg,
                        "status": "failed",
                        "partial_content_saved": False,
                        "rolled_back": True,
                        "messages": [m.model_dump(mode="json") for m in restored],
                    },
                )
            else:
                assistant_msg.content = partial
                assistant_msg.status = "failed"
                assistant_msg.error_message = safe_msg
                db.commit()
                db.refresh(assistant_msg)
                finalized = True
                yield _sse_event(
                    "error",
                    {
                        "message_id": assistant_msg.id,
                        "error": safe_msg,
                        "status": "failed",
                        "partial_content_saved": True,
                        "rolled_back": False,
                        "assistant_message": MessageResponse.model_validate(
                            assistant_msg
                        ).model_dump(mode="json"),
                    },
                )
        except Exception as exc:
            logger.warning(
                "Chat edit stream unexpected error conv=%s type=%s",
                conv.id[:8],
                type(exc).__name__,
            )
            db.rollback()
            partial = "".join(accumulated).strip()
            safe_msg = "Unable to complete streaming response right now. Please try again."
            if not partial:
                _rollback_failed_edit(
                    db, conv.id, original_msg_id, new_user_msg.id, assistant_msg.id
                )
                restored = _serialize_messages_with_versions(
                    db, conv.id, _active_messages(db, conv.id)
                )
                finalized = True
                yield _sse_event(
                    "error",
                    {
                        "error": safe_msg,
                        "status": "failed",
                        "partial_content_saved": False,
                        "rolled_back": True,
                        "messages": [m.model_dump(mode="json") for m in restored],
                    },
                )
            else:
                assistant_msg.content = partial
                assistant_msg.status = "failed"
                assistant_msg.error_message = safe_msg
                db.commit()
                db.refresh(assistant_msg)
                finalized = True
                yield _sse_event(
                    "error",
                    {
                        "message_id": assistant_msg.id,
                        "error": safe_msg,
                        "status": "failed",
                        "partial_content_saved": True,
                        "rolled_back": False,
                        "assistant_message": MessageResponse.model_validate(
                            assistant_msg
                        ).model_dump(mode="json"),
                    },
                )
        finally:
            if not finalized:
                partial = "".join(accumulated).strip()
                if not partial:
                    _rollback_failed_edit(
                        db, conv.id, original_msg_id, new_user_msg.id, assistant_msg.id
                    )
                else:
                    assistant_msg.content = partial
                    assistant_msg.status = "cancelled"
                    assistant_msg.error_message = "Streaming ended before completion."
                    try:
                        db.commit()
                    except Exception:
                        db.rollback()
            _release_edit_lock(conv.id)

    return StreamingResponse(
        _edit_stream_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/{conversation_id}/messages/{message_id}/versions",
    response_model=list[MessageVersionSummary],
)
def list_message_versions(
    conversation_id: str,
    message_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = _get_user_conversation(db, current_user.id, conversation_id)
    msg = _get_editable_user_message(db, conv, message_id, require_active=False)
    if not msg.edit_group_id:
        return [
            MessageVersionSummary(
                id=msg.id,
                content=msg.content,
                attachments=msg.attachments or [],
                status=msg.status,
                is_active=msg.is_active,
                version_index=1,
                created_at=msg.created_at,
            )
        ]

    versions = (
        db.query(Message)
        .filter(
            Message.conversation_id == conv.id,
            Message.edit_group_id == msg.edit_group_id,
        )
        .order_by(Message.created_at.asc(), Message.id.asc())
        .all()
    )
    return [
        MessageVersionSummary(
            id=v.id,
            content=v.content,
            attachments=v.attachments or [],
            status=v.status,
            is_active=v.is_active,
            version_index=idx + 1,
            created_at=v.created_at,
        )
        for idx, v in enumerate(versions)
    ]


@router.post(
    "/{conversation_id}/messages/{message_id}/activate",
    response_model=ConversationDetailResponse,
)
def activate_message_version(
    conversation_id: str,
    message_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = _get_user_conversation(db, current_user.id, conversation_id)
    target = _get_editable_user_message(db, conv, message_id, require_active=False)

    _acquire_edit_lock(conv.id)
    try:
        if not target.is_active:
            if not target.edit_group_id:
                raise ValidationError("This message has no alternate versions to activate.")

            active = _active_messages(db, conv.id)
            curr_idx = next(
                (
                    i
                    for i, m in enumerate(active)
                    if m.edit_group_id == target.edit_group_id
                ),
                -1,
            )
            if curr_idx < 0:
                raise ValidationError("This message version belongs to an inactive branch.")

            curr_head = active[curr_idx]
            for m in active[curr_idx:]:
                m.is_active = False
                m.parked_under_version_id = curr_head.id

            to_restore = (
                db.query(Message)
                .filter(
                    Message.conversation_id == conv.id,
                    Message.parked_under_version_id == target.id,
                )
                .all()
            )
            for m in to_restore:
                m.is_active = True
                m.parked_under_version_id = None
            if not target.is_active:
                target.is_active = True
                target.parked_under_version_id = None

            db.commit()
            db.refresh(conv)

        active_after = _active_messages(db, conv.id)
        return ConversationDetailResponse(
            id=conv.id,
            title=conv.title,
            created_at=conv.created_at,
            updated_at=conv.updated_at,
            messages=_serialize_messages_with_versions(db, conv.id, active_after),
        )
    finally:
        _release_edit_lock(conv.id)
