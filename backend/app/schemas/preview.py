"""Pydantic schemas for Phase 3: Universal Project Preview."""

from typing import Optional
from pydantic import BaseModel, Field


class PreviewInfo(BaseModel):
    service_id: str
    workspace_id: str
    service_name: str
    app_root: str = "."
    project_type: str = "unknown"
    runtime: str
    framework: Optional[str] = None
    status: str
    health_status: str = "unknown"
    verified: bool = False
    preview_url: Optional[str] = None
    direct_url: Optional[str] = None
    container_port: Optional[int] = None
    host_port: Optional[int] = None
    http_status: Optional[int] = None
    last_health_check_at: Optional[str] = None
    error_message: Optional[str] = None
    command: Optional[str] = None
    command_hash: Optional[str] = None
    allow_inter_service_network: bool = False
    allow_outbound_network: bool = False
    allow_loopback_preview: bool = False
    extra_env: dict[str, str] = Field(default_factory=dict)


class PreviewListResponse(BaseModel):
    workspace_id: str
    previews: list[PreviewInfo] = Field(default_factory=list)
    non_previewable_services: list[str] = Field(default_factory=list)
