import asyncio
from datetime import datetime, timezone
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError
from app.database.models import Task, TaskExecutionHistory
from app.tasks.events import task_event_bus


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class CancellationRegistry:
    """Tracks cooperative cancellation flags for currently executing tasks."""

    def __init__(self) -> None:
        self._flags: dict[str, asyncio.Event] = {}

    def register(self, task_id: str) -> asyncio.Event:
        event = asyncio.Event()
        self._flags[task_id] = event
        return event

    def cancel(self, task_id: str) -> bool:
        event = self._flags.get(task_id)
        if event:
            event.set()
            return True
        return False

    def is_cancelled(self, task_id: str) -> bool:
        event = self._flags.get(task_id)
        return bool(event and event.is_set())

    def clear(self, task_id: str) -> None:
        self._flags.pop(task_id, None)


cancellation_registry = CancellationRegistry()


def serialize_task(task: Task) -> dict[str, Any]:
    """Serializes task safely without internal provider/model identifiers."""
    return {
        "id": task.id,
        "project_id": task.project_id,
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
        project_id: Optional[str] = None,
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
            project_id=project_id,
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
        if status in ("completed", "failed", "cancelled"):
            task.completed_at = _utcnow()
            if status == "completed" and progress is None:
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

        cancellation_registry.cancel(task.id)
        subtasks = db.query(Task).filter(Task.parent_task_id == task.id).all()
        for sub in subtasks:
            cancellation_registry.cancel(sub.id)
            if sub.status in ("pending", "running"):
                await self.update_status(
                    db,
                    sub,
                    "cancelled",
                    event_message="Cancelled by user.",
                )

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
        self.add_history(
            db,
            task_id=task.id,
            event_type="approved",
            status=task.status,
            message="User approved task execution.",
        )
        return task


task_manager = TaskManager()
