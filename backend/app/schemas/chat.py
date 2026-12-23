from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field


class ConversationCreateRequest(BaseModel):
    title: Optional[str] = Field(default="New Conversation", max_length=200)
    project_id: Optional[str] = None


class ConversationUpdateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class MessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    conversation_id: str
    role: str
    content: str
    attachments: list[Any]
    artifacts: list[Any]
    status: str
    error_message: Optional[str] = None
    task_id: Optional[str] = None
    created_at: datetime


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    project_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class ConversationDetailResponse(ConversationResponse):
    messages: list[MessageResponse] = []


class SendMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=10)
    workspace_id: Optional[str] = Field(default=None, max_length=64)
    include_workspace_attachment: bool = Field(default=True)
    mode: str = Field(default="auto")  # auto | image | analyze | plan


class SendMessageResponse(BaseModel):
    conversation: ConversationResponse
    user_message: MessageResponse
    assistant_message: MessageResponse
    task_id: Optional[str] = None
    plan_summary: list[dict[str, Any]] = Field(default_factory=list)
    model_status: Optional[dict[str, Any]] = None
