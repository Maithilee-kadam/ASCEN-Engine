"""API routes for user-scoped external MCP (Model Context Protocol) servers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AscenException, NotFoundError, ValidationError
from app.database.models import McpServer, User
from app.database.session import get_db
from app.security.dependencies import get_current_user
from app.services.mcp_client import (
    encrypt_kv_map,
    mcp_client_service,
    slugify_server_name,
    validate_mcp_url,
    validate_stdio_config,
)

router = APIRouter(prefix="/mcp", tags=["MCP Servers"])


class McpServerCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    slug: Optional[str] = Field(default=None, max_length=32)
    transport: Literal["http", "stdio"] = "http"
    url: Optional[str] = Field(default=None, max_length=500)
    command: Optional[str] = Field(default=None, max_length=120)
    args: list[str] = Field(default_factory=list, max_length=20)
    cwd: Optional[str] = Field(default=None, max_length=400)
    headers: Optional[dict[str, str]] = None
    env: Optional[dict[str, str]] = None
    auto_sync: bool = True


class McpServerUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    url: Optional[str] = Field(default=None, max_length=500)
    command: Optional[str] = Field(default=None, max_length=120)
    args: Optional[list[str]] = Field(default=None, max_length=20)
    cwd: Optional[str] = Field(default=None, max_length=400)
    headers: Optional[dict[str, str]] = None
    env: Optional[dict[str, str]] = None
    is_enabled: Optional[bool] = None


class McpServerResponse(BaseModel):
    id: str
    name: str
    slug: str
    transport: str
    url: Optional[str] = None
    command: Optional[str] = None
    args: list[str] = Field(default_factory=list)
    cwd: Optional[str] = None
    has_auth: bool = False
    auth_mask: Optional[str] = None
    is_enabled: bool = True
    tool_count: int = 0
    tools: list[dict[str, Any]] = Field(default_factory=list)
    last_status: str
    last_error: Optional[str] = None
    last_synced_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


def _serialize(srv: McpServer) -> McpServerResponse:
    tools = list(srv.tools_json or [])
    return McpServerResponse(
        id=srv.id,
        name=srv.name,
        slug=srv.slug,
        transport=srv.transport,
        url=srv.url,
        command=srv.command,
        args=list(srv.args_json or []),
        cwd=srv.cwd,
        has_auth=bool(srv.has_auth),
        auth_mask=srv.auth_mask,
        is_enabled=bool(srv.is_enabled),
        tool_count=len(tools),
        tools=tools,
        last_status=srv.last_status,
        last_error=srv.last_error,
        last_synced_at=srv.last_synced_at,
        created_at=srv.created_at,
        updated_at=srv.updated_at,
    )


def _get_user_server(db: Session, user_id: str, server_id: str) -> McpServer:
    srv = (
        db.query(McpServer)
        .filter(McpServer.id == server_id, McpServer.user_id == user_id)
        .first()
    )
    if not srv:
        raise NotFoundError("MCP server not found.")
    return srv


@router.get("/servers")
def list_mcp_servers(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cfg = get_settings()
    rows = (
        db.query(McpServer)
        .filter(McpServer.user_id == current_user.id)
        .order_by(McpServer.created_at.desc())
        .all()
    )
    return {
        "servers": [_serialize(r).model_dump(mode="json") for r in rows],
        "stdio_enabled": bool(cfg.MCP_ALLOW_STDIO),
        "max_servers": int(cfg.MCP_MAX_SERVERS_PER_USER),
    }


@router.get("/tools")
def list_active_mcp_tools(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    defs, bindings = mcp_client_service.list_enabled_tool_bindings(db, current_user.id)
    return {
        "tools": [
            {
                "name": td.name,
                "original_name": bindings[td.name][1],
                "server_id": bindings[td.name][0].id,
                "server_name": bindings[td.name][0].name,
                "description": td.description,
                "parameters": td.parameters,
            }
            for td in defs
        ]
    }


@router.post("/servers", response_model=McpServerResponse, status_code=status.HTTP_201_CREATED)
async def create_mcp_server(
    payload: McpServerCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cfg = get_settings()
    count = db.query(McpServer).filter(McpServer.user_id == current_user.id).count()
    if count >= int(cfg.MCP_MAX_SERVERS_PER_USER):
        raise ValidationError(
            f"Maximum of {cfg.MCP_MAX_SERVERS_PER_USER} MCP servers reached. Remove one before adding another."
        )

    base_slug = slugify_server_name(payload.slug or payload.name)
    existing_slugs = {
        r.slug
        for r in db.query(McpServer.slug).filter(McpServer.user_id == current_user.id).all()
    }
    slug = base_slug
    idx = 2
    while slug in existing_slugs:
        suffix = f"_{idx}"
        slug = f"{base_slug[: max(1, 24 - len(suffix))]}{suffix}"
        idx += 1

    url_val: Optional[str] = None
    cmd_val: Optional[str] = None
    args_val: list[str] = []
    cwd_val: Optional[str] = None
    enc_headers: Optional[str] = None
    enc_env: Optional[str] = None
    has_auth = False
    auth_mask: Optional[str] = None

    if payload.transport == "http":
        url_val = validate_mcp_url(payload.url or "")
        enc_headers, has_auth, auth_mask = encrypt_kv_map(payload.headers)
    else:
        cmd_val, args_val, cwd_val = validate_stdio_config(
            payload.command or "", payload.args, payload.cwd
        )
        enc_env, has_auth, auth_mask = encrypt_kv_map(payload.env)

    srv = McpServer(
        user_id=current_user.id,
        name=payload.name.strip(),
        slug=slug,
        transport=payload.transport,
        url=url_val,
        command=cmd_val,
        args_json=args_val,
        cwd=cwd_val,
        encrypted_headers=enc_headers,
        encrypted_env=enc_env,
        has_auth=has_auth,
        auth_mask=auth_mask,
        is_enabled=True,
        tools_json=[],
        last_status="pending",
    )
    db.add(srv)
    db.commit()
    db.refresh(srv)

    if payload.auto_sync:
        try:
            srv = await mcp_client_service.sync_server(db, srv)
        except AscenException:
            # Keep the saved record with last_status='error' so the user can inspect & retry
            db.refresh(srv)

    return _serialize(srv)


@router.patch("/servers/{server_id}", response_model=McpServerResponse)
def update_mcp_server(
    server_id: str,
    payload: McpServerUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    srv = _get_user_server(db, current_user.id, server_id)
    if payload.name is not None:
        srv.name = payload.name.strip()
    if srv.transport == "http":
        if payload.url is not None:
            srv.url = validate_mcp_url(payload.url)
        if payload.headers is not None:
            enc, has_a, mask = encrypt_kv_map(payload.headers)
            srv.encrypted_headers = enc
            srv.has_auth = has_a
            srv.auth_mask = mask
    else:
        if payload.command is not None or payload.args is not None or payload.cwd is not None:
            cmd, args, cwd = validate_stdio_config(
                payload.command if payload.command is not None else (srv.command or ""),
                payload.args if payload.args is not None else list(srv.args_json or []),
                payload.cwd if payload.cwd is not None else srv.cwd,
            )
            srv.command = cmd
            srv.args_json = args
            srv.cwd = cwd
        if payload.env is not None:
            enc, has_a, mask = encrypt_kv_map(payload.env)
            srv.encrypted_env = enc
            srv.has_auth = has_a
            srv.auth_mask = mask

    if payload.is_enabled is not None:
        srv.is_enabled = bool(payload.is_enabled)
        if not srv.is_enabled:
            srv.last_status = "disabled"
        elif srv.tools_json:
            srv.last_status = "connected"
        else:
            srv.last_status = "pending"

    db.commit()
    db.refresh(srv)
    return _serialize(srv)


@router.post("/servers/{server_id}/sync", response_model=McpServerResponse)
async def sync_mcp_server(
    server_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    srv = _get_user_server(db, current_user.id, server_id)
    srv = await mcp_client_service.sync_server(db, srv)
    return _serialize(srv)


@router.delete("/servers/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_mcp_server(
    server_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    srv = _get_user_server(db, current_user.id, server_id)
    db.delete(srv)
    db.commit()
    return None
