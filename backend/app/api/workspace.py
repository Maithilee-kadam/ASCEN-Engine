"""Code Workspace API router aggregator & background agent runner.

All non-agent routes live in focused sub-routers under ``app.api.workspace_routes``:
- core: workspace CRUD, uploads, git-status, ZIP download
- files: file read/write/rename/delete, search, multi-file upload
- chats: workspace conversation history CRUD
- intelligence: summary, API map, related files, universal analyze & blueprint
- changes: synchronous edit, staged change apply/reject/undo
- terminal: isolated Docker terminal runtimes, history, run, cancel
- runtime: verify, runtimes, pull approvals, Docker service lifecycle
- previews: live preview discovery, verification, session cookies, proxy

The background agent runner and patchable module attributes (``_ACTIVE_WORKSPACE_RUNS``,
``_run_workspace_agent_bg``, ``coding_agent_loop``, ``task_event_bus``, ``SessionLocal``)
remain exported here so existing integrations and tests continue working seamlessly.
"""

import asyncio
import re
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.agent.coding_loop import (
    _CONTINUABLE_STOP_REASONS,
    _can_continue_task,
    coding_agent_loop,
)
from app.api._refs import validate_conversation_ref as _validate_conversation_ref
from app.api.workspace_routes import (
    changes as changes_routes,
    chats as chats_routes,
    core as core_routes,
    files as files_routes,
    intelligence as intelligence_routes,
    previews as previews_routes,
    runtime as runtime_routes,
    terminal as terminal_routes,
)
from app.core.config import get_settings
from app.core.exceptions import AscenException, NotFoundError
from app.core.logging import logger, redact_secrets
from app.database.models import CodeWorkspace, FileRecord, Task, User
from app.database.session import SessionLocal, get_db
from app.router.quota import quota_tracker
from app.sandbox.docker_runner import docker_runner
from app.sandbox.execution_planner import prepare_execution_plan
from app.sandbox.preview_manager import preview_manager
from app.sandbox.service_manager import service_manager
from app.schemas.blueprint import ProjectExecutionBlueprint
from app.schemas.preview import PreviewInfo
from app.schemas.workspace import (
    WorkspaceAiActionRequest,
    WorkspaceEditRequest,
    WorkspaceSummaryResponse,
)
from app.security.dependencies import get_current_user
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import sanitize_log_path, utcnow_iso, workspace_service
from app.tasks.events import task_event_bus
from app.tasks.manager import task_manager

router = APIRouter(prefix="/workspaces", tags=["Code Workspace"])


@router.get("", response_model=list[WorkspaceSummaryResponse])
def list_workspaces(
    conversation_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(CodeWorkspace).filter(CodeWorkspace.user_id == current_user.id)
    if conversation_id:
        q = q.filter(CodeWorkspace.conversation_id == conversation_id)
    rows = q.order_by(CodeWorkspace.updated_at.desc()).all()
    return [WorkspaceSummaryResponse(**workspace_service.serialize_summary(r)) for r in rows]


# Mount focused sub-routers under /api/v1/workspaces (preserving exact URL contracts)
router.include_router(core_routes.router)
router.include_router(files_routes.router)
router.include_router(chats_routes.router)
router.include_router(intelligence_routes.router)
router.include_router(changes_routes.router)
router.include_router(terminal_routes.router)
router.include_router(runtime_routes.router)
router.include_router(previews_routes.router)

# Tracks active background agent runs per workspace to avoid concurrent edit races
_ACTIVE_WORKSPACE_RUNS: dict[str, str] = {}
_BACKGROUND_TASKS: set[asyncio.Task] = set()

_RUN_PROJECT_RE = re.compile(
    r"^\s*(?:now\s+)?(?:run|start|preview|launch)\s+(?:(?:this|the|my|our)\s+)?(?:project|app|application|program|server)\b",
    re.IGNORECASE,
)

_STOP_PROJECT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:stop|halt|kill|shut\s*down|tear\s*down)\s+(?:it|all|(?:this|the|my|our)\s+(?:project|app|application|server|servers|service|services|containers?|preview|previews))(?:\s+please|\s+now)?\s*[.!?]*\s*$",
    re.IGNORECASE,
)


async def _handle_stop_project_chat_intent(
    db: Session,
    *,
    ws: CodeWorkspace,
    user_id: str,
    task_obj: Task,
    chat_id: Optional[str],
) -> None:
    """Deterministically stops active workspace Docker services instead of letting the LLM hallucinate."""
    active_services = [
        s for s in service_manager.list_services(db, user_id=user_id, workspace_id=ws.id)
        if s.get("status") in ("starting", "running", "awaiting_approval")
    ]
    stopped_names: list[str] = []
    errors_out: list[str] = []
    for svc in active_services:
        try:
            await service_manager.stop_service(
                db, user_id=user_id, workspace_id=ws.id, service_id=svc["id"]
            )
            stopped_names.append(svc.get("service_name") or svc["id"][:8])
        except Exception as exc:
            errors_out.append(f"{svc.get('service_name') or svc['id'][:8]}: {exc}")

    if stopped_names:
        msg = f"Stopped {len(stopped_names)} workspace service(s): {', '.join(stopped_names)}."
    elif errors_out:
        msg = f"Could not stop workspace service(s): {'; '.join(errors_out[:5])}"
    else:
        msg = "No running or pending workspace services were found to stop."
    if stopped_names and errors_out:
        msg += f"\nIssues: {'; '.join(errors_out[:5])}"

    hist = list(ws.conversation_history_json or [])
    hist.append({
        "role": "assistant",
        "content": msg,
        "changed_files": [],
        "status": "completed",
        "task_id": task_obj.id,
        "ts": utcnow_iso(),
    })
    ws.conversation_history_json = hist
    workspace_service.sync_active_chat(db, ws, chat_id=chat_id, last_task_id=task_obj.id, commit=False)
    db.commit()
    await task_manager.update_status(db, task_obj, "completed", event_message=msg)
    try:
        await task_event_bus.broadcast(
            user_id,
            "agent_completed",
            {
                "workspace_id": ws.id,
                "task_id": task_obj.id,
                "chat_id": chat_id,
                "status": "completed",
                "summary": msg,
            },
        )
    except Exception:
        pass


async def _handle_run_project_chat_intent(
    db: Session,
    *,
    ws: CodeWorkspace,
    user_id: str,
    task_obj: Task,
    chat_id: Optional[str],
) -> None:
    """Handles 'Run this project' in AI Agent Chat using Layer 1 -> Layer 2 -> Phase 3."""
    files, _ = workspace_service.read_files_for_detection(ws)
    avail = await docker_runner.detect_availability_async()
    local_images = await docker_runner.list_local_images_async() if avail.get("available") else set()
    report = analyze_project_universal(
        files, project_name=ws.name, workspace_id=ws.id, local_images=local_images
    )
    bp = ProjectExecutionBlueprint(**report["execution_blueprint"])
    plan = prepare_execution_plan(bp, files, local_images=local_images)
    preview_res = await preview_manager.discover_and_verify_previews(db, ws, user_id)

    from app.database.models import WorkspaceFileVersion

    latest_edits = (
        db.query(WorkspaceFileVersion.file_path, WorkspaceFileVersion.created_at)
        .filter(WorkspaceFileVersion.workspace_id == ws.id)
        .order_by(WorkspaceFileVersion.created_at.desc())
        .limit(100)
        .all()
    )

    def _service_has_newer_edits(svc_row: dict) -> bool:
        started_raw = svc_row.get("started_at")
        if not started_raw or not latest_edits:
            return False
        try:
            from datetime import datetime, timezone
            started_dt = datetime.fromisoformat(str(started_raw).replace("Z", "+00:00"))
            if started_dt.tzinfo is None:
                started_dt = started_dt.replace(tzinfo=timezone.utc)
        except Exception:
            return False
        subdir = str(svc_row.get("subdir") or ".").replace("\\", "/").strip("/")
        prefix = "" if subdir in ("", ".") else f"{subdir}/"
        for fpath, fts in latest_edits:
            if not fts:
                continue
            edit_dt = fts if fts.tzinfo is not None else fts.replace(tzinfo=timezone.utc)
            if edit_dt <= started_dt:
                break
            norm_fp = str(fpath or "").replace("\\", "/").lstrip("/")
            if not prefix or norm_fp.startswith(prefix):
                return True
        return False

    all_active_services = [
        s for s in service_manager.list_services(db, user_id=user_id, workspace_id=ws.id)
        if s.get("status") in ("starting", "running")
    ]
    # Reconcile stale running service rows that have no published host_port
    # (e.g. interrupted restart or retried with allow_loopback_preview=False)
    # so they never block fresh live preview approval cards.
    running_services: list[dict] = []
    for svc_row in all_active_services:
        if (
            svc_row.get("status") == "running"
            and not svc_row.get("host_port")
        ):
            try:
                await service_manager.stop_service(
                    db, user_id=user_id, workspace_id=ws.id, service_id=svc_row["id"]
                )
            except Exception as exc:
                logger.warning(f"Cleanup of stale preview service {svc_row.get('id')} skipped: {exc}")
            continue
        running_services.append(svc_row)

    restarted_names: list[str] = []
    if avail.get("available"):
        for rsvc in running_services:
            if rsvc.get("status") == "running" and _service_has_newer_edits(rsvc):
                try:
                    await service_manager.restart_service(
                        db,
                        user_id=user_id,
                        workspace_id=ws.id,
                        service_id=rsvc["id"],
                    )
                    restarted_names.append(rsvc["service_name"])
                except Exception as exc:
                    logger.warning(f"Auto-restart on run-project failed for {rsvc.get('service_name')}: {exc}")

    if restarted_names:
        preview_res = await preview_manager.discover_and_verify_previews(db, ws, user_id)

    preview_cards: list[dict] = [p.model_dump() for p in preview_res.previews]
    verified_keys = {
        (p.get("service_name"), p.get("app_root"))
        for p in preview_cards
    }
    for s in running_services:
        s_key = (s["service_name"], s["subdir"])
        if s.get("status") == "starting" and s_key not in verified_keys:
            root_obj = next((r for r in bp.application_roots if r.path == s["subdir"]), None)
            fw = root_obj.frameworks[0] if (root_obj and root_obj.frameworks) else None
            preview_cards.append(PreviewInfo(
                service_id=s["id"],
                workspace_id=ws.id,
                service_name=s["service_name"],
                app_root=s["subdir"],
                project_type=(root_obj.project_type if root_obj else "web"),
                runtime=s["runtime"],
                framework=fw,
                status=s["status"],
                health_status=s.get("health_status", "unknown"),
                verified=False,
                preview_url=None,
                container_port=s.get("container_port"),
                error_message="Starting isolated Docker container…",
                command=s.get("command"),
                command_hash=s.get("command_hash"),
                allow_inter_service_network=bool(s.get("allow_inter_service_network")),
                allow_outbound_network=bool(s.get("allow_outbound_network")),
                allow_loopback_preview=bool(s.get("allow_loopback_preview")),
                extra_env=s.get("extra_env") or {},
            ).model_dump())
            verified_keys.add(s_key)
    existing_active = verified_keys | {
        (s["service_name"], s["subdir"])
        for s in running_services
        if s.get("status") in ("starting", "running")
    }

    pending_count = 0
    errors_out: list[str] = list(plan.get("errors") or [])
    skipped_services: list[str] = []
    if avail.get("available"):
        planned_services = list(plan.get("services") or [])
        # Prepare non-frontend services (db/backend) before frontend so approval cards follow startup order
        planned_services.sort(key=lambda s: 1 if s.get("project_type") == "frontend" else 0)
        be_planned = next(
            (
                s for s in planned_services
                if s.get("project_type") == "backend"
                and s.get("service_name")
                and s.get("container_port")
            ),
            None,
        )
        backend_proxy_target = (
            f"http://{be_planned['service_name']}:{int(be_planned['container_port'])}"
            if be_planned is not None
            else None
        )
        for svc in planned_services:
            if not svc.get("executable") or not svc.get("preview_supported") or not svc.get("start_command"):
                svc_label = svc.get("service_name") or svc.get("app_root") or "service"
                if not svc.get("executable"):
                    reason = "not executable"
                elif not svc.get("start_command"):
                    reason = "no start command detected"
                elif not svc.get("container_port"):
                    reason = "no container port detected"
                else:
                    reason = f"live preview not supported for {svc.get('project_type', 'unknown')}"
                skipped_services.append(f"{svc_label} ({reason})")
                continue
            key = (svc["service_name"], svc["app_root"])
            if key in existing_active:
                continue
            deps = svc.get("dependencies") or {}
            cmd = svc["start_command"]
            if deps.get("install_command") and deps.get("requires_network_approval"):
                cmd = f"{deps['install_command']} && {cmd}"
            svc_extra_env = dict(svc.get("safe_env") or {})
            if (
                backend_proxy_target
                and svc.get("project_type") == "frontend"
                and svc.get("runtime") in ("node", "javascript")
            ):
                svc_extra_env.setdefault("VITE_API_PROXY_TARGET", backend_proxy_target)
            try:
                pending = await service_manager.start_service(
                    db,
                    ws=ws,
                    user_id=user_id,
                    service_name=svc["service_name"],
                    subdir=svc["app_root"],
                    runtime=svc["runtime"],
                    command=cmd,
                    container_port=svc.get("container_port"),
                    allow_inter_service_network=True,
                    allow_outbound_network=True,
                    allow_loopback_preview=True,
                    extra_env=svc_extra_env,
                    approved=False,
                )
                pending_count += 1
                root_obj = next((r for r in bp.application_roots if r.path == svc["app_root"]), None)
                fw = root_obj.frameworks[0] if (root_obj and root_obj.frameworks) else None
                preview_cards.append(PreviewInfo(
                    service_id=pending["id"],
                    workspace_id=ws.id,
                    service_name=pending["service_name"],
                    app_root=pending["subdir"],
                    project_type=svc.get("project_type", "web"),
                    runtime=pending["runtime"],
                    framework=fw,
                    status=pending["status"],
                    health_status=pending.get("health_status", "unknown"),
                    verified=False,
                    preview_url=None,
                    container_port=pending.get("container_port"),
                    error_message="Approval required to start isolated Docker container.",
                    command=pending["command"],
                    command_hash=pending["command_hash"],
                    allow_inter_service_network=True,
                    allow_outbound_network=True,
                    allow_loopback_preview=True,
                    extra_env=svc_extra_env,
                ).model_dump())
            except Exception as exc:
                errors_out.append(f"{svc['service_name']}: {exc}")

    verified_count = sum(1 for p in preview_cards if p.get("verified"))
    lines: list[str] = [
        f"**Project Analysis (`{bp.detected_project_type}`)**",
        f"- **Startup order**: {', '.join(plan['startup_order']) or 'none'}",
    ]
    if restarted_names:
        lines.append(
            f"- **Reloaded Updated Service(s)**: {', '.join(restarted_names)} restarted to pick up your latest applied code changes."
        )
    if verified_count:
        lines.append(f"- **Verified Live Previews**: {verified_count} active service(s) verified.")
    if pending_count:
        lines.append(
            f"- **Pending Container Approvals**: {pending_count} service(s) prepared in startup order. "
            "Click **Approve & Run** on each service card below to start it in an isolated Docker container."
        )
    elif not verified_count and not avail.get("available"):
        lines.append(
            f"- **Execution Status**: Docker sandbox is unavailable (`{avail.get('reason', 'static_only')}`). "
            "No live preview URL can be generated without an isolated Docker container."
        )
    if skipped_services:
        lines.append(
            f"- **Skipped Service(s)**: {'; '.join(skipped_services)}."
        )
    if errors_out:
        lines.append(f"- **Issues**: {'; '.join(errors_out[:5])}")

    hist = list(ws.conversation_history_json or [])
    hist.append({
        "role": "assistant",
        "content": "\n".join(lines),
        "changed_files": [],
        "previews": preview_cards,
        "execution_plan": plan,
        "status": "completed",
        "task_id": task_obj.id,
        "ts": utcnow_iso(),
    })
    ws.conversation_history_json = hist
    workspace_service.sync_active_chat(db, ws, chat_id=chat_id, last_task_id=task_obj.id, commit=False)
    db.commit()
    await task_manager.update_status(db, task_obj, "completed", event_message="Project run & preview check completed.")
    try:
        await task_event_bus.broadcast(
            user_id,
            "agent_completed",
            {
                "workspace_id": ws.id,
                "task_id": task_obj.id,
                "chat_id": chat_id,
                "status": "completed",
                "summary": "Project run & preview check completed.",
            },
        )
    except Exception:
        pass


def _safe_workspace_agent_error(exc: Exception) -> str:
    """Builds a safe, user-facing error message without leaking secrets or full host paths."""
    exc_type = type(exc).__name__
    if isinstance(exc, OSError):
        reason = redact_secrets(str(getattr(exc, "strerror", "") or "file system access failed"))
        win_err = getattr(exc, "winerror", None)
        code_suffix = f" [WinError {win_err}]" if win_err is not None else ""
        return f"Workspace file access error ({exc_type}{code_suffix}): {reason}"
    raw = redact_secrets(str(exc))
    raw = re.sub(r"[A-Za-z]:\\[^\s\"'<>|]+", "<workspace-path>", raw)
    raw = re.sub(r"/(?:home|Users|var|etc|opt|srv|app|tmp)/[^\s\"'<>|]+", "<path>", raw)
    raw = " ".join(raw.split())[:220]
    if raw:
        return f"Coding agent error ({exc_type}): {raw}"
    return f"An unexpected error occurred while running the coding agent ({exc_type})."


def _resolve_workspace_image_attachments(
    db: Session,
    user_id: str,
    attachment_ids: Optional[list[str]],
) -> tuple[list[FileRecord], list[dict]]:
    """Resolves user-owned uploaded image files (e.g. pasted/uploaded screenshots) preserving order."""
    if not attachment_ids:
        return [], []
    dedup_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in attachment_ids:
        fid = str(raw_id or "").strip()
        if fid and fid not in seen:
            seen.add(fid)
            dedup_ids.append(fid)
    if not dedup_ids:
        return [], []
    rows = (
        db.query(FileRecord)
        .filter(
            FileRecord.id.in_(dedup_ids),
            FileRecord.user_id == user_id,
        )
        .all()
    )
    by_id = {r.id: r for r in rows}
    ordered: list[FileRecord] = []
    meta: list[dict] = []
    for fid in dedup_ids:
        rec = by_id.get(fid)
        if not rec:
            continue
        mime = (rec.mime_type or "").split(";", 1)[0].strip().lower()
        if not mime.startswith("image/"):
            continue
        ordered.append(rec)
        meta.append({
            "type": "image",
            "file_id": rec.id,
            "name": rec.original_name,
            "mime_type": mime,
            "size_bytes": rec.size_bytes,
            "url": f"/api/v1/files/{rec.id}/download",
        })
    return ordered, meta


async def _run_workspace_agent_bg(
    *,
    workspace_id: str,
    user_id: str,
    task_id: str,
    instruction: str,
    active_file: Optional[str],
    attached_paths: list[str],
    attachment_ids: Optional[list[str]] = None,
    chat_id: Optional[str] = None,
    resume: bool = False,
) -> None:
    db = SessionLocal()
    operation = "load_workspace"
    ws_files_dir = None
    try:
        ws = workspace_service.get_user_workspace(db, user_id, workspace_id)
        try:
            ws_files_dir = workspace_service.get_files_dir(user_id, workspace_id)
        except Exception:
            ws_files_dir = None
        task_obj = task_manager.get_task(db, user_id, task_id)
        if not resume and _STOP_PROJECT_RE.match(instruction or ""):
            operation = "stop_project_intent"
            await _handle_stop_project_chat_intent(
                db, ws=ws, user_id=user_id, task_obj=task_obj, chat_id=chat_id
            )
            return
        if not resume and _RUN_PROJECT_RE.match(instruction or ""):
            operation = "run_project_intent"
            await _handle_run_project_chat_intent(
                db, ws=ws, user_id=user_id, task_obj=task_obj, chat_id=chat_id
            )
            return
        operation = "coding_agent_loop"
        await coding_agent_loop.run(
            db,
            ws=ws,
            user_id=user_id,
            instruction=instruction,
            active_file=active_file,
            attached_paths=attached_paths,
            attachment_ids=attachment_ids,
            existing_task=task_obj,
            chat_id=chat_id,
        )
    except AscenException:
        pass
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        err_path = sanitize_log_path(getattr(exc, "filename", None), ws_files_dir) if isinstance(exc, OSError) else "<none>"
        err_msg = _safe_workspace_agent_error(exc)
        logger.exception(
            "Unexpected workspace agent error "
            f"[ws={workspace_id[:8]} task={task_id[:8]} op={operation} path={err_path}]: "
            f"{type(exc).__name__}: {redact_secrets(err_msg)}"
        )
        safe_msg = err_msg
        resumable = False
        try:
            db.rollback()
            task_obj = (
                db.query(Task)
                .filter(Task.id == task_id, Task.user_id == user_id)
                .first()
            )
            if task_obj is not None:
                resumable = bool(task_obj.checkpoint_json) and (task_obj.context_json or {}).get("mode") == "iterative_coding_loop"
                if task_obj.status not in ("completed", "failed", "cancelled"):
                    await task_manager.update_status(
                        db,
                        task_obj,
                        "failed",
                        error_message=safe_msg,
                        event_message=safe_msg,
                    )
            ws_row = (
                db.query(CodeWorkspace)
                .filter(CodeWorkspace.id == workspace_id, CodeWorkspace.user_id == user_id)
                .first()
            )
            if ws_row is not None:
                target_chat_id = chat_id or ws_row.active_chat_id
                target_chat = None
                if target_chat_id:
                    try:
                        target_chat = workspace_service.get_workspace_chat(db, ws_row, target_chat_id)
                    except Exception:
                        target_chat = None
                if target_chat is None:
                    target_chat = workspace_service.ensure_active_chat(db, ws_row)
                hist = list(
                    ws_row.conversation_history_json
                    if ws_row.active_chat_id == target_chat.id
                    else (target_chat.messages_json or [])
                )
                already_recorded = any(
                    isinstance(m, dict) and m.get("role") == "assistant" and m.get("task_id") == task_id
                    for m in hist[-5:]
                )
                if not already_recorded:
                    hist.append({
                        "role": "assistant",
                        "content": safe_msg,
                        "changed_files": [],
                        "status": "error",
                        "task_id": task_id,
                        "ts": utcnow_iso(),
                    })
                    if ws_row.active_chat_id == target_chat.id:
                        ws_row.conversation_history_json = list(hist)
                    workspace_service.sync_active_chat(
                        db,
                        ws_row,
                        chat_id=target_chat.id,
                        messages=hist,
                        last_task_id=task_id,
                        commit=True,
                    )
        except Exception as db_exc:
            logger.exception(
                f"Failed to persist terminal failed status [ws={workspace_id[:8]} task={task_id[:8]} op={operation}]: "
                f"{type(db_exc).__name__}: {redact_secrets(str(db_exc))}"
            )
        try:
            err_payload = {
                "workspace_id": workspace_id,
                "task_id": task_id,
                "error": "internal_error",
                "message": safe_msg,
                "resumable": resumable,
            }
            if chat_id:
                err_payload["chat_id"] = chat_id
            await task_event_bus.broadcast(user_id, "agent_error", err_payload)
        except Exception:
            pass
    finally:
        if _ACTIVE_WORKSPACE_RUNS.get(workspace_id) == task_id:
            _ACTIVE_WORKSPACE_RUNS.pop(workspace_id, None)
        db.close()


@router.get("/{workspace_id}/agent/runs")
def list_workspace_agent_runs(
    workspace_id: str,
    limit: int = Query(default=20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    rows = (
        db.query(Task)
        .filter(Task.user_id == current_user.id)
        .order_by(Task.created_at.desc())
        .limit(100)
        .all()
    )
    runs = []
    for t in rows:
        ctx = t.context_json or {}
        if ctx.get("workspace_id") != ws.id:
            continue
        cp = t.checkpoint_json or {}
        stop_reason = cp.get("stop_reason") or ctx.get("stop_reason")
        if t.status in ("cancelled", "failed") and ctx.get("mode") == "iterative_coding_loop":
            if ctx.get("continued_by_task_id") or stop_reason == "daily_user_tokens":
                is_resumable = False
            elif stop_reason in _CONTINUABLE_STOP_REASONS:
                is_resumable = _can_continue_task(t, stop_reason=stop_reason)
            else:
                is_resumable = True
        else:
            is_resumable = False
        runs.append(
            {
                "id": t.id,
                "title": t.title,
                "description": (t.description or "")[:200],
                "status": t.status,
                "progress": t.progress,
                "ai_action": ctx.get("ai_action"),
                "resumable": is_resumable,
                "stop_reason": stop_reason,
                "parent_task_id": ctx.get("parent_task_id"),
                "continuation_index": int(ctx.get("continuation_index") or 0),
                "continued_by_task_id": ctx.get("continued_by_task_id"),
                "error_message": t.error_message,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            }
        )
        if len(runs) >= limit:
            break
    return {"workspace_id": ws.id, "runs": runs}


@router.post("/{workspace_id}/agent/run", status_code=status.HTTP_202_ACCEPTED)
async def run_workspace_agent(
    workspace_id: str,
    payload: WorkspaceEditRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    if workspace_id in _ACTIVE_WORKSPACE_RUNS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An AI agent task is already running on this workspace. Wait or stop it first.",
        )

    if payload.chat_id:
        active_chat = workspace_service.activate_workspace_chat(db, ws, payload.chat_id)
    else:
        active_chat = workspace_service.ensure_active_chat(db, ws)

    image_files, image_attachments_meta = _resolve_workspace_image_attachments(
        db, current_user.id, payload.attachment_ids
    )
    resolved_attachment_ids = [f.id for f in image_files]

    task_context = {"workspace_id": ws.id, "chat_id": active_chat.id, "mode": "iterative_coding_loop"}
    if resolved_attachment_ids:
        task_context["attachment_ids"] = resolved_attachment_ids

    task = task_manager.create_task(
        db,
        user_id=current_user.id,
        title=f"Agent: {ws.name[:55]}",
        description=payload.instruction.strip()[:500],
        task_type="code",
        priority=1,
        conversation_id=ws.conversation_id,
        context_json=task_context,
    )
    hist = list(ws.conversation_history_json or [])
    user_entry = {
        "role": "user",
        "content": payload.instruction.strip(),
        "attached_paths": list(payload.attached_paths or []),
        "changed_files": [],
        "status": "sent",
        "task_id": task.id,
        "ts": utcnow_iso(),
    }
    if image_attachments_meta:
        user_entry["attachments"] = image_attachments_meta
    hist.append(user_entry)
    ws.conversation_history_json = hist
    workspace_service.sync_active_chat(db, ws, chat_id=active_chat.id, last_task_id=task.id, commit=False)
    db.commit()

    _ACTIVE_WORKSPACE_RUNS[workspace_id] = task.id
    bg = asyncio.create_task(
        _run_workspace_agent_bg(
            workspace_id=ws.id,
            user_id=current_user.id,
            task_id=task.id,
            instruction=payload.instruction.strip(),
            active_file=payload.active_file,
            attached_paths=list(payload.attached_paths or []),
            attachment_ids=resolved_attachment_ids or None,
            chat_id=active_chat.id,
            resume=False,
        )
    )
    _BACKGROUND_TASKS.add(bg)
    bg.add_done_callback(_BACKGROUND_TASKS.discard)
    return {"workspace_id": ws.id, "chat_id": active_chat.id, "task_id": task.id, "status": "running"}


@router.post("/{workspace_id}/agent/{task_id}/cancel")
async def cancel_workspace_agent(
    workspace_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    task = task_manager.get_task(db, current_user.id, task_id)
    if (task.context_json or {}).get("workspace_id") not in (None, ws.id):
        raise NotFoundError("Task does not belong to this workspace.")
    cancelled = await task_manager.cancel_task(db, current_user.id, task_id)
    return {"workspace_id": ws.id, "task_id": cancelled.id, "status": cancelled.status}


@router.post("/{workspace_id}/agent/{task_id}/resume", status_code=status.HTTP_202_ACCEPTED)
async def resume_workspace_agent(
    workspace_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    task = task_manager.get_task(db, current_user.id, task_id)
    if (task.context_json or {}).get("workspace_id") not in (None, ws.id):
        raise NotFoundError("Task does not belong to this workspace.")
    if task.status not in ("cancelled", "failed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task cannot be resumed from status '{task.status}'.",
        )
    if (task.context_json or {}).get("mode") != "iterative_coding_loop":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Task does not support checkpoint resume.",
        )
    if ws.id in _ACTIVE_WORKSPACE_RUNS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An AI agent task is already running on this workspace.",
        )

    cp = dict(task.checkpoint_json or {})
    ctx = dict(task.context_json or {})
    stop_reason = str(cp.get("stop_reason") or ctx.get("stop_reason") or "")
    chat_id = ctx.get("chat_id") or ws.active_chat_id

    if stop_reason == "daily_user_tokens":
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Daily token budget exhausted. Continuation is unavailable until daily budget becomes available.",
        )

    is_continuation = False
    target_task = task
    if stop_reason in _CONTINUABLE_STOP_REASONS:
        try:
            target_task = coding_agent_loop.create_continuation_task(
                db,
                user_id=current_user.id,
                ws=ws,
                parent_task=task,
                chat_id=chat_id,
            )
            is_continuation = True
        except AscenException as exc:
            detail_msg = exc.message
            if exc.error_code == "continuation_already_exists" and exc.internal_detail:
                detail_msg = f"{exc.message} (existing continuation task_id: {exc.internal_detail})"
            raise HTTPException(status_code=exc.status_code, detail=detail_msg)

    instruction = (target_task.checkpoint_json or {}).get("original_request") or target_task.description or ""
    target_ctx = dict(target_task.context_json or {})
    resume_attachment_ids = target_ctx.get("attachment_ids") or None
    _ACTIVE_WORKSPACE_RUNS[ws.id] = target_task.id
    try:
        bg = asyncio.create_task(
            _run_workspace_agent_bg(
                workspace_id=ws.id,
                user_id=current_user.id,
                task_id=target_task.id,
                instruction=instruction,
                active_file=None,
                attached_paths=[],
                attachment_ids=resume_attachment_ids,
                chat_id=chat_id,
                resume=True,
            )
        )
    except Exception:
        if _ACTIVE_WORKSPACE_RUNS.get(ws.id) == target_task.id:
            _ACTIVE_WORKSPACE_RUNS.pop(ws.id, None)
        raise
    _BACKGROUND_TASKS.add(bg)
    bg.add_done_callback(_BACKGROUND_TASKS.discard)
    resp = {"workspace_id": ws.id, "task_id": target_task.id, "status": "resuming"}
    if is_continuation:
        target_ctx = dict(target_task.context_json or {})
        resp["parent_task_id"] = task.id
        resp["continuation"] = True
        resp["continuation_index"] = int(target_ctx.get("continuation_index") or 1)
    return resp


@router.get("/{workspace_id}/agent/usage")
def get_workspace_agent_usage(
    workspace_id: str,
    task_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    cfg = get_settings()
    task_totals = {
        "tokens_in": 0,
        "tokens_out": 0,
        "tokens_thinking": 0,
        "tokens_cached": 0,
        "total_tokens": 0,
        "turn_count": 0,
    }
    if task_id:
        task_obj = task_manager.get_task(db, current_user.id, task_id)
        if (task_obj.context_json or {}).get("workspace_id") not in (None, ws.id):
            raise NotFoundError("Task does not belong to this workspace.")
        task_totals = quota_tracker.get_task_token_totals(db, user_id=current_user.id, task_id=task_id)

    daily_used = quota_tracker.get_user_daily_tokens(db, user_id=current_user.id)
    last_resumable_task_id: Optional[str] = None
    candidates = (
        db.query(Task)
        .filter(Task.user_id == current_user.id)
        .order_by(Task.updated_at.desc())
        .limit(50)
        .all()
    )
    for t in candidates:
        ctx = t.context_json or {}
        if ctx.get("workspace_id") == ws.id and ctx.get("mode") == "iterative_coding_loop":
            if t.status in ("cancelled", "failed"):
                cp = t.checkpoint_json or {}
                stop_reason = cp.get("stop_reason") or ctx.get("stop_reason")
                if ctx.get("continued_by_task_id") or stop_reason == "daily_user_tokens":
                    last_resumable_task_id = None
                elif stop_reason in _CONTINUABLE_STOP_REASONS:
                    last_resumable_task_id = t.id if _can_continue_task(t, stop_reason=stop_reason) else None
                else:
                    last_resumable_task_id = t.id
            break

    return {
        "workspace_id": ws.id,
        "task_id": task_id,
        "active_task_id": _ACTIVE_WORKSPACE_RUNS.get(ws.id),
        "last_resumable_task_id": last_resumable_task_id,
        "task": task_totals,
        "daily_tokens_used": daily_used,
        "limits": {
            "max_task_tokens": int(cfg.AGENT_MAX_TASK_TOKENS),
            "max_turns_per_task": int(cfg.AGENT_MAX_TURNS_PER_TASK),
            "max_user_daily_tokens": int(cfg.AGENT_MAX_USER_DAILY_TOKENS),
            "max_repair_attempts": int(cfg.AGENT_MAX_REPAIR_ATTEMPTS),
            "max_tool_output_chars": int(cfg.AGENT_MAX_TOOL_OUTPUT_CHARS),
        },
    }


def _build_ai_action_instruction(payload: WorkspaceAiActionRequest) -> str:
    target = f" in `{payload.path}`" if payload.path else ""
    snippet = ""
    if payload.selected_code and payload.selected_code.strip():
        snippet = f"\n\nSelected code:\n```\n{payload.selected_code.strip()[:12000]}\n```"
    err = ""
    if payload.error_output and payload.error_output.strip():
        err = f"\n\nError output:\n```\n{payload.error_output.strip()[:12000]}\n```"
    extra = f"\n\nAdditional details: {payload.extra_instruction.strip()}" if (payload.extra_instruction and payload.extra_instruction.strip()) else ""

    templates = {
        "explain": (
            f"Read and explain the code{target} clearly (purpose, flow, key symbols, and any subtle risks). "
            "Do NOT modify any files unless explicitly requested."
        ),
        "generate": (
            f"Generate clean, idiomatic code{target} matching the existing project style and stage the changes safely."
        ),
        "refactor": (
            f"Refactor the code{target} to improve clarity, modularity, and maintainability without changing external behavior. "
            "Stage the proposed edits."
        ),
        "fix": (
            f"Diagnose and fix bugs or issues{target}. Stage minimal targeted edits and verify the staged result."
        ),
        "document": (
            f"Add concise, accurate docstrings and clarifying comments to the code{target}. Stage the edits without altering logic."
        ),
        "improve": (
            f"Review the code{target} and apply high-value improvements (edge cases, validation, performance, readability) as staged edits."
        ),
        "explain_error": (
            f"Analyze the execution/verification error below{target}, explain the root cause clearly, and propose a safe staged fix if appropriate."
        ),
    }
    return f"{templates[payload.action]}{snippet}{err}{extra}"


@router.post("/{workspace_id}/ai-action", status_code=status.HTTP_202_ACCEPTED)
async def run_workspace_ai_action(
    workspace_id: str,
    payload: WorkspaceAiActionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    if workspace_id in _ACTIVE_WORKSPACE_RUNS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An AI agent task is already running on this workspace. Wait or stop it first.",
        )

    instruction = _build_ai_action_instruction(payload)
    task = task_manager.create_task(
        db,
        user_id=current_user.id,
        title=f"AI {payload.action}: {(payload.path or ws.name)[:45]}",
        description=instruction[:500],
        task_type="code",
        priority=1,
        conversation_id=ws.conversation_id,
        context_json={
            "workspace_id": ws.id,
            "mode": "iterative_coding_loop",
            "ai_action": payload.action,
            "target_path": payload.path,
        },
    )
    active_chat = workspace_service.ensure_active_chat(db, ws)
    hist = list(ws.conversation_history_json or [])
    hist.append({
        "role": "user",
        "content": f"[{payload.action.replace('_', ' ').title()}] {payload.path or ws.name}",
        "attached_paths": [payload.path] if payload.path else [],
        "changed_files": [],
        "status": "sent",
        "task_id": task.id,
        "ts": utcnow_iso(),
    })
    ws.conversation_history_json = hist
    workspace_service.sync_active_chat(db, ws, chat_id=active_chat.id, last_task_id=task.id, commit=False)
    db.commit()

    _ACTIVE_WORKSPACE_RUNS[workspace_id] = task.id
    bg = asyncio.create_task(
        _run_workspace_agent_bg(
            workspace_id=ws.id,
            user_id=current_user.id,
            task_id=task.id,
            instruction=instruction,
            active_file=payload.path,
            attached_paths=[payload.path] if payload.path else [],
            chat_id=active_chat.id,
            resume=False,
        )
    )
    _BACKGROUND_TASKS.add(bg)
    bg.add_done_callback(_BACKGROUND_TASKS.discard)
    return {
        "workspace_id": ws.id,
        "task_id": task.id,
        "action": payload.action,
        "status": "running",
    }
