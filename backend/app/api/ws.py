import json
from typing import Optional
from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import AscenException, AuthenticationError
from app.core.logging import logger
from app.database.session import get_db
from app.security.dependencies import get_user_from_token
from app.services.pty_terminal_manager import pty_terminal_manager
from app.services.workspace_service import workspace_service
from app.tasks.events import task_event_bus

router = APIRouter(tags=["WebSocket"])


def _is_origin_allowed(websocket: WebSocket) -> bool:
    origin = (websocket.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        return True
    allowed = {o.rstrip("/") for o in get_settings().cors_origins_list}
    return "*" in allowed or origin in allowed


@router.websocket("/ws/tasks")
async def task_updates_ws(
    websocket: WebSocket,
    token: str = Query(...),
    db: Session = Depends(get_db),
):
    try:
        user = get_user_from_token(token, db)
        user_id = user.id
    except AuthenticationError:
        logger.warning("[WS] auth_rejected path=%s code=4401", websocket.url.path)
        await websocket.close(code=4401)
        return

    await task_event_bus.connect(user_id, websocket)
    try:
        while True:
            # Keep connection alive; ignore client heartbeats
            await websocket.receive_text()
    except WebSocketDisconnect:
        await task_event_bus.disconnect(user_id, websocket)
    except Exception as exc:
        logger.warning("[WS] error path=%s error=%s", websocket.url.path, type(exc).__name__)
        await task_event_bus.disconnect(user_id, websocket)


@router.websocket("/ws/workspaces/{workspace_id}/terminal")
async def workspace_terminal_ws(
    websocket: WebSocket,
    workspace_id: str,
    token: str = Query(...),
    session_id: Optional[str] = Query(default=None),
    runtime: str = Query(default="dev"),
    cols: int = Query(default=100),
    rows: int = Query(default=28),
    network: bool = Query(default=True),
    db: Session = Depends(get_db),
):
    if not _is_origin_allowed(websocket):
        logger.warning("[WS] origin_rejected path=%s code=4403", websocket.url.path)
        await websocket.close(code=4403)
        return

    try:
        user = get_user_from_token(token, db)
        user_id = user.id
    except AuthenticationError:
        logger.warning("[WS] auth_rejected path=%s code=4401", websocket.url.path)
        await websocket.close(code=4401)
        return

    try:
        ws_row = workspace_service.get_user_workspace(db, user_id, workspace_id)
        ws_files_dir = workspace_service.get_files_dir(user_id, ws_row.id)
    except AscenException:
        await websocket.close(code=4404)
        return

    await websocket.accept()
    await websocket.send_json({
        "type": "status",
        "state": "starting",
        "message": f"Starting isolated {runtime} Docker terminal...",
    })

    try:
        sess, created = await pty_terminal_manager.get_or_create_session(
            user_id=user_id,
            workspace_id=ws_row.id,
            workspace_dir=ws_files_dir,
            session_id=session_id,
            runtime=runtime,
            allow_network=network,
            cols=cols,
            rows=rows,
        )
    except AscenException as exc:
        await websocket.send_json({
            "type": "status",
            "state": "unavailable",
            "message": exc.message,
        })
        await websocket.close(code=1011)
        return
    except Exception as exc:
        logger.warning(
            "[WS] pty_start_failed ws=%s err=%s",
            workspace_id[:8],
            type(exc).__name__,
        )
        msg = str(exc).strip() or "Could not start Docker PTY terminal. Make sure Docker Desktop is running."
        await websocket.send_json({
            "type": "status",
            "state": "unavailable",
            "message": msg[:300],
        })
        await websocket.close(code=1011)
        return

    sess.active_ws = websocket
    import asyncio
    sess.loop = asyncio.get_running_loop()

    await websocket.send_json({
        "type": "status",
        "state": "connected",
        "session_id": sess.session_id,
        "runtime": sess.runtime,
        "image": sess.image,
        "allow_network": sess.allow_network,
        "ports": dict(sess.ports),
        "reattached": not created,
        "message": "Connected to isolated Docker PTY terminal.",
    })

    # Replay recent output when re-attaching to an existing session
    if not created:
        replay = sess.snapshot_output()
        if replay:
            await websocket.send_json({
                "type": "output",
                "data": replay.decode("utf-8", errors="replace"),
            })
        await pty_terminal_manager.resize(sess, cols, rows)

    try:
        while True:
            raw_msg = await websocket.receive_text()
            if not raw_msg:
                continue
            try:
                payload = json.loads(raw_msg)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            msg_type = payload.get("type")
            if msg_type == "input":
                data = payload.get("data")
                if isinstance(data, str) and data:
                    await pty_terminal_manager.write_input(sess, data)
            elif msg_type == "resize":
                await pty_terminal_manager.resize(
                    sess,
                    payload.get("cols", sess.cols),
                    payload.get("rows", sess.rows),
                )
            elif msg_type == "ping":
                await websocket.send_json({"type": "pong"})
            elif msg_type == "kill":
                await pty_terminal_manager.kill_session(
                    user_id=user_id,
                    workspace_id=ws_row.id,
                    session_id=sess.session_id,
                )
                await websocket.send_json({"type": "exit", "code": 0})
                await websocket.close(code=1000)
                return
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("[WS] pty_error ws=%s error=%s", workspace_id[:8], type(exc).__name__)
    finally:
        if sess.active_ws is websocket:
            sess.active_ws = None
