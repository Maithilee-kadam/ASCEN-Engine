from datetime import datetime
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class WorkspaceSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str = ""
    conversation_id: Optional[str] = None
    file_count: int = 0
    excluded_count: int = 0
    has_staged_changes: bool = False
    architecture: str = "general"
    languages: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class WorkspaceDetailResponse(BaseModel):
    id: str
    name: str
    description: str = ""
    conversation_id: Optional[str] = None
    active_chat_id: Optional[str] = None
    profile: dict[str, Any] = Field(default_factory=dict)
    files: list[dict[str, Any]] = Field(default_factory=list)
    excluded_files: list[dict[str, Any]] = Field(default_factory=list)
    staged_changes: Optional[dict[str, Any]] = None
    last_verification: Optional[dict[str, Any]] = None
    conversation_history: list[dict[str, Any]] = Field(default_factory=list)
    versions: list[dict[str, Any]] = Field(default_factory=list)
    can_undo: bool = False
    diff_stats: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class WorkspaceChatSummaryResponse(BaseModel):
    id: str
    workspace_id: str
    title: str
    message_count: int = 0
    has_staged_changes: bool = False
    last_task_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class WorkspaceChatCreateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)


class WorkspaceChatUpdateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class WorkspaceFileResponse(BaseModel):
    path: str
    content: str
    language: str
    size_bytes: int
    file_hash: Optional[str] = None
    staged_action: Optional[str] = None
    staged_content: Optional[str] = None
    diff: Optional[str] = None


class WorkspaceFileWriteRequest(BaseModel):
    path: str = Field(min_length=1, max_length=512)
    content: str = Field(max_length=1_500_000)
    summary: str = Field(default="Manual edit", max_length=255)
    expected_hash: Optional[str] = Field(default=None, max_length=64)


class WorkspaceFileRenameRequest(BaseModel):
    old_path: str = Field(min_length=1, max_length=512)
    new_path: str = Field(min_length=1, max_length=512)


class WorkspaceFileDeleteRequest(BaseModel):
    path: str = Field(min_length=1, max_length=512)
    confirmed: bool = False


class WorkspaceEditRequest(BaseModel):
    instruction: str = Field(min_length=3, max_length=8000)
    active_file: Optional[str] = Field(default=None, max_length=512)
    attached_paths: list[str] = Field(default_factory=list, max_length=15)
    attachment_ids: list[str] = Field(default_factory=list, max_length=5)
    chat_id: Optional[str] = Field(default=None, max_length=36)


class WorkspaceApplyRequest(BaseModel):
    approved_deletions: list[str] = Field(default_factory=list)
    run_verification: bool = True


class WorkspaceVerifyRequest(BaseModel):
    allow_network: bool = False
    approved: bool = False
    approval_id: Optional[str] = Field(default=None, max_length=64)
    request_hash: Optional[str] = Field(default=None, max_length=64)


class RuntimePullRequest(BaseModel):
    image: str = Field(min_length=3, max_length=120)
    approved: bool = False
    approval_id: Optional[str] = Field(default=None, max_length=64)
    request_hash: Optional[str] = Field(default=None, max_length=64)


class ServiceStartRequest(BaseModel):
    service_name: str = Field(default="app", min_length=1, max_length=49)
    subdir: str = Field(default=".", max_length=160)
    runtime: str = Field(default="node", max_length=32)
    command: str = Field(min_length=1, max_length=2000)
    container_port: Optional[int] = Field(default=None, ge=1, le=65535)
    allow_inter_service_network: bool = False
    allow_outbound_network: bool = False
    allow_loopback_preview: bool = False
    extra_env: dict[str, str] = Field(default_factory=dict)
    approved: bool = False
    approval_service_id: Optional[str] = Field(default=None, max_length=64)
    command_hash: Optional[str] = Field(default=None, max_length=64)


class WorkspaceActionResponse(BaseModel):
    status: Literal["staged", "applied", "rejected", "undone", "verified", "failed"]
    message: str
    workspace: WorkspaceDetailResponse
    verification: Optional[dict[str, Any]] = None
    task_id: Optional[str] = None
    analyzed_files: list[str] = Field(default_factory=list)


class WorkspaceApplyFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=512)
    approved_deletion: bool = False
    run_verification: bool = True
    expected_base_hash: Optional[str] = Field(default=None, max_length=64)


class WorkspaceRejectFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=512)


class WorkspaceTerminalRunRequest(BaseModel):
    command: str = Field(min_length=1, max_length=2000)
    runtime: str = Field(default="python", max_length=32)
    timeout_seconds: Optional[int] = Field(default=None, ge=5, le=180)
    allow_network: bool = False
    approved: bool = False
    approval_execution_id: Optional[str] = Field(default=None, max_length=64)
    command_hash: Optional[str] = Field(default=None, max_length=64)
    task_id: Optional[str] = None


class WorkspaceAiActionRequest(BaseModel):
    action: Literal["explain", "generate", "refactor", "fix", "document", "improve", "explain_error"]
    path: Optional[str] = Field(default=None, max_length=512)
    selected_code: Optional[str] = Field(default=None, max_length=20000)
    error_output: Optional[str] = Field(default=None, max_length=20000)
    extra_instruction: Optional[str] = Field(default=None, max_length=2000)
