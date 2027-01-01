from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field


class ConversationCreateRequest(BaseModel):
    title: Optional[str] = Field(default="New Conversation", max_length=200)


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
    edit_group_id: Optional[str] = None
    version_index: int = 1
    version_count: int = 1
    version_ids: list[str] = Field(default_factory=list)
    created_at: datetime


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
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
    allow_network: bool = Field(default=False)


class EditMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    mode: str = Field(default="auto")  # auto | image | analyze | plan
    allow_network: bool = Field(default=False)


class SendMessageResponse(BaseModel):
    conversation: ConversationResponse
    user_message: MessageResponse
    assistant_message: MessageResponse
    task_id: Optional[str] = None
    plan_summary: list[dict[str, Any]] = Field(default_factory=list)
    model_status: Optional[dict[str, Any]] = None


class EditMessageResponse(SendMessageResponse):
    messages: list[MessageResponse] = Field(default_factory=list)


class MessageVersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    content: str
    attachments: list[Any]
    status: str
    is_active: bool
    version_index: int
    created_at: datetime
