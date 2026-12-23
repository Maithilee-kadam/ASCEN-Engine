from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session
from app.core.exceptions import ApprovalRequiredError, AscenException, NotFoundError
from app.database.models import Project, Task, User
from app.database.session import get_db
from app.integrations.base import ChatMessage
from app.router.omni_router import omni_router
from app.schemas.task import TaskCreateRequest, TaskDetailResponse, TaskResponse
from app.security.dependencies import get_current_user
from app.tasks.events import task_event_bus
from app.tasks.executor import task_executor
from app.tasks.manager import serialize_task, task_manager

router = APIRouter(prefix="/tasks", tags=["Tasks"])


@router.get("", response_model=list[TaskResponse])
def list_tasks(
    status_filter: str | None = None,
    project_id: str | None = None,
    include_subtasks: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(Task).filter(Task.user_id == current_user.id)
    if not include_subtasks:
        q = q.filter(Task.parent_task_id.is_(None))
    if status_filter:
        q = q.filter(Task.status == status_filter)
    if project_id:
        q = q.filter(Task.project_id == project_id)
    return q.order_by(Task.priority.asc(), Task.created_at.desc()).all()


@router.post("", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    payload: TaskCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.project_id:
        proj = (
            db.query(Project)
            .filter(Project.id == payload.project_id, Project.user_id == current_user.id)
            .first()
        )
        if not proj:
            raise NotFoundError("Referenced project not found.")

    task = task_manager.create_task(
        db,
        user_id=current_user.id,
        title=payload.title.strip(),
        description=payload.description.strip(),
        task_type=payload.task_type,
        priority=payload.priority,
        project_id=payload.project_id,
        dependencies=payload.dependencies,
        requires_approval=payload.requires_approval,
    )
    await task_event_bus.broadcast(current_user.id, "task_created", serialize_task(task))

    if payload.auto_run and not payload.requires_approval:
        await _run_single_task(db, task, current_user.id)
        db.refresh(task)

    return task


@router.get("/{task_id}", response_model=TaskDetailResponse)
def get_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = task_manager.get_task(db, current_user.id, task_id)
    subtasks = (
        db.query(Task)
        .filter(Task.parent_task_id == task.id, Task.user_id == current_user.id)
        .order_by(Task.created_at.asc())
        .all()
    )
    return TaskDetailResponse(
        **TaskResponse.model_validate(task).model_dump(),
        history=task.history,
        subtasks=[TaskResponse.model_validate(s) for s in subtasks],
    )


async def _run_single_task(db: Session, task: Task, user_id: str) -> None:
    if task.requires_approval and not task.approved:
        raise ApprovalRequiredError()

    async def runner(t: Task, dep_ctx: dict[str, str]):
        prompt = t.description or t.title
        if dep_ctx:
            prompt = "\n\n".join(dep_ctx.values()) + "\n\n" + prompt
        cap = t.task_type if t.task_type in ("chat", "reasoning", "code", "vision") else "chat"
        resp = await omni_router.route_chat(
            db=db,
            messages=[ChatMessage(role="user", content=prompt)],
            capability=cap,
            user_id=user_id,
        )
        return resp.content, {}

    try:
        await task_executor.execute_dag(db, [task], runner)
    except AscenException:
        # Task status and error_message already recorded by TaskExecutor
        pass


@router.post("/{task_id}/run", response_model=TaskResponse)
async def run_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = task_manager.get_task(db, current_user.id, task_id)
    if task.requires_approval and not task.approved:
        raise ApprovalRequiredError()
    await _run_single_task(db, task, current_user.id)
    db.refresh(task)
    return task


@router.post("/{task_id}/approve", response_model=TaskResponse)
def approve_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return task_manager.approve_task(db, current_user.id, task_id)


@router.post("/{task_id}/cancel", response_model=TaskResponse)
async def cancel_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await task_manager.cancel_task(db, current_user.id, task_id)


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = task_manager.get_task(db, current_user.id, task_id)
    db.delete(task)
    db.commit()
    return None
