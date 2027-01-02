"""Phase 3: Secure Universal Project Preview Manager.

Integrates with Layer 1 `ProjectExecutionBlueprint`, Layer 2 `ManagedServiceManager`,
and `WorkspaceService` to discover, health-verify, and securely proxy browser previews
without exposing container ports directly or leaking secrets.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import unquote

import httpx
from sqlalchemy.orm import Session

from app.core.exceptions import AuthenticationError, NotFoundError, ValidationError
from app.database.models import CodeWorkspace, WorkspaceServiceInstance
from app.sandbox.docker_runner import redact_secrets
from app.sandbox.service_manager import service_manager
from app.schemas.blueprint import ProjectExecutionBlueprint
from app.schemas.preview import PreviewInfo, PreviewListResponse
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import workspace_service

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_MAX_PROXY_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB cap
_HOP_BY_HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "authorization", "cookie", "x-api-key", "accept-encoding", "content-encoding",
})

_HTML_ATTR_RE = re.compile(
    r"""(\b(?:src|href|action)\s*=\s*["'])/(?!/)([^"']*)["']""",
    re.IGNORECASE,
)
_JS_IMPORT_RE = re.compile(
    r"""(\b(?:from|import)\s*["']|\bimport\s*\(\s*["'])/(?!/)([^"']+)["']"""
)
_CSS_URL_RE = re.compile(
    r"""(url\(\s*["']?)/(?!/)([^"'\)]+)(["']?\s*\))""",
    re.IGNORECASE,
)
_INLINE_SCRIPT_RE = re.compile(
    r"""(<script\b(?![^>]*\bsrc=)[^>]*>)([\s\S]*?)(</script>)""",
    re.IGNORECASE,
)
_VITE_SETUP_WS_RE = re.compile(
    r"""(function\s+setupWebSocket\s*\([^)]*\)\s*\{)""",
)
_FATAL_FRONTEND_LOG_PATTERNS = (
    re.compile(r"\[ERROR\]\s+No matching export in [^\n]+", re.IGNORECASE),
    re.compile(r"Failed to resolve import [^\n]+", re.IGNORECASE),
    re.compile(r"Pre-transform error:[^\n]+", re.IGNORECASE),
    re.compile(r"Internal server error:[^\n]+", re.IGNORECASE),
    re.compile(r"Cannot find module [^\n]+", re.IGNORECASE),
    re.compile(r"Failed to scan for dependencies[^\n]*", re.IGNORECASE),
)


def _extract_fatal_frontend_log_error(logs_text: str) -> Optional[str]:
    """Detects fatal Vite/esbuild bundler errors in container logs that leave index.html returning 200 OK."""
    text = (logs_text or "").strip()
    if not text:
        return None
    # Strip ANSI color sequences so regexes match cleanly
    clean = re.sub(r"\x1b\[[0-9;]*m", "", text)
    # Prefer the most specific [ERROR] line over generic wrapper headers
    for pat in _FATAL_FRONTEND_LOG_PATTERNS:
        matches = pat.findall(clean)
        if matches:
            snippet = " ".join(str(matches[-1]).split())
            return redact_secrets(snippet)[:280]
    return None


def _check_frontend_static_blockers(
    db: Session,
    ws: CodeWorkspace,
    subdir: str = ".",
) -> Optional[str]:
    """Runs fast pure-Python static checks on frontend files to catch blank-screen bugs
    even when Vite serves from cache with clean container logs.

    Deterministically auto-fixes nested ``<BrowserRouter>`` / aliased ``<Router>`` and
    missing preview ``basename`` before checking, persisting fixes back to the workspace
    so Vite HMR picks them up automatically.
    """
    from app.agent.project_builder import validate_frontend_runtime_and_styling
    from app.sandbox.universal_verifier import (
        _find_missing_js_default_exports,
        _find_missing_js_named_exports,
        ensure_preview_router_basename,
        ensure_single_react_router,
    )

    try:
        all_files = workspace_service.read_all_files(ws)
    except Exception:
        return None
    if not all_files:
        return None

    clean_sub = (subdir or ".").replace("\\", "/").strip("/")
    prefix = "" if clean_sub in ("", ".") else f"{clean_sub}/"
    scoped = {
        p: c for p, c in all_files.items()
        if (not prefix or p.replace("\\", "/").startswith(prefix))
        and "node_modules/" not in p.replace("\\", "/")
    }
    # If upload-zip stripped the single top-level subdir (e.g. files sit at src/ instead of frontend/src/), fall back to all files
    if not scoped and prefix:
        scoped = {
            p: c for p, c in all_files.items()
            if "node_modules/" not in p.replace("\\", "/")
        }
    js_count = sum(1 for p in scoped if p.lower().endswith((".js", ".jsx", ".ts", ".tsx")))
    if js_count == 0:
        return None

    # Deterministic auto-fixes for the #1 recurring blank-screen bugs (nested router / missing basename)
    fixed_files = dict(scoped)
    auto_changed: list[str] = []
    for fixer in (ensure_single_react_router, ensure_preview_router_basename):
        try:
            next_files, changed = fixer(fixed_files)
            if changed:
                fixed_files = next_files
                auto_changed.extend(changed)
        except Exception:
            pass
    for rel_path in dict.fromkeys(auto_changed):
        try:
            workspace_service.write_manual_file(
                db,
                ws,
                rel_path=rel_path,
                content=fixed_files[rel_path],
                summary="Preview auto-fix (router nesting / basename)",
            )
        except Exception:
            pass

    blockers: list[str] = []
    try:
        bad_named = _find_missing_js_named_exports(fixed_files)
        if bad_named:
            blockers.append(f"Missing JS named export: {bad_named[0]}")
    except Exception:
        pass
    try:
        bad_default = _find_missing_js_default_exports(fixed_files)
        if bad_default:
            blockers.append(f"Missing JS default export: {bad_default[0]}")
    except Exception:
        pass
    try:
        fe_val = validate_frontend_runtime_and_styling(fixed_files)
        for item in fe_val.get("results") or []:
            if item.get("status") == "FAIL" and item.get("check") in (
                "react_router_no_nesting",
                "jsx_undefined_components",
                "nextjs_use_client",
            ):
                blockers.append(str(item.get("reason") or item.get("check")))
    except Exception:
        pass

    if not blockers:
        return None
    return redact_secrets("; ".join(blockers[:2]))[:280]


def _rewrite_preview_payload(
    content: bytes,
    content_type: str,
    base_prefix: str,
    peer_port_map: Optional[dict[int, str]] = None,
) -> bytes:
    """Rewrites root-relative asset/module URLs and peer localhost service URLs to stay scoped to preview proxies."""
    ct = (content_type or "").lower()
    prefix = base_prefix.rstrip("/")
    if not any(k in ct for k in ("text/html", "javascript", "ecmascript", "text/css")):
        return content
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return content

    # Rewrite http://localhost:<peer_port> or http://127.0.0.1:<peer_port> to the peer's workspace preview proxy
    for p_port, p_url in (peer_port_map or {}).items():
        p_clean = p_url.rstrip("/")
        text = re.sub(
            rf"https?://(?:localhost|127\.0\.0\.1):{int(p_port)}\b",
            p_clean,
            text,
        )

    def _pref(path_rest: str) -> str:
        full = f"/{path_rest}"
        if full.startswith(prefix):
            return full
        return f"{prefix}/{path_rest.lstrip('/')}"

    def _rewrite_js_imports(js_text: str) -> str:
        return _JS_IMPORT_RE.sub(
            lambda m: f'{m.group(1)}{_pref(m.group(2))}"' if m.group(1).endswith('"') else f"{m.group(1)}{_pref(m.group(2))}'",
            js_text,
        )

    if "text/html" in ct:
        text = _HTML_ATTR_RE.sub(
            lambda m: f'{m.group(1)}{_pref(m.group(2))}"' if m.group(1).endswith('"') else f"{m.group(1)}{_pref(m.group(2))}'",
            text,
        )
        # Also rewrite root-relative ES module imports inside inline <script> blocks (e.g. Vite /@react-refresh)
        text = _INLINE_SCRIPT_RE.sub(
            lambda m: f"{m.group(1)}{_rewrite_js_imports(m.group(2))}{m.group(3)}",
            text,
        )
        if "<base " not in text.lower():
            text = re.sub(r"(<head[^>]*>)", rf'\1<base href="{prefix}/">', text, count=1, flags=re.IGNORECASE)
    elif "javascript" in ct or "ecmascript" in ct:
        text = _rewrite_js_imports(text)
        # Prevent Vite's HMR client from dialing invalid ws://localhost:undefined or the host app's port
        if "function setupWebSocket(" in text and "vite-hmr" in text:
            text = _VITE_SETUP_WS_RE.sub(
                r"\1 return { addEventListener() {}, removeEventListener() {}, send() {}, close() {}, readyState: 3 };",
                text,
                count=1,
            )
    elif "text/css" in ct:
        text = _CSS_URL_RE.sub(
            lambda m: f"{m.group(1)}{_pref(m.group(2))}{m.group(3)}",
            text,
        )
    return text.encode("utf-8")
_NON_PREVIEWABLE_TYPES = frozenset({"database", "mobile", "desktop", "cli", "library", "unknown"})
PREVIEW_SESSION_COOKIE = "ascen_preview_session"
PREVIEW_SESSION_TTL_SECONDS = 900


@dataclass
class _PreviewSession:
    token_hash: str
    user_id: str
    workspace_id: str
    service_id: str
    expires_at: datetime
    revoked: bool = False


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_safe_id(value: str, label: str = "ID") -> str:
    clean = (value or "").strip()
    if not _SAFE_ID_RE.match(clean):
        raise ValidationError(f"Invalid {label}.")
    return clean


def validate_proxy_path(raw_path: str) -> str:
    """Normalizes and validates a preview sub-path, blocking traversal and SSRF tricks."""
    decoded = unquote(raw_path or "")
    if "\x00" in decoded or "\\" in decoded or decoded.startswith("//"):
        raise ValidationError("Invalid preview path.")
    stripped = decoded.lstrip("/")
    first_seg = stripped.split("/", 1)[0]
    if stripped.startswith(("http://", "https://")) or (not first_seg.startswith("@") and "@" in first_seg):
        raise ValidationError("External or authority-style preview paths are forbidden.")
    parts = [p for p in stripped.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValidationError("Path traversal is forbidden in preview routes.")
    return "/" + "/".join(parts)


def _normalize_preview_command(
    command: str,
    *,
    port: int,
    frameworks: list[str],
    pkg_json_text: Optional[str] = None,
) -> str:
    """Ensures container dev servers bind to 0.0.0.0 on the forwarded port."""
    cmd = (command or "").strip()
    if not cmd:
        return cmd
    low = cmd.lower()
    fw_low = {str(f).lower() for f in (frameworks or ())}
    pkg_low = (pkg_json_text or "").lower()

    has_host = any(flag in low for flag in ("--host", " -h ", "--hostname", "0.0.0.0"))
    has_port = any(flag in low for flag in ("--port", " -p "))

    is_vite = (
        "vite" in fw_low
        or bool(re.search(r"\bvite\b", low))
        or ('"vite"' in pkg_low and bool(re.search(r"\b(?:npm\s+run\s+dev|pnpm\s+dev|yarn\s+dev)\b", low)))
    )
    if is_vite and (not has_host or not has_port):
        extra = []
        if not has_host:
            extra.append("--host 0.0.0.0")
        if not has_port:
            extra.append(f"--port {int(port)}")
        extra_s = " ".join(extra)
        if re.search(r"\bnpm\s+run\s+\w+\s*$", cmd):
            return f"{cmd} -- {extra_s}"
        if re.search(r"\b(?:pnpm|yarn)\s+dev\s*$", cmd):
            return f"{cmd} {extra_s}"
        if re.search(r"\bvite(?:\s+dev)?\s*$", cmd):
            return f"{cmd} {extra_s}"

    is_next = (
        "next" in fw_low
        or "nextjs" in fw_low
        or bool(re.search(r"\bnext\s+dev\b", low))
        or ('"next dev"' in pkg_low and bool(re.search(r"\b(?:npm\s+run\s+dev|pnpm\s+dev|yarn\s+dev)\b", low)))
    )
    if is_next and not has_host:
        extra = ["-H 0.0.0.0"]
        if not has_port:
            extra.append(f"-p {int(port)}")
        extra_s = " ".join(extra)
        if re.search(r"\bnpm\s+run\s+\w+\s*$", cmd):
            return f"{cmd} -- {extra_s}"
        if re.search(r"\b(?:pnpm|yarn|next)\s+dev\s*$", cmd):
            return f"{cmd} {extra_s}"

    return cmd


class PreviewManager:
    """Manages discovery, HTTP readiness verification, and controlled proxying for previews."""

    def __init__(self) -> None:
        self._sessions: dict[str, _PreviewSession] = {}

    def _hash_token(self, raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    def create_preview_session(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        service_id: str,
    ) -> tuple[str, int]:
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        svc_id = validate_safe_id(service_id, "service_id")
        row = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.id == svc_id,
                WorkspaceServiceInstance.workspace_id == ws_id,
                WorkspaceServiceInstance.user_id == user_id,
            )
            .first()
        )
        if not row:
            raise NotFoundError("Preview service not found.")
        if row.status != "running" or not row.allow_loopback_preview or not row.host_port:
            raise ValidationError("Preview session requires a running previewable service.")

        now = datetime.now(timezone.utc)
        # Prune expired/revoked entries opportunistically
        self._sessions = {
            k: v for k, v in self._sessions.items()
            if not v.revoked and v.expires_at > now
        }
        raw_token = secrets.token_urlsafe(32)
        t_hash = self._hash_token(raw_token)
        self._sessions[t_hash] = _PreviewSession(
            token_hash=t_hash,
            user_id=user_id,
            workspace_id=ws_id,
            service_id=svc_id,
            expires_at=now + timedelta(seconds=PREVIEW_SESSION_TTL_SECONDS),
        )
        return raw_token, PREVIEW_SESSION_TTL_SECONDS

    def validate_preview_session(
        self,
        db: Session,
        *,
        raw_token: str,
        workspace_id: str,
        service_id: str,
    ) -> str:
        if not raw_token:
            raise AuthenticationError("Preview session cookie missing.")
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        svc_id = validate_safe_id(service_id, "service_id")
        t_hash = self._hash_token(raw_token)
        sess = self._sessions.get(t_hash)
        if sess is None or sess.revoked:
            raise AuthenticationError("Preview session is invalid or revoked.")
        if sess.expires_at <= datetime.now(timezone.utc):
            self._sessions.pop(t_hash, None)
            raise AuthenticationError("Preview session has expired.")
        if not (hmac.compare_digest(sess.workspace_id, ws_id) and hmac.compare_digest(sess.service_id, svc_id)):
            raise AuthenticationError("Preview session scope mismatch.")
        row = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.id == svc_id,
                WorkspaceServiceInstance.workspace_id == ws_id,
                WorkspaceServiceInstance.user_id == sess.user_id,
            )
            .first()
        )
        if not row or row.status != "running":
            self.revoke_service_sessions(svc_id)
            raise AuthenticationError("Preview service is no longer running.")
        return sess.user_id

    def revoke_service_sessions(self, service_id: str) -> int:
        count = 0
        for sess in self._sessions.values():
            if sess.service_id == service_id and not sess.revoked:
                sess.revoked = True
                count += 1
        return count

    def revoke_workspace_sessions(self, workspace_id: str) -> int:
        count = 0
        for sess in self._sessions.values():
            if sess.workspace_id == workspace_id and not sess.revoked:
                sess.revoked = True
                count += 1
        return count

    def _build_preview_url(self, workspace_id: str, service_id: str) -> str:
        return f"/api/v1/workspaces/{workspace_id}/preview/{service_id}/"

    def _build_live_port_url(self, workspace_id: str, container_port: int) -> str:
        return f"/api/v1/workspaces/{workspace_id}/live/{int(container_port)}/"

    def resolve_live_port_target(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        container_port: int,
    ) -> tuple[str, int, str]:
        """Resolves a workspace container port to either a managed service or an active PTY terminal.

        Returns ``(source_kind, host_port, target_id)`` where ``source_kind`` is ``"service"`` or ``"pty"``.
        """
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        port = int(container_port)
        if not (1 <= port <= 65535):
            raise ValidationError("Invalid preview port.")

        # Priority 1: running previewable managed service bound to this container_port
        svc_row = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.workspace_id == ws_id,
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.status == "running",
                WorkspaceServiceInstance.allow_loopback_preview == True,  # noqa: E712
                WorkspaceServiceInstance.container_port == port,
            )
            .order_by(WorkspaceServiceInstance.started_at.desc())
            .first()
        )
        if svc_row and svc_row.host_port and (1 <= int(svc_row.host_port) <= 65535):
            return "service", int(svc_row.host_port), str(svc_row.id)

        # Priority 2: active interactive PTY terminal session forwarding this container_port
        from app.services.pty_terminal_manager import pty_terminal_manager

        sessions = pty_terminal_manager.list_sessions(user_id=user_id, workspace_id=ws_id)
        for sess in reversed(sessions):
            if not sess.get("allow_network"):
                continue
            ports = sess.get("ports") or {}
            mapped = ports.get(str(port))
            if mapped and (1 <= int(mapped) <= 65535):
                return "pty", int(mapped), str(sess.get("session_id") or "")

        raise NotFoundError(f"No running service or terminal server is listening on port {port}.")

    def create_live_port_session(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        container_port: int,
    ) -> tuple[str, int]:
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        port = int(container_port)
        # Ensure caller owns a live service or PTY port before minting a session cookie
        self.resolve_live_port_target(
            db, user_id=user_id, workspace_id=ws_id, container_port=port
        )
        now = datetime.now(timezone.utc)
        self._sessions = {
            k: v for k, v in self._sessions.items()
            if not v.revoked and v.expires_at > now
        }
        raw_token = secrets.token_urlsafe(32)
        t_hash = self._hash_token(raw_token)
        self._sessions[t_hash] = _PreviewSession(
            token_hash=t_hash,
            user_id=user_id,
            workspace_id=ws_id,
            service_id="ws-live",
            expires_at=now + timedelta(seconds=PREVIEW_SESSION_TTL_SECONDS),
        )
        return raw_token, PREVIEW_SESSION_TTL_SECONDS

    def validate_live_port_session(
        self,
        db: Session,
        *,
        raw_token: str,
        workspace_id: str,
        container_port: int,
    ) -> str:
        if not raw_token:
            raise AuthenticationError("Preview session cookie missing.")
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        port = int(container_port)
        if not (1 <= port <= 65535):
            raise ValidationError("Invalid preview port.")
        t_hash = self._hash_token(raw_token)
        sess = self._sessions.get(t_hash)
        if sess is None or sess.revoked:
            raise AuthenticationError("Preview session is invalid or revoked.")
        if sess.expires_at <= datetime.now(timezone.utc):
            self._sessions.pop(t_hash, None)
            raise AuthenticationError("Preview session has expired.")
        if not (hmac.compare_digest(sess.workspace_id, ws_id) and hmac.compare_digest(sess.service_id, "ws-live")):
            raise AuthenticationError("Preview session scope mismatch.")
        # Confirm target is still live
        try:
            self.resolve_live_port_target(
                db, user_id=sess.user_id, workspace_id=ws_id, container_port=port
            )
        except NotFoundError:
            raise AuthenticationError("Preview service is no longer running.")
        return sess.user_id

    def _classify_service(
        self,
        row: WorkspaceServiceInstance,
        blueprint: Optional[ProjectExecutionBlueprint],
    ) -> tuple[bool, str, Optional[str]]:
        """Returns (previewable, project_type, framework)."""
        if not row.allow_loopback_preview or not row.host_port or not row.container_port:
            return False, "internal", None
        if blueprint is not None:
            matched = next(
                (
                    s for s in blueprint.services
                    if s.name == row.service_name or s.app_root == row.subdir
                ),
                None,
            )
            if matched:
                if matched.project_type in _NON_PREVIEWABLE_TYPES:
                    return False, matched.project_type, None
                root_obj = next((r for r in blueprint.application_roots if r.path == matched.app_root), None)
                fw = root_obj.frameworks[0] if (root_obj and root_obj.frameworks) else None
                return True, matched.project_type, fw
        return True, "web", None

    async def verify_preview_health(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        service_id: str,
        timeout_seconds: float = 45.0,
        blueprint: Optional[ProjectExecutionBlueprint] = None,
    ) -> PreviewInfo:
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        svc_id = validate_safe_id(service_id, "service_id")
        row = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.id == svc_id,
                WorkspaceServiceInstance.workspace_id == ws_id,
                WorkspaceServiceInstance.user_id == user_id,
            )
            .first()
        )
        if not row:
            raise NotFoundError("Service instance not found.")

        previewable, proj_type, fw = self._classify_service(row, blueprint)
        checked_at = _utcnow_iso()

        meta_kwargs = dict(
            command=row.command,
            command_hash=row.command_hash,
            allow_inter_service_network=bool(row.allow_inter_service_network),
            allow_outbound_network=bool(row.allow_outbound_network),
            allow_loopback_preview=bool(row.allow_loopback_preview),
            extra_env=dict((row.config_json or {}).get("extra_env") or {}),
        )

        if row.status != "running":
            return PreviewInfo(
                service_id=row.id,
                workspace_id=row.workspace_id,
                service_name=row.service_name,
                app_root=row.subdir,
                project_type=proj_type,
                runtime=row.runtime,
                framework=fw,
                status=row.status,
                health_status="stopped" if row.status == "stopped" else row.health_status,
                verified=False,
                preview_url=None,
                container_port=row.container_port,
                last_health_check_at=checked_at,
                error_message=row.error_message or f"Service is not running (status: {row.status}).",
                **meta_kwargs,
            )

        if not previewable or not row.host_port:
            return PreviewInfo(
                service_id=row.id,
                workspace_id=row.workspace_id,
                service_name=row.service_name,
                app_root=row.subdir,
                project_type=proj_type,
                runtime=row.runtime,
                framework=fw,
                status=row.status,
                health_status=row.health_status,
                verified=False,
                preview_url=None,
                container_port=row.container_port,
                last_health_check_at=checked_at,
                error_message="Service is internal-only or does not expose a previewable HTTP port.",
                **meta_kwargs,
            )

        # Confirm container is still running in Docker
        health = await service_manager.check_health(
            db, user_id=user_id, workspace_id=ws_id, service_id=svc_id
        )
        if health.get("status") != "running":
            return PreviewInfo(
                service_id=row.id,
                workspace_id=row.workspace_id,
                service_name=row.service_name,
                app_root=row.subdir,
                project_type=proj_type,
                runtime=row.runtime,
                framework=fw,
                status=health.get("status", "failed"),
                health_status=health.get("health_status", "unhealthy"),
                verified=False,
                preview_url=None,
                container_port=row.container_port,
                last_health_check_at=checked_at,
                error_message=health.get("error_message") or "Service container is no longer running.",
                **meta_kwargs,
            )

        # Bounded HTTP readiness check strictly against 127.0.0.1:<registered_host_port>
        target_url = f"http://127.0.0.1:{int(row.host_port)}/"
        deadline = asyncio.get_event_loop().time() + max(1.0, float(timeout_seconds))
        last_err = "Preview HTTP endpoint did not respond."
        http_status: Optional[int] = None

        while True:
            # Fast-fail if container exited while we were waiting for HTTP startup
            cur_health = await service_manager.check_health(
                db, user_id=user_id, workspace_id=ws_id, service_id=svc_id
            )
            if cur_health.get("status") != "running":
                return PreviewInfo(
                    service_id=row.id,
                    workspace_id=row.workspace_id,
                    service_name=row.service_name,
                    app_root=row.subdir,
                    project_type=proj_type,
                    runtime=row.runtime,
                    framework=fw,
                    status=cur_health.get("status", "failed"),
                    health_status=cur_health.get("health_status", "unhealthy"),
                    verified=False,
                    preview_url=None,
                    container_port=row.container_port,
                    last_health_check_at=_utcnow_iso(),
                    error_message=cur_health.get("error_message") or "Service container exited during startup.",
                    **meta_kwargs,
                )

            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(2.5, connect=1.5),
                    follow_redirects=False,
                ) as client:
                    resp = await client.get(target_url)
                    http_status = int(resp.status_code)
                    if http_status < 500:
                        if row.runtime in ("node", "javascript") or proj_type == "frontend":
                            fe_err: Optional[str] = None
                            ws_row = (
                                db.query(CodeWorkspace)
                                .filter(CodeWorkspace.id == ws_id, CodeWorkspace.user_id == user_id)
                                .first()
                            )
                            if ws_row is not None:
                                fe_err = _check_frontend_static_blockers(db, ws_row, row.subdir or ".")
                            if not fe_err:
                                try:
                                    since_iso: Optional[str] = None
                                    if getattr(row, "started_at", None) is not None:
                                        st = row.started_at
                                        since_iso = (
                                            st.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
                                            if st.tzinfo is None
                                            else st.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                                        )
                                    log_res = await service_manager.get_logs(
                                        db,
                                        user_id=user_id,
                                        workspace_id=ws_id,
                                        service_id=svc_id,
                                        tail=80,
                                        since=since_iso,
                                    )
                                    fe_err = _extract_fatal_frontend_log_error(str((log_res or {}).get("logs") or ""))
                                    if not fe_err:
                                        logs_clean = re.sub(r"\x1b\[[0-9;]*m", "", str((log_res or {}).get("logs") or ""))
                                        if "http proxy error:" in logs_clean.lower() and "econnrefused" in logs_clean.lower():
                                            running_be = (
                                                db.query(WorkspaceServiceInstance)
                                                .filter(
                                                    WorkspaceServiceInstance.workspace_id == ws_id,
                                                    WorkspaceServiceInstance.id != row.id,
                                                    WorkspaceServiceInstance.status == "running",
                                                )
                                                .all()
                                            )
                                            if any(
                                                (b.service_name or "").lower() in ("backend", "api", "server")
                                                or (b.runtime or "").lower() in ("python", "java", "go", "rust", "dotnet", "php")
                                                for b in running_be
                                            ):
                                                fe_err = "Vite API proxy cannot reach running backend (ECONNREFUSED — check VITE_API_PROXY_TARGET and restart frontend)."
                                except Exception:
                                    fe_err = None
                            if fe_err:
                                msg = f"Frontend build/module error: {fe_err}"
                                row.health_status = "unhealthy"
                                row.error_message = redact_secrets(msg)[:300]
                                db.commit()
                                return PreviewInfo(
                                    service_id=row.id,
                                    workspace_id=row.workspace_id,
                                    service_name=row.service_name,
                                    app_root=row.subdir,
                                    project_type=proj_type,
                                    runtime=row.runtime,
                                    framework=fw,
                                    status="running",
                                    health_status="unhealthy",
                                    verified=False,
                                    preview_url=None,
                                    container_port=row.container_port,
                                    http_status=http_status,
                                    last_health_check_at=_utcnow_iso(),
                                    error_message=row.error_message,
                                    **meta_kwargs,
                                )
                        row.health_status = "healthy"
                        row.error_message = None
                        db.commit()
                        return PreviewInfo(
                            service_id=row.id,
                            workspace_id=row.workspace_id,
                            service_name=row.service_name,
                            app_root=row.subdir,
                            project_type=proj_type,
                            runtime=row.runtime,
                            framework=fw,
                            status="running",
                            health_status="healthy",
                            verified=True,
                            preview_url=self._build_preview_url(ws_id, row.id),
                            direct_url=f"http://127.0.0.1:{int(row.host_port)}/" if row.host_port else None,
                            container_port=row.container_port,
                            host_port=int(row.host_port) if row.host_port else None,
                            http_status=http_status,
                            last_health_check_at=_utcnow_iso(),
                            **meta_kwargs,
                        )
                    last_err = f"Application returned HTTP {http_status}."
            except httpx.TimeoutException:
                last_err = "Preview HTTP readiness check timed out."
            except httpx.HTTPError as exc:
                last_err = f"Preview HTTP connection failed ({type(exc).__name__})."

            if asyncio.get_event_loop().time() >= deadline:
                break
            await asyncio.sleep(0.5)

        row.health_status = "unhealthy"
        row.error_message = redact_secrets(last_err)[:300]
        db.commit()
        return PreviewInfo(
            service_id=row.id,
            workspace_id=row.workspace_id,
            service_name=row.service_name,
            app_root=row.subdir,
            project_type=proj_type,
            runtime=row.runtime,
            framework=fw,
            status=row.status,
            health_status="unhealthy",
            verified=False,
            preview_url=None,
            container_port=row.container_port,
            http_status=http_status,
            last_health_check_at=_utcnow_iso(),
            error_message=row.error_message,
            **meta_kwargs,
        )

    async def discover_and_verify_previews(
        self,
        db: Session,
        ws: CodeWorkspace,
        user_id: str,
    ) -> PreviewListResponse:
        files, _ = workspace_service.read_files_for_detection(ws)
        report = analyze_project_universal(files, project_name=ws.name, workspace_id=ws.id, local_images=set())
        bp = ProjectExecutionBlueprint(**report["execution_blueprint"])

        rows = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.workspace_id == ws.id,
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.status == "running",
            )
            .order_by(WorkspaceServiceInstance.created_at.asc())
            .all()
        )
        previews: list[PreviewInfo] = []
        non_previewable: list[str] = []
        for row in rows:
            previewable, _, _ = self._classify_service(row, bp)
            if not previewable:
                non_previewable.append(row.service_name)
                continue
            info = await self.verify_preview_health(
                db,
                user_id=user_id,
                workspace_id=ws.id,
                service_id=row.id,
                blueprint=bp,
            )
            previews.append(info)
        return PreviewListResponse(
            workspace_id=ws.id,
            previews=previews,
            non_previewable_services=sorted(set(non_previewable)),
        )

    async def prepare_workspace_previews(
        self,
        db: Session,
        ws: CodeWorkspace,
        user_id: str,
        *,
        files_override: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Discovers runnable web/API services and prepares interactive preview cards.

        Already-running previewable services are returned verified with clickable URLs.
        Stopped/new services are persisted as single-use `awaiting_approval` cards matching
        `InlinePreviewCard`'s contract (never auto-executes unapproved containers).
        """
        from app.sandbox.docker_runner import docker_runner, resolve_runtime_profile

        avail = await docker_runner.detect_availability_async()
        docker_available = bool(avail.get("available"))
        local_images = (
            await docker_runner.list_local_images_async() if docker_available else set()
        )
        files = (
            dict(files_override)
            if files_override is not None
            else workspace_service.read_files_for_detection(ws)[0]
        )
        report = analyze_project_universal(
            files,
            project_name=ws.name,
            workspace_id=ws.id,
            local_images=local_images,
        )
        from app.sandbox.execution_planner import prepare_execution_plan

        bp = ProjectExecutionBlueprint(**report["execution_blueprint"])
        plan = prepare_execution_plan(bp, files, local_images=local_images)
        planned_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        planned_by_root: dict[str, dict[str, Any]] = {}
        for psvc in plan.get("services") or []:
            p_root = (psvc.get("app_root") or ".").strip("/")
            p_name = (psvc.get("service_name") or "").strip().lower()
            planned_by_key[(p_name, p_root)] = psvc
            planned_by_root.setdefault(p_root, psvc)

        # Start with any already-running verified previews
        existing = await self.discover_and_verify_previews(db, ws, user_id)
        cards: list[dict[str, Any]] = [p.model_dump() for p in existing.previews]
        running_keys = {
            (p.service_name.lower(), (p.app_root or ".").strip("/"))
            for p in existing.previews
        }
        running_roots = {
            (p.app_root or ".").strip("/") for p in existing.previews
        }

        _default_ports = {
            "node": 5173,
            "javascript": 5173,
            "java": 8080,
            "python": 8000,
            "go": 8080,
            "rust": 8080,
            "php": 8000,
            "ruby": 3000,
            "dotnet": 8080,
        }

        previewable_bp_services = [
            svc
            for svc in bp.services
            if svc.project_type not in _NON_PREVIEWABLE_TYPES and svc.startup_commands
        ]
        multi_service = len(previewable_bp_services) > 1
        backend_proxy_target: Optional[str] = None
        if multi_service:
            be_svc = next(
                (s for s in previewable_bp_services if s.project_type == "backend"),
                None,
            )
            if be_svc is not None:
                be_clean = re.sub(r"[^A-Za-z0-9_-]+", "-", (be_svc.name or "backend").strip()).strip("-_")[:49] or "backend"
                be_norm_root = (be_svc.app_root or ".").strip("/")
                be_planned = (
                    planned_by_key.get((be_clean.lower(), be_norm_root))
                    or planned_by_key.get(((be_svc.name or "").strip().lower(), be_norm_root))
                    or planned_by_root.get(be_norm_root)
                )
                be_port = (
                    int(be_planned["container_port"])
                    if (be_planned and be_planned.get("container_port"))
                    else next(
                        (int(p) for p in (be_svc.ports or []) if 1 <= int(p) <= 65535),
                        8000,
                    )
                )
                backend_proxy_target = f"http://{be_clean}:{be_port}"
        skipped: list[dict[str, str]] = []

        for svc in previewable_bp_services:
            norm_root = (svc.app_root or ".").strip("/")
            clean_name = re.sub(r"[^A-Za-z0-9_-]+", "-", (svc.name or "app").strip()).strip("-_")[:49] or "app"
            if (clean_name.lower(), norm_root) in running_keys or norm_root in running_roots:
                continue

            planned_svc = (
                planned_by_key.get((clean_name.lower(), norm_root))
                or planned_by_key.get(((svc.name or "").strip().lower(), norm_root))
                or planned_by_root.get(norm_root)
            )
            if planned_svc and planned_svc.get("start_command"):
                chosen_cmd = str(planned_svc["start_command"]).strip()
                if planned_svc.get("container_port"):
                    port = int(planned_svc["container_port"])
            else:
                # Pick best startup command (start -> dev -> run -> first)
                chosen_cmd = None
                for preferred_stage in ("start", "dev", "run"):
                    match = next(
                        (c.command for c in svc.startup_commands if (c.stage or "").lower() == preferred_stage and (c.command or "").strip()),
                        None,
                    )
                    if match:
                        chosen_cmd = match.strip()
                        break
                if not chosen_cmd:
                    chosen_cmd = next(
                        ((c.command or "").strip() for c in svc.startup_commands if (c.command or "").strip()),
                        None,
                    )
            if not chosen_cmd:
                skipped.append({"service": clean_name, "reason": "No startup command detected."})
                continue

            try:
                rt_key, _profile = resolve_runtime_profile(svc.runtime)
            except ValidationError:
                skipped.append({"service": clean_name, "reason": f"Unsupported runtime '{svc.runtime}'."})
                continue

            if not (planned_svc and planned_svc.get("container_port")):
                port = next(
                    (int(p) for p in (svc.ports or []) if 1 <= int(p) <= 65535),
                    _default_ports.get(rt_key, 3000),
                )
            root_obj = next(
                (r for r in bp.application_roots if r.path == svc.app_root),
                None,
            )
            frameworks = list(root_obj.frameworks) if (root_obj and root_obj.frameworks) else []
            fw = frameworks[0] if frameworks else None

            pkg_key = f"{norm_root}/package.json" if norm_root else "package.json"
            pkg_text = files.get(pkg_key) or files.get("package.json") if rt_key in ("node", "javascript") else None
            chosen_cmd = _normalize_preview_command(
                chosen_cmd,
                port=port,
                frameworks=frameworks,
                pkg_json_text=pkg_text,
            )
            # Prepend dependency installation command so fresh containers don't fail with missing uvicorn/vite
            deps = (planned_svc or {}).get("dependencies") or {}
            install_cmd = (deps.get("install_command") or "").strip()
            if install_cmd and "&&" not in chosen_cmd:
                chosen_cmd = f"{install_cmd} && {chosen_cmd}"
            extra_env = dict((planned_svc or {}).get("safe_env") or {})
            if (
                backend_proxy_target
                and svc.project_type == "frontend"
                and rt_key in ("node", "javascript")
            ):
                extra_env.setdefault("VITE_API_PROXY_TARGET", backend_proxy_target)

            if not docker_available:
                skipped.append({
                    "service": clean_name,
                    "reason": "Docker is not currently available on the backend host.",
                })
                continue

            try:
                pending = await service_manager.start_service(
                    db,
                    ws=ws,
                    user_id=user_id,
                    service_name=clean_name,
                    command=chosen_cmd,
                    runtime=rt_key,
                    subdir=svc.app_root or ".",
                    container_port=port,
                    allow_inter_service_network=multi_service,
                    allow_outbound_network=True,
                    allow_loopback_preview=True,
                    extra_env=extra_env,
                    approved=False,
                )
            except ValidationError as exc:
                skipped.append({"service": clean_name, "reason": exc.message})
                continue

            card = PreviewInfo(
                service_id=pending["id"],
                workspace_id=ws.id,
                service_name=pending["service_name"],
                app_root=pending.get("subdir") or svc.app_root or ".",
                project_type=svc.project_type,
                runtime=pending.get("runtime") or rt_key,
                framework=fw,
                status=pending.get("status") or "awaiting_approval",
                health_status=pending.get("health_status") or "unknown",
                verified=False,
                preview_url=None,
                container_port=pending.get("container_port") or port,
                error_message="Click 'Approve & Run' to start this service and open its clickable live preview link.",
                command=pending.get("command") or chosen_cmd,
                command_hash=pending.get("command_hash"),
                allow_inter_service_network=bool(pending.get("allow_inter_service_network")),
                allow_outbound_network=bool(pending.get("allow_outbound_network", True)),
                allow_loopback_preview=bool(pending.get("allow_loopback_preview", True)),
                extra_env=dict(pending.get("extra_env") or extra_env),
            ).model_dump()
            cards.append(card)

        return {
            "docker_available": docker_available,
            "previews": cards,
            "skipped": skipped,
        }

    async def proxy_request(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        service_id: str,
        method: str,
        raw_path: str,
        query_string: str = "",
        headers: Optional[dict[str, str]] = None,
        body: bytes = b"",
        forward_auth_header: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        svc_id = validate_safe_id(service_id, "service_id")
        safe_path = validate_proxy_path(raw_path)

        row = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.id == svc_id,
                WorkspaceServiceInstance.workspace_id == ws_id,
                WorkspaceServiceInstance.user_id == user_id,
            )
            .first()
        )
        if not row:
            raise NotFoundError("Preview service not found.")
        if row.status != "running":
            raise ValidationError(f"Preview unavailable: service is {row.status}.")
        if not row.allow_loopback_preview or not row.host_port or not (1 <= int(row.host_port) <= 65535):
            raise ValidationError("Preview routing is not enabled for this service.")

        # Target strictly hardcoded to 127.0.0.1:<registered_host_port>
        target_url = f"http://127.0.0.1:{int(row.host_port)}{safe_path}"
        if query_string:
            target_url = f"{target_url}?{query_string}"

        # Only forward the app's own Authorization header when the Ascen proxy itself
        # authenticated via the HttpOnly preview session cookie (never leak Ascen's JWT).
        drop_headers = (
            _HOP_BY_HOP_HEADERS - {"authorization"}
            if forward_auth_header
            else _HOP_BY_HOP_HEADERS
        )
        fwd_headers = {
            k: v for k, v in (headers or {}).items()
            if k.lower() not in drop_headers
        }

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=3.0),
            follow_redirects=False,
        ) as client:
            req_content = body if body else None
            last_exc: Optional[Exception] = None
            resp = None
            for _ in range(2):
                try:
                    resp = await client.request(
                        method=method.upper(),
                        url=target_url,
                        headers=fwd_headers,
                        content=req_content,
                    )
                    break
                except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                    last_exc = exc
                    await asyncio.sleep(0.15)
                except httpx.HTTPError as exc:
                    raise ValidationError(f"Preview upstream error ({type(exc).__name__}).")
            if resp is None:
                raise ValidationError(f"Preview upstream unavailable ({type(last_exc).__name__}).")

        out_headers: dict[str, str] = {}
        content_type = ""
        for k, v in resp.headers.items():
            kl = k.lower()
            if kl in _HOP_BY_HOP_HEADERS or kl == "set-cookie":
                continue
            if kl == "location" and v.startswith(("http://", "https://", "//")):
                # Never allow container redirects to escape to external/host origins
                continue
            if kl == "content-type":
                content_type = v
            out_headers[k] = v
        raw_body = resp.content[:_MAX_PROXY_RESPONSE_BYTES]
        peer_rows = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.workspace_id == ws_id,
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.status == "running",
                WorkspaceServiceInstance.allow_loopback_preview == True,  # noqa: E712
                WorkspaceServiceInstance.id != svc_id,
            )
            .all()
        )
        peer_map = {
            int(pr.container_port): self._build_preview_url(ws_id, pr.id)
            for pr in peer_rows
            if pr.container_port
        }
        rewritten = _rewrite_preview_payload(
            raw_body,
            content_type,
            self._build_preview_url(ws_id, svc_id),
            peer_port_map=peer_map,
        )
        return int(resp.status_code), out_headers, rewritten

    async def proxy_live_port_request(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        container_port: int,
        method: str,
        raw_path: str,
        query_string: str = "",
        headers: Optional[dict[str, str]] = None,
        body: bytes = b"",
        forward_auth_header: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        ws_id = validate_safe_id(workspace_id, "workspace_id")
        port = int(container_port)
        safe_path = validate_proxy_path(raw_path)
        _source_kind, host_port, _target_id = self.resolve_live_port_target(
            db, user_id=user_id, workspace_id=ws_id, container_port=port
        )

        # Target strictly hardcoded to 127.0.0.1:<registered_host_port>
        target_url = f"http://127.0.0.1:{int(host_port)}{safe_path}"
        if query_string:
            target_url = f"{target_url}?{query_string}"

        drop_headers = (
            _HOP_BY_HOP_HEADERS - {"authorization"}
            if forward_auth_header
            else _HOP_BY_HOP_HEADERS
        )
        fwd_headers = {
            k: v for k, v in (headers or {}).items()
            if k.lower() not in drop_headers
        }

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=3.0),
            follow_redirects=False,
        ) as client:
            req_content = body if body else None
            last_exc: Optional[Exception] = None
            resp = None
            for _ in range(2):
                try:
                    resp = await client.request(
                        method=method.upper(),
                        url=target_url,
                        headers=fwd_headers,
                        content=req_content,
                    )
                    break
                except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                    last_exc = exc
                    await asyncio.sleep(0.15)
                except httpx.HTTPError as exc:
                    raise ValidationError(f"Preview upstream error ({type(exc).__name__}).")
            if resp is None:
                raise ValidationError(f"Preview upstream unavailable ({type(last_exc).__name__}).")

        out_headers: dict[str, str] = {}
        content_type = ""
        for k, v in resp.headers.items():
            kl = k.lower()
            if kl in _HOP_BY_HOP_HEADERS or kl == "set-cookie":
                continue
            if kl == "location" and v.startswith(("http://", "https://", "//")):
                continue
            if kl == "content-type":
                content_type = v
            out_headers[k] = v
        raw_body = resp.content[:_MAX_PROXY_RESPONSE_BYTES]
        peer_rows = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.workspace_id == ws_id,
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.status == "running",
                WorkspaceServiceInstance.allow_loopback_preview == True,  # noqa: E712
                WorkspaceServiceInstance.container_port != port,
            )
            .all()
        )
        peer_map = {
            int(pr.container_port): self._build_live_port_url(ws_id, int(pr.container_port))
            for pr in peer_rows
            if pr.container_port
        }
        rewritten = _rewrite_preview_payload(
            raw_body,
            content_type,
            self._build_live_port_url(ws_id, port),
            peer_port_map=peer_map,
        )
        return int(resp.status_code), out_headers, rewritten


preview_manager = PreviewManager()
