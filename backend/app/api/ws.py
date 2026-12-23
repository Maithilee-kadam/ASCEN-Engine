from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session
from app.core.exceptions import AuthenticationError
from app.database.session import get_db
from app.security.dependencies import get_user_from_token
from app.tasks.events import task_event_bus

router = APIRouter(tags=["WebSocket"])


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
        await websocket.close(code=4401)
        return

    await task_event_bus.connect(user_id, websocket)
    try:
        while True:
            # Keep connection alive; ignore client heartbeats
            await websocket.receive_text()
    except WebSocketDisconnect:
        await task_event_bus.disconnect(user_id, websocket)
    except Exception:
        await task_event_bus.disconnect(user_id, websocket)
