from typing import Optional
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.database.models import User
from app.database.session import get_db
from app.schemas.workspace import (
    WorkspaceChatCreateRequest,
    WorkspaceChatSummaryResponse,
    WorkspaceChatUpdateRequest,
    WorkspaceDetailResponse,
)
from app.security.dependencies import get_current_user
from app.services.workspace_service import workspace_service

router = APIRouter()


@router.get("/{workspace_id}/chats", response_model=list[WorkspaceChatSummaryResponse])
def list_workspace_chats(
    workspace_id: str,
    q: Optional[str] = Query(default=None, max_length=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    chats = workspace_service.list_workspace_chats(db, ws, query=q)
    return [WorkspaceChatSummaryResponse(**workspace_service.serialize_chat_summary(c)) for c in chats]


@router.post("/{workspace_id}/chats", response_model=WorkspaceDetailResponse, status_code=status.HTTP_201_CREATED)
def create_workspace_chat(
    workspace_id: str,
    payload: Optional[WorkspaceChatCreateRequest] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    workspace_service.create_workspace_chat(db, ws, title=payload.title if payload else None)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.post("/{workspace_id}/chats/{chat_id}/activate", response_model=WorkspaceDetailResponse)
def activate_workspace_chat(
    workspace_id: str,
    chat_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    workspace_service.activate_workspace_chat(db, ws, chat_id)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.patch("/{workspace_id}/chats/{chat_id}", response_model=WorkspaceChatSummaryResponse)
def rename_workspace_chat(
    workspace_id: str,
    chat_id: str,
    payload: WorkspaceChatUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    chat = workspace_service.rename_workspace_chat(db, ws, chat_id, payload.title)
    return WorkspaceChatSummaryResponse(**workspace_service.serialize_chat_summary(chat))


@router.delete("/{workspace_id}/chats/{chat_id}", response_model=WorkspaceDetailResponse)
def delete_workspace_chat(
    workspace_id: str,
    chat_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    workspace_service.delete_workspace_chat(db, ws, chat_id)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))


@router.post("/{workspace_id}/chat/clear", response_model=WorkspaceDetailResponse)
def clear_workspace_chat(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    workspace_service.create_workspace_chat(db, ws)
    return WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws))
