import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError
from app.core.logging import logger
from app.database.models import Task, TaskExecutionHistory
from app.tasks.events import task_event_bus


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class CancellationRegistry:
    """Tracks cooperative cancellation flags and live asyncio.Task handles."""

    def __init__(self) -> None:
        self._flags: dict[str, asyncio.Event] = {}
        self._handles: dict[str, set[asyncio.Task]] = {}
        self._owners: dict[str, str] = {}

    def register(self, task_id: str, user_id: Optional[str] = None) -> asyncio.Event:
        event = self._flags.get(task_id)
        if event is None:
            event = asyncio.Event()
            self._flags[task_id] = event
        if user_id is not None:
            self._owners[task_id] = user_id
        return event

    def bind_asyncio_task(
        self,
        task_id: str,
        aio_task: Optional[asyncio.Task] = None,
        user_id: Optional[str] = None,
    ) -> Optional[asyncio.Task]:
        """Associates a running asyncio.Task handle with task_id for hard cancellation."""
        target = aio_task
        if target is None:
            try:
                target = asyncio.current_task()
            except RuntimeError:
                return None
        if target is None:
            return None
        self.register(task_id, user_id=user_id)
        self._handles.setdefault(task_id, set()).add(target)
        # If cancel() was already called before binding, trigger immediately
        if self.is_cancelled(task_id) and not target.done():
            target.cancel()
        return target

    def unbind_asyncio_task(
        self,
        task_id: str,
        aio_task: Optional[asyncio.Task],
    ) -> None:
        if aio_task is None:
            return
        bucket = self._handles.get(task_id)
        if not bucket:
            return
        bucket.discard(aio_task)
        if not bucket:
            self._handles.pop(task_id, None)

    @contextmanager
    def track_asyncio_task(
        self,
        task_id: str,
        user_id: Optional[str] = None,
    ) -> Iterator[None]:
        """Context manager that binds the current asyncio.Task and always unbinds in finally."""
        handle = self.bind_asyncio_task(task_id, user_id=user_id)
        try:
            yield
        finally:
            self.unbind_asyncio_task(task_id, handle)

    def has_active_handles(self, task_id: Optional[str] = None) -> bool:
        if task_id is not None:
            bucket = self._handles.get(task_id)
            return bool(bucket and any(not h.done() for h in bucket))
        return any(any(not h.done() for h in bucket) for bucket in self._handles.values())

    def cancel(self, task_id: str, user_id: Optional[str] = None) -> bool:
        owner = self._owners.get(task_id)
        if user_id is not None and owner is not None and owner != user_id:
            return False
        event = self._flags.get(task_id)
        cancelled_any = False
        if event is not None:
            event.set()
            cancelled_any = True
        handles = list(self._handles.get(task_id) or ())
        for handle in handles:
            if not handle.done():
                handle.cancel()
                cancelled_any = True
        return cancelled_any

    def is_cancelled(self, task_id: str) -> bool:
        event = self._flags.get(task_id)
        return bool(event and event.is_set())

    def clear(self, task_id: str) -> None:
        self._flags.pop(task_id, None)
        self._handles.pop(task_id, None)
        self._owners.pop(task_id, None)


cancellation_registry = CancellationRegistry()


def serialize_task(task: Task) -> dict[str, Any]:
    """Serializes task safely without internal provider/model identifiers."""
    return {
        "id": task.id,
        "conversation_id": task.conversation_id,
        "parent_task_id": task.parent_task_id,
        "title": task.title,
        "description": task.description,
        "task_type": task.task_type,
        "priority": task.priority,
        "status": task.status,
        "progress": task.progress,
        "dependencies": task.dependencies or [],
        "result_text": task.result_text,
        "result_data": task.result_data or {},
        "error_message": task.error_message,
        "requires_approval": task.requires_approval,
        "approved": task.approved,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
    }


class TaskManager:
    def create_task(
        self,
        db: Session,
        *,
        user_id: str,
        title: str,
        description: str = "",
        task_type: str = "general",
        priority: int = 2,
        conversation_id: Optional[str] = None,
        parent_task_id: Optional[str] = None,
        dependencies: Optional[list[str]] = None,
        context_json: Optional[dict[str, Any]] = None,
        requires_approval: bool = False,
    ) -> Task:
        task = Task(
            user_id=user_id,
            title=title[:200],
            description=description,
            task_type=task_type,
            priority=priority,
            conversation_id=conversation_id,
            parent_task_id=parent_task_id,
            dependencies=list(dependencies or []),
            context_json=dict(context_json or {}),
            status="pending",
            progress=0,
            requires_approval=requires_approval,
            approved=not requires_approval,
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        logger.info(
            "[TASK] created id=%s type=%s priority=%s parent=%s requires_approval=%s title=%r",
            task.id,
            task.task_type,
            task.priority,
            task.parent_task_id or "-",
            task.requires_approval,
            task.title,
        )
        self.add_history(
            db,
            task_id=task.id,
            event_type="created",
            status="pending",
            message="Task created and queued.",
        )
        return task

    def get_task(self, db: Session, user_id: str, task_id: str) -> Task:
        task = db.query(Task).filter(Task.id == task_id, Task.user_id == user_id).first()
        if not task:
            raise NotFoundError("Task not found.")
        return task

    def add_history(
        self,
        db: Session,
        *,
        task_id: str,
        event_type: str,
        status: str,
        message: str,
        provider_internal: Optional[str] = None,
        model_internal: Optional[str] = None,
        attempt: int = 1,
        latency_ms: Optional[int] = None,
        checkpoint_json: Optional[dict[str, Any]] = None,
    ) -> TaskExecutionHistory:
        entry = TaskExecutionHistory(
            task_id=task_id,
            event_type=event_type,
            status=status,
            message=message,
            provider_internal=provider_internal,
            model_internal=model_internal,
            attempt=attempt,
            latency_ms=latency_ms,
            checkpoint_json=dict(checkpoint_json or {}),
        )
        db.add(entry)
        db.commit()
        logger.info(
            "[TASK_EVENT] task=%s event=%s status=%s attempt=%s latency_ms=%s provider=%s model=%s msg=%r",
            task_id,
            event_type,
            status,
            attempt,
            latency_ms if latency_ms is not None else "-",
            provider_internal or "-",
            model_internal or "-",
            (message or "")[:240],
        )
        return entry

    async def update_status(
        self,
        db: Session,
        task: Task,
        status: str,
        *,
        progress: Optional[int] = None,
        result_text: Optional[str] = None,
        result_data: Optional[dict[str, Any]] = None,
        error_message: Optional[str] = None,
        checkpoint_json: Optional[dict[str, Any]] = None,
        event_message: Optional[str] = None,
    ) -> Task:
        task.status = status
        if progress is not None:
            task.progress = max(0, min(100, int(progress)))
        if status == "running" and task.started_at is None:
            task.started_at = _utcnow()
        if status in ("completed", "completed_unverified", "needs_review", "failed", "cancelled"):
            task.completed_at = _utcnow()
            if status in ("completed", "completed_unverified") and progress is None:
                task.progress = 100
        if result_text is not None:
            task.result_text = result_text
        if result_data is not None:
            task.result_data = result_data
        if error_message is not None:
            task.error_message = error_message
        if checkpoint_json is not None:
            task.checkpoint_json = checkpoint_json

        db.commit()
        db.refresh(task)
        logger.info(
            "[TASK_STATUS] task=%s status=%s progress=%s msg=%r",
            task.id,
            task.status,
            task.progress,
            (event_message or error_message or "")[:240],
        )

        if event_message:
            self.add_history(
                db,
                task_id=task.id,
                event_type=f"status_{status}",
                status=status,
                message=event_message,
                checkpoint_json=checkpoint_json or {},
            )

        await task_event_bus.broadcast(
            task.user_id,
            f"task_{status}",
            serialize_task(task),
        )
        return task

    async def cancel_task(self, db: Session, user_id: str, task_id: str) -> Task:
        task = self.get_task(db, user_id, task_id)
        if task.status in ("completed", "failed", "cancelled"):
            return task

        logger.info("[TASK] cancel_requested id=%s", task.id)
        cancellation_registry.cancel(task.id, user_id=user_id)
        subtasks = (
            db.query(Task)
            .filter(Task.parent_task_id == task.id, Task.user_id == user_id)
            .all()
        )
        for sub in subtasks:
            cancellation_registry.cancel(sub.id, user_id=user_id)
            if sub.status in ("pending", "running"):
                # Preserve existing checkpoint_json and result_data untouched
                await self.update_status(
                    db,
                    sub,
                    "cancelled",
                    event_message="Cancelled by user.",
                )

        # Preserve existing checkpoint_json and result_data untouched
        return await self.update_status(
            db,
            task,
            "cancelled",
            event_message="Cancelled by user.",
        )

    def approve_task(self, db: Session, user_id: str, task_id: str) -> Task:
        task = self.get_task(db, user_id, task_id)
        task.approved = True
        db.commit()
        db.refresh(task)
        logger.info("[TASK] approved id=%s status=%s", task.id, task.status)
        self.add_history(
            db,
            task_id=task.id,
            event_type="approved",
            status=task.status,
            message="User approved task execution.",
        )
        return task


task_manager = TaskManager()
