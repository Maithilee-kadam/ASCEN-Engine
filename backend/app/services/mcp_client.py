"""Secure zero-dependency MCP (Model Context Protocol) client service for ASCEN Engine.

Supports:
- Streamable HTTP JSON-RPC 2.0 transport (`application/json` and `text/event-stream` responses,
  with `Mcp-Session-Id` propagation and strict SSRF validation).
- Optional local `stdio` transport (explicitly gated behind `MCP_ALLOW_STDIO=true` in config,
  restricted to an executable allowlist, never using `shell=True`, minimal env).

All auth headers and stdio env secrets are encrypted at rest via `app.security.api_keys`
and strictly scoped per user.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AscenException, ValidationError
from app.core.logging import logger, redact_secrets
from app.database.models import McpServer
from app.integrations.base import ToolDefinition
from app.security.api_keys import decrypt_secret, encrypt_secret, mask_secret

MCP_PROTOCOL_VERSION = "2025-03-26"
_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_TOOL_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_ALLOWED_STDIO_COMMANDS = frozenset({"npx", "npx.cmd", "node", "python", "python3", "uvx"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_FORBIDDEN_ENV_PREFIXES = ("JWT_", "OPENROUTER_", "GEMINI_", "HUGGINGFACE_", "COHERE_", "CLOUDFLARE_", "POLLINATIONS_")


def slugify_server_name(raw: str) -> str:
    cleaned = _SLUG_RE.sub("_", (raw or "").strip().lower()).strip("_")
    return (cleaned[:24] or "mcp").strip("_") or "mcp"


def sanitize_exposed_tool_name(server_slug: str, tool_name: str) -> str:
    """Produces a provider-safe function name (`^[a-zA-Z0-9_-]{1,64}$`) for Gemini/OpenAI."""
    slug = _TOOL_SAFE_RE.sub("_", (server_slug or "mcp").strip().lower()).strip("_-")[:16] or "mcp"
    tname = _TOOL_SAFE_RE.sub("_", (tool_name or "tool").strip()).strip("_-") or "tool"
    full = f"mcp__{slug}__{tname}"
    if len(full) <= 64:
        return full
    digest = hashlib.sha256(f"{server_slug}:{tool_name}".encode("utf-8")).hexdigest()[:6]
    keep = max(4, 64 - len(f"mcp__{slug}__") - 7)
    return f"mcp__{slug}__{tname[:keep]}_{digest}"


def validate_mcp_url(raw_url: str) -> str:
    """Validates remote MCP URL and blocks SSRF targets (cloud metadata, private LAN, non-http)."""
    url = (raw_url or "").strip()
    if not url:
        raise ValidationError("MCP server URL is required for HTTP transport.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValidationError("MCP server URL must start with http:// or https://.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValidationError("MCP server URL must include a valid hostname.")

    cfg = get_settings()
    if host in _LOOPBACK_HOSTS:
        if not cfg.MCP_ALLOW_LOCALHOST_HTTP:
            raise ValidationError("Localhost MCP HTTP URLs are disabled by server policy.")
        return url

    # Resolve IP literals or DNS hostnames to block private/link-local/metadata ranges
    try:
        ip_obj = ipaddress.ip_address(host)
        ips = [ip_obj]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
            ips = [ipaddress.ip_address(info[4][0]) for info in infos if info and info[4]]
        except Exception:
            # Allow unresolved hostnames to fail gracefully during sync rather than leaking DNS info
            ips = []

    for ip in ips:
        if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValidationError("MCP URL points to a blocked internal/metadata network address.")
        if ip.is_loopback and not cfg.MCP_ALLOW_LOCALHOST_HTTP:
            raise ValidationError("MCP URL points to loopback, which is disabled by server policy.")
        if ip.is_private and not (ip.is_loopback and cfg.MCP_ALLOW_LOCALHOST_HTTP):
            raise ValidationError("MCP URL cannot target private network addresses.")
    return url


def validate_stdio_config(command: str, args: list[str], cwd: Optional[str] = None) -> tuple[str, list[str], Optional[str]]:
    cfg = get_settings()
    if not cfg.MCP_ALLOW_STDIO:
        raise ValidationError(
            "Local stdio MCP servers are disabled for security. "
            "Use an HTTP MCP URL or set MCP_ALLOW_STDIO=true in backend/.env for local development."
        )
    cmd = (command or "").strip()
    base_cmd = Path(cmd).name.lower()
    if not cmd or base_cmd not in _ALLOWED_STDIO_COMMANDS:
        allowed = ", ".join(sorted(c for c in _ALLOWED_STDIO_COMMANDS if not c.endswith(".cmd")))
        raise ValidationError(f"Unsupported stdio command '{cmd}'. Allowed commands: {allowed}.")
    clean_args = [str(a) for a in (args or []) if str(a).strip()][:20]
    clean_cwd: Optional[str] = None
    if cwd and str(cwd).strip():
        p = Path(str(cwd).strip())
        if not p.exists() or not p.is_dir():
            raise ValidationError("Specified stdio working directory does not exist.")
        clean_cwd = str(p.resolve())
    return cmd, clean_args, clean_cwd


def encrypt_kv_map(mapping: Optional[dict[str, str]]) -> tuple[Optional[str], bool, Optional[str]]:
    if not mapping:
        return None, False, None
    cleaned = {
        str(k).strip(): str(v).strip()
        for k, v in mapping.items()
        if str(k).strip() and str(v).strip()
    }
    if not cleaned:
        return None, False, None
    encrypted = encrypt_secret(json.dumps(cleaned))
    first_val = next(iter(cleaned.values()))
    return encrypted, True, mask_secret(first_val)


def decrypt_kv_map(ciphertext: Optional[str]) -> dict[str, str]:
    if not ciphertext:
        return {}
    raw = decrypt_secret(ciphertext)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if k and v is not None}
    except Exception:
        pass
    return {}


def _parse_json_or_sse_response(resp: httpx.Response) -> dict[str, Any]:
    ct = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" in ct:
        last_json: Optional[dict[str, Any]] = None
        data_buf: list[str] = []
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                data_buf.append(line[5:].strip())
            elif not line.strip() and data_buf:
                raw = "\n".join(data_buf)
                data_buf = []
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                        last_json = obj
                except Exception:
                    continue
        if data_buf:
            try:
                obj = json.loads("\n".join(data_buf))
                if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                    last_json = obj
            except Exception:
                pass
        if last_json is not None:
            return last_json
        raise AscenException("MCP server returned an unreadable SSE response.", status_code=502, error_code="mcp_bad_response")

    try:
        data = resp.json()
    except Exception as exc:
        raise AscenException(
            f"MCP server returned invalid JSON ({type(exc).__name__}).",
            status_code=502,
            error_code="mcp_bad_response",
        )
    if not isinstance(data, dict):
        raise AscenException("MCP server returned an unexpected payload shape.", status_code=502, error_code="mcp_bad_response")
    return data


def _extract_mcp_result(payload: dict[str, Any]) -> Any:
    if "error" in payload and payload["error"]:
        err = payload["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise AscenException(
            f"MCP server error: {redact_secrets(str(msg or 'unknown'))[:240]}",
            status_code=502,
            error_code="mcp_rpc_error",
        )
    return payload.get("result") or {}


def _normalize_schema(schema: Any) -> dict[str, Any]:
    if isinstance(schema, dict) and schema.get("type") == "object":
        return schema
    if isinstance(schema, dict) and "properties" in schema:
        return {"type": "object", **schema}
    return {"type": "object", "properties": {}}


def _format_tool_call_result(result: Any, max_chars: int) -> dict[str, Any]:
    if not isinstance(result, dict):
        text = redact_secrets(json.dumps(result, default=str))
        return {"ok": True, "content": text[:max_chars], "truncated": len(text) > max_chars}

    is_err = bool(result.get("isError", False))
    parts: list[str] = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            parts.append(str(item))
            continue
        ctype = item.get("type")
        if ctype == "text":
            parts.append(str(item.get("text") or ""))
        elif ctype == "resource" and isinstance(item.get("resource"), dict):
            res = item["resource"]
            parts.append(str(res.get("text") or res.get("uri") or ""))
        else:
            parts.append(json.dumps(item, default=str))
    if not parts and "structuredContent" in result:
        parts.append(json.dumps(result["structuredContent"], default=str))
    joined = redact_secrets("\n".join(p for p in parts if p).strip())
    truncated = len(joined) > max_chars
    if truncated:
        joined = joined[: max(200, max_chars - 60)] + "\n...[truncated]..."
    return {
        "ok": not is_err,
        "content": joined,
        "truncated": truncated,
        "untrusted_data": True,
    }


def _build_safe_stdio_env(extra_env: dict[str, str]) -> dict[str, str]:
    base: dict[str, str] = {}
    for k in ("PATH", "PATHEXT", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "NODE_PATH", "NPM_CONFIG_CACHE"):
        v = os.environ.get(k)
        if v:
            base[k] = v
    for k, v in (extra_env or {}).items():
        if k and not k.upper().startswith(_FORBIDDEN_ENV_PREFIXES):
            base[k] = v
    return base


class McpClientService:
    """Manages user-scoped external MCP servers, tool discovery, and tool execution."""

    def _timeout(self) -> float:
        return max(3.0, min(float(get_settings().MCP_REQUEST_TIMEOUT_SECONDS), 60.0))

    async def _http_session_call(
        self,
        *,
        url: str,
        headers: dict[str, str],
        method: str,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:
        validate_mcp_url(url)
        base_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        }
        timeout = self._timeout()
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "ASCEN Engine", "version": "1.0.0"},
                },
            }
            init_resp = await client.post(url, json=init_payload, headers=base_headers)
            init_resp.raise_for_status()
            _extract_mcp_result(_parse_json_or_sse_response(init_resp))

            req_headers = dict(base_headers)
            session_id = init_resp.headers.get("mcp-session-id") or init_resp.headers.get("Mcp-Session-Id")
            if session_id:
                req_headers["Mcp-Session-Id"] = session_id

            # Best-effort initialized notification
            try:
                await client.post(
                    url,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=req_headers,
                )
            except Exception:
                pass

            call_payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": method,
            }
            if params is not None:
                call_payload["params"] = params
            resp = await client.post(url, json=call_payload, headers=req_headers)
            resp.raise_for_status()
            return _extract_mcp_result(_parse_json_or_sse_response(resp))

    async def _stdio_session_call(
        self,
        *,
        command: str,
        args: list[str],
        cwd: Optional[str],
        extra_env: dict[str, str],
        method: str,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:
        cmd, clean_args, clean_cwd = validate_stdio_config(command, args, cwd)
        # On Windows, prefer npx.cmd when user enters 'npx'
        resolved_cmd = "npx.cmd" if (os.name == "nt" and cmd.lower() == "npx") else cmd
        env = _build_safe_stdio_env(extra_env)
        timeout = self._timeout()

        proc = await asyncio.create_subprocess_exec(
            resolved_cmd,
            *clean_args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=clean_cwd,
            env=env,
        )

        async def _send(obj: dict[str, Any]) -> None:
            assert proc.stdin is not None
            raw = (json.dumps(obj) + "\n").encode("utf-8")
            proc.stdin.write(raw)
            await proc.stdin.drain()

        async def _read_response(expected_id: int) -> dict[str, Any]:
            assert proc.stdout is not None
            while True:
                line = await proc.stdout.readline()
                if not line:
                    err_text = ""
                    if proc.stderr is not None:
                        try:
                            err_text = (await asyncio.wait_for(proc.stderr.read(4096), timeout=1.0)).decode("utf-8", errors="replace")
                        except Exception:
                            err_text = ""
                    raise AscenException(
                        f"MCP stdio process exited before responding. {redact_secrets(err_text)[:220]}".strip(),
                        status_code=502,
                        error_code="mcp_stdio_closed",
                    )
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except Exception:
                    continue
                if isinstance(msg, dict) and msg.get("id") == expected_id:
                    return msg

        try:
            async def _exchange() -> Any:
                await _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": MCP_PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {"name": "ASCEN Engine", "version": "1.0.0"},
                        },
                    }
                )
                _extract_mcp_result(await _read_response(1))
                await _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                req: dict[str, Any] = {"jsonrpc": "2.0", "id": 2, "method": method}
                if params is not None:
                    req["params"] = params
                await _send(req)
                return _extract_mcp_result(await _read_response(2))

            return await asyncio.wait_for(_exchange(), timeout=timeout)
        except asyncio.TimeoutError:
            raise AscenException(
                "MCP stdio server timed out before responding.",
                status_code=504,
                error_code="mcp_timeout",
            )
        finally:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    async def _rpc(self, server: McpServer, method: str, params: Optional[dict[str, Any]] = None) -> Any:
        if server.transport == "http":
            headers = decrypt_kv_map(server.encrypted_headers)
            return await self._http_session_call(
                url=server.url or "",
                headers=headers,
                method=method,
                params=params,
            )
        if server.transport == "stdio":
            extra_env = decrypt_kv_map(server.encrypted_env)
            return await self._stdio_session_call(
                command=server.command or "",
                args=list(server.args_json or []),
                cwd=server.cwd,
                extra_env=extra_env,
                method=method,
                params=params,
            )
        raise ValidationError(f"Unsupported MCP transport: {server.transport}")

    async def sync_server(self, db: Session, server: McpServer) -> McpServer:
        """Connects to an MCP server, lists its tools, and persists the sanitized schema cache."""
        max_tools = int(get_settings().MCP_MAX_TOOLS_PER_SERVER)
        try:
            result = await self._rpc(server, "tools/list", {})
            raw_tools = result.get("tools") if isinstance(result, dict) else []
            cached: list[dict[str, Any]] = []
            seen_names: set[str] = set()
            for item in (raw_tools or [])[:max_tools]:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                orig_name = str(item["name"]).strip()
                exposed_name = sanitize_exposed_tool_name(server.slug, orig_name)
                if exposed_name in seen_names:
                    continue
                seen_names.add(exposed_name)
                cached.append(
                    {
                        "name": orig_name,
                        "exposed_name": exposed_name,
                        "description": str(item.get("description") or "").strip()[:400],
                        "input_schema": _normalize_schema(item.get("inputSchema") or item.get("input_schema")),
                    }
                )
            server.tools_json = cached
            server.last_status = "connected" if server.is_enabled else "disabled"
            server.last_error = None
            server.last_synced_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(server)
            return server
        except httpx.HTTPError as exc:
            msg = redact_secrets(f"Connection failed: {type(exc).__name__}")
            server.last_status = "error"
            server.last_error = msg
            db.commit()
            db.refresh(server)
            logger.warning("MCP sync failed server=%s: %s", server.id[:8], msg)
            raise AscenException(msg, status_code=502, error_code="mcp_connect_failed")
        except AscenException as exc:
            server.last_status = "error"
            server.last_error = redact_secrets(exc.message)[:300]
            db.commit()
            db.refresh(server)
            raise
        except Exception as exc:
            msg = redact_secrets(f"MCP sync failed ({type(exc).__name__}): {exc}")[:260]
            server.last_status = "error"
            server.last_error = msg
            db.commit()
            db.refresh(server)
            raise AscenException(msg, status_code=502, error_code="mcp_connect_failed")

    def list_enabled_tool_bindings(
        self, db: Session, user_id: str
    ) -> tuple[list[ToolDefinition], dict[str, tuple[McpServer, str]]]:
        """Returns (ToolDefinitions, {exposed_name: (McpServer, original_tool_name)}) for a user."""
        rows = (
            db.query(McpServer)
            .filter(
                McpServer.user_id == user_id,
                McpServer.is_enabled.is_(True),
            )
            .order_by(McpServer.created_at.asc())
            .all()
        )
        defs: list[ToolDefinition] = []
        bindings: dict[str, tuple[McpServer, str]] = {}
        for srv in rows:
            for tool in srv.tools_json or []:
                if not isinstance(tool, dict):
                    continue
                orig = str(tool.get("name") or "").strip()
                exposed = str(tool.get("exposed_name") or sanitize_exposed_tool_name(srv.slug, orig)).strip()
                if not orig or not exposed or exposed in bindings:
                    continue
                desc = str(tool.get("description") or "").strip()
                prefixed_desc = f"[MCP:{srv.name}] {desc}" if desc else f"[MCP:{srv.name}] External tool {orig}."
                defs.append(
                    ToolDefinition(
                        name=exposed,
                        description=prefixed_desc[:500],
                        parameters=_normalize_schema(tool.get("input_schema")),
                    )
                )
                bindings[exposed] = (srv, orig)
        return defs, bindings

    async def call_tool(
        self,
        db: Session,
        *,
        user_id: str,
        server: McpServer,
        original_tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Executes a tool on a user-owned, enabled MCP server with redaction and truncation."""
        if server.user_id != user_id:
            return {"ok": False, "error": "MCP server access denied."}
        if not server.is_enabled:
            return {"ok": False, "error": f"MCP server '{server.name}' is disabled."}
        max_chars = int(get_settings().AGENT_MAX_TOOL_OUTPUT_CHARS)
        try:
            raw_res = await self._rpc(
                server,
                "tools/call",
                {"name": original_tool_name, "arguments": arguments if isinstance(arguments, dict) else {}},
            )
            return _format_tool_call_result(raw_res, max_chars)
        except AscenException as exc:
            return {"ok": False, "error": redact_secrets(exc.message)[:260]}
        except httpx.HTTPError as exc:
            return {"ok": False, "error": redact_secrets(f"MCP request failed: {type(exc).__name__}")}
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"MCP error ({type(exc).__name__}): {exc}")[:260]}


mcp_client_service = McpClientService()
