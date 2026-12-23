from typing import Any, Optional
from pydantic import BaseModel, Field


class AgentGoalRequest(BaseModel):
    goal: str = Field(min_length=4, max_length=10000)
    project_id: Optional[str] = None
    conversation_id: Optional[str] = None
    generate_assets: bool = True
    dry_run: bool = False


class AgentGoalFileArtifact(BaseModel):
    file_id: str
    name: str
    mime_type: str
    size_bytes: int
    url: str


class AgentGoalStepSummary(BaseModel):
    task_id: str
    key: str
    title: str
    task_type: str
    tool: Optional[str] = None
    status: str
    depends_on: list[str] = Field(default_factory=list)
    requires_approval: bool = False
    approved: bool = True
    error_message: Optional[str] = None
    checkpoint: dict[str, Any] = Field(default_factory=dict)


class AgentGoalResponse(BaseModel):
    goal_task_id: str
    goal: str
    status: str
    summary: str
    steps: list[AgentGoalStepSummary] = Field(default_factory=list)
    files: list[AgentGoalFileArtifact] = Field(default_factory=list)
    verification: Optional[dict[str, Any]] = None
    html_preview: Optional[str] = None
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    requires_approval_steps: list[str] = Field(default_factory=list)
