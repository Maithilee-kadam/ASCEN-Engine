from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session
from app.agent.orchestrator import ascen_agent
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import Conversation, FileRecord, Message, Project, Task, User
from app.services.file_generation_service import file_generation_service
from app.services.workspace_service import workspace_service
from app.database.session import get_db
from app.schemas.chat import (
    ConversationCreateRequest,
    ConversationDetailResponse,
    ConversationResponse,
    ConversationUpdateRequest,
    MessageResponse,
    SendMessageRequest,
    SendMessageResponse,
)
from app.security.dependencies import get_current_user

router = APIRouter(prefix="/conversations", tags=["Chat"])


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
    project_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(Conversation).filter(Conversation.user_id == current_user.id)
    if project_id:
        q = q.filter(Conversation.project_id == project_id)
    return q.order_by(Conversation.updated_at.desc()).all()


@router.post("", response_model=ConversationResponse, status_code=status.HTTP_201_CREATED)
def create_conversation(
    payload: ConversationCreateRequest,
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
    conv = Conversation(
        user_id=current_user.id,
        project_id=payload.project_id,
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
    return _get_user_conversation(db, current_user.id, conversation_id)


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


@router.post("/{conversation_id}/messages", response_model=SendMessageResponse)
async def send_message(
    conversation_id: str,
    payload: SendMessageRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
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
    )

    user_msg.task_id = agent_result.parent_task_id

    assistant_msg = Message(
        conversation_id=conv.id,
        role="assistant",
        content=agent_result.content if agent_result.status == "completed" else "",
        artifacts=agent_result.artifacts,
        status=agent_result.status,
        error_message=agent_result.error_message,
        task_id=agent_result.parent_task_id,
    )
    db.add(assistant_msg)
    db.commit()
    db.refresh(assistant_msg)

    # Link any generated files directly to the persisted assistant message
    gen_file_ids = [
        str(art["file_id"])
        for art in (agent_result.artifacts or [])
        if isinstance(art, dict)
        and art.get("file_id")
        and art.get("type") in ("generated_file", "project_bundle", "file", "image")
    ]
    if gen_file_ids:
        file_generation_service.link_files_to_message(
            db,
            user_id=current_user.id,
            message_id=assistant_msg.id,
            file_ids=gen_file_ids,
        )

    db.refresh(conv)

    return SendMessageResponse(
        conversation=ConversationResponse.model_validate(conv),
        user_message=MessageResponse.model_validate(user_msg),
        assistant_message=MessageResponse.model_validate(assistant_msg),
        task_id=agent_result.parent_task_id,
        plan_summary=agent_result.plan_summary,
        model_status=agent_result.model_status,
    )
