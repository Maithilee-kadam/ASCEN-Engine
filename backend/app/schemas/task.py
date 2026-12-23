from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field


class TaskCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)
    task_type: str = Field(default="general", max_length=48)
    priority: int = Field(default=2, ge=1, le=3)
    project_id: Optional[str] = None
    dependencies: list[str] = Field(default_factory=list)
    requires_approval: bool = False
    auto_run: bool = False


class TaskHistoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    event_type: str
    status: str
    message: str
    attempt: int
    latency_ms: Optional[int] = None
    created_at: datetime


class TaskResponse(BaseModel):
    """Public task view (intentionally omits internal provider/model identifiers)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: Optional[str] = None
    conversation_id: Optional[str] = None
    parent_task_id: Optional[str] = None
    title: str
    description: str
    task_type: str
    priority: int
    status: str
    progress: int
    dependencies: list[str]
    result_text: Optional[str] = None
    result_data: dict[str, Any]
    error_message: Optional[str] = None
    requires_approval: bool
    approved: bool
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    updated_at: datetime


class TaskDetailResponse(TaskResponse):
    history: list[TaskHistoryResponse] = []
    subtasks: list[TaskResponse] = []
