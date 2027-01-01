import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from app.agent.agent_loop import ChatAgentLoop
from app.core.exceptions import ValidationError
from app.database.models import Conversation, McpServer, User
from app.integrations.base import ChatMessage, ProviderChatResponse, ToolCall
from app.services.mcp_client import (
    mcp_client_service,
    sanitize_exposed_tool_name,
    validate_mcp_url,
    validate_stdio_config,
)
from tests.conftest import register_and_login


def test_mcp_url_and_stdio_security_guards():
    assert validate_mcp_url("https://example.com/mcp") == "https://example.com/mcp"

    for bad_url in (
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        "ftp://example.com/mcp",
        "",
    ):
        with pytest.raises(ValidationError):
            validate_mcp_url(bad_url)

    # Stdio disabled by default (hermetic against local backend/.env)
    with patch("app.services.mcp_client.get_settings") as mock_cfg:
        mock_cfg.return_value.MCP_ALLOW_STDIO = False
        with pytest.raises(ValidationError):
            validate_stdio_config("npx", ["shadcn@latest", "mcp"])

    # Disallowed command blocked even if MCP_ALLOW_STDIO=true
    with patch("app.services.mcp_client.get_settings") as mock_cfg:
        mock_cfg.return_value.MCP_ALLOW_STDIO = True
        with pytest.raises(ValidationError):
            validate_stdio_config("powershell", ["-c", "echo hi"])
        cmd, args, cwd = validate_stdio_config("npx", ["shadcn@latest", "mcp"])
        assert cmd == "npx"
        assert args == ["shadcn@latest", "mcp"]
        assert cwd is None


def test_sanitize_exposed_tool_name_bounds_and_chars():
    short = sanitize_exposed_tool_name("react-bits", "get_component.info")
    assert short == "mcp__react-bits__get_component_info"
    assert len(short) <= 64

    long_name = sanitize_exposed_tool_name("very_long_server_slug_here", "x" * 100)
    assert len(long_name) <= 64
    assert long_name.startswith("mcp__")


def test_mcp_crud_encryption_sync_and_cross_user_isolation(client, db_session):
    alice_h, _ = register_and_login(client, "mcp_alice@example.com", "Alice")
    bob_h, _ = register_and_login(client, "mcp_bob@example.com", "Bob")

    async def fake_rpc(server, method, params=None):
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "search_components",
                        "description": "Search UI components in registry",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                            "required": ["query"],
                        },
                    }
                ]
            }
        raise AssertionError(f"Unexpected RPC {method}")

    with patch.object(mcp_client_service, "_rpc", side_effect=fake_rpc):
        create_res = client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "React Bits",
                "slug": "reactbits",
                "transport": "http",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer super-secret-mcp-token-12345"},
                "auto_sync": True,
            },
            headers=alice_h,
        )
    assert create_res.status_code == 201, create_res.text
    srv = create_res.json()
    assert srv["last_status"] == "connected"
    assert srv["tool_count"] == 1
    assert srv["has_auth"] is True
    assert "super-secret-mcp-token-12345" not in create_res.text
    assert srv["tools"][0]["exposed_name"] == "mcp__reactbits__search_components"

    # Stored encrypted in SQLite
    row = db_session.query(McpServer).filter(McpServer.id == srv["id"]).first()
    assert row is not None and row.encrypted_headers
    assert "super-secret-mcp-token-12345" not in row.encrypted_headers

    # Active tools endpoint returns the synced tool for Alice, NOT Bob
    alice_tools = client.get("/api/v1/mcp/tools", headers=alice_h).json()["tools"]
    bob_tools = client.get("/api/v1/mcp/tools", headers=bob_h).json()["tools"]
    assert len(alice_tools) == 1
    assert bob_tools == []

    # Cross-user isolation
    assert client.patch(f"/api/v1/mcp/servers/{srv['id']}", json={"is_enabled": False}, headers=bob_h).status_code == 404
    assert client.post(f"/api/v1/mcp/servers/{srv['id']}/sync", headers=bob_h).status_code == 404
    assert client.delete(f"/api/v1/mcp/servers/{srv['id']}", headers=bob_h).status_code == 404

    # Disable removes tool from active list
    dis = client.patch(f"/api/v1/mcp/servers/{srv['id']}", json={"is_enabled": False}, headers=alice_h)
    assert dis.status_code == 200 and dis.json()["last_status"] == "disabled"
    assert client.get("/api/v1/mcp/tools", headers=alice_h).json()["tools"] == []

    # Delete succeeds
    assert client.delete(f"/api/v1/mcp/servers/{srv['id']}", headers=alice_h).status_code == 204


def test_chat_agent_loop_invokes_connected_mcp_tool(client, db_session):
    headers, _ = register_and_login(client, "mcp_agent@example.com", "MCP Agent")
    user = db_session.query(User).filter(User.email == "mcp_agent@example.com").first()
    conv = Conversation(user_id=user.id, title="MCP Chat Test")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)

    async def fake_rpc(server, method, params=None):
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "list_backgrounds",
                        "description": "List available animated backgrounds",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
        if method == "tools/call":
            assert params["name"] == "list_backgrounds"
            return {"content": [{"type": "text", "text": "Dither, Aurora, Silk"}]}
        raise AssertionError(method)

    with patch.object(mcp_client_service, "_rpc", side_effect=fake_rpc):
        res = client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "React Bits",
                "slug": "reactbits",
                "transport": "http",
                "url": "https://example.com/mcp",
                "auto_sync": True,
            },
            headers=headers,
        )
        assert res.status_code == 201

    turn = 0

    async def fake_route_with_tools(db, messages, tools, **kwargs):
        nonlocal turn
        turn += 1
        tool_names = {t.name for t in tools}
        assert "mcp__reactbits__list_backgrounds" in tool_names
        if turn == 1:
            return ProviderChatResponse(
                content="",
                provider="gemini",
                model_id="gemini-test",
                tool_calls=[
                    ToolCall(
                        id="m1",
                        name="mcp__reactbits__list_backgrounds",
                        arguments={},
                    )
                ],
                tokens_in=30,
                tokens_out=10,
                total_tokens=40,
            )
        tool_out = messages[-1].tool_results[0].content
        assert "Aurora" in tool_out["content"]
        return ProviderChatResponse(
            content="Available backgrounds: Dither, Aurora, Silk.",
            provider="gemini",
            model_id="gemini-test",
            tokens_in=50,
            tokens_out=10,
            total_tokens=60,
        )

    loop = ChatAgentLoop()
    loop.router.route_with_tools = fake_route_with_tools  # type: ignore[method-assign]

    with patch.object(mcp_client_service, "_rpc", side_effect=fake_rpc):
        result = asyncio.run(
            loop.run(
                db_session,
                user_id=user.id,
                conversation=conv,
                prompt="List React Bits backgrounds",
                history_messages=[ChatMessage(role="user", content="List React Bits backgrounds")],
            )
        )

    assert result.status == "completed"
    assert "Aurora" in result.content
    assert result.agent_trace["tool_calls"][0]["tool"] == "mcp__reactbits__list_backgrounds"
    assert "reactbits:list_backgrounds" in result.agent_trace["tool_calls"][0]["summary"]
