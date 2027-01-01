import asyncio
from collections import defaultdict
from typing import Any
from fastapi import WebSocket
from app.core.logging import logger


class TaskEventBus:
    """User-scoped WebSocket manager for real-time task progress updates."""

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, user_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections[user_id].add(websocket)
            count = len(self._connections[user_id])
        logger.info("[WS] connected path=%s active_user_sockets=%d", websocket.url.path, count)

    async def disconnect(self, user_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections[user_id].discard(websocket)
            count = len(self._connections.get(user_id, ()))
            if not self._connections[user_id]:
                self._connections.pop(user_id, None)
        logger.info("[WS] disconnected path=%s active_user_sockets=%d", websocket.url.path, count)

    async def broadcast(self, user_id: str, event: str, payload: dict[str, Any]) -> None:
        async with self._lock:
            sockets = list(self._connections.get(user_id, ()))
        if not sockets:
            return
        message = {"event": event, "data": payload}
        stale: list[WebSocket] = []
        for ws in sockets:
            try:
                await ws.send_json(message)
            except Exception:
                stale.append(ws)
        if stale:
            async with self._lock:
                for ws in stale:
                    self._connections[user_id].discard(ws)
        entity_id = payload.get("id") or payload.get("parent_task_id") or "-"
        logger.info(
            "[WS ->] event=%s entity=%s sent=%d stale=%d",
            event,
            entity_id,
            len(sockets) - len(stale),
            len(stale),
        )


task_event_bus = TaskEventBus()
