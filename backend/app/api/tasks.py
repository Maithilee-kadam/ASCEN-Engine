import re
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.core.exceptions import ApprovalRequiredError, AscenException, NotFoundError, ValidationError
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

_SENSITIVE_STEP_RE = re.compile(
    r"\b("
    r"delete|remove|unlink|erase|drop|overwrite|truncate|destroy|wipe|purge|shred|"
    r"clear\s+(?:the\s+)?(?:directory|folder|table|database|disk)|empty\s+(?:the\s+)?folder|"
    r"format\s+(?:the\s+)?disk|reset\s+(?:the\s+)?database|rm\s+-[a-z]*r|"
    r"deploy|publish|execute\s+command|install"
    r")\b",
    re.IGNORECASE,
)


def _validate_and_order_plan_steps(steps: list["TaskPlanStepInput"]) -> list["TaskPlanStepInput"]:
    """Validates unique keys, known deps, no self-deps, and no cycles; returns topological order."""
    by_key: dict[str, TaskPlanStepInput] = {}
    for s in steps:
        if s.key in by_key:
            raise ValidationError(f"Duplicate step key '{s.key}' in task plan.")
        by_key[s.key] = s

    in_degree: dict[str, int] = {s.key: 0 for s in steps}
    dependents: dict[str, list[str]] = {s.key: [] for s in steps}
    for s in steps:
        seen_deps: set[str] = set()
        for dep in s.depends_on:
            if dep == s.key:
                raise ValidationError(f"Step '{s.key}' cannot depend on itself.")
            if dep not in by_key:
                raise ValidationError(f"Step '{s.key}' references unknown dependency '{dep}'.")
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            dependents[dep].append(s.key)
            in_degree[s.key] += 1

    queue = [s.key for s in steps if in_degree[s.key] == 0]
    ordered_keys: list[str] = []
    while queue:
        cur = queue.pop(0)
        ordered_keys.append(cur)
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(ordered_keys) != len(steps):
        raise ValidationError("Task plan contains a dependency cycle.")
    return [by_key[k] for k in ordered_keys]


class TaskPlanStepInput(BaseModel):
    key: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=2, max_length=160)
    description: str = Field(default="", max_length=2000)
    task_type: str = Field(default="chat", max_length=40)
    depends_on: list[str] = Field(default_factory=list, max_length=8)
    requires_approval: bool = False


class TaskPlanRequest(BaseModel):
    title: str = Field(min_length=2, max_length=160)
    description: str = Field(default="", max_length=4000)
    project_id: Optional[str] = None
    priority: int = Field(default=2, ge=1, le=5)
    steps: list[TaskPlanStepInput] = Field(min_length=1, max_length=12)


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


@router.post("/plan", response_model=TaskDetailResponse, status_code=status.HTTP_201_CREATED)
async def create_task_plan(
    payload: TaskPlanRequest,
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

    ordered_steps = _validate_and_order_plan_steps(payload.steps)

    parent = task_manager.create_task(
        db,
        user_id=current_user.id,
        title=payload.title.strip(),
        description=payload.description.strip(),
        task_type="orchestration",
        priority=payload.priority,
        project_id=payload.project_id,
        context_json={"mode": "planned_dag", "step_count": len(ordered_steps)},
    )
    key_to_id: dict[str, str] = {}
    subtasks: list[Task] = []
    for step in ordered_steps:
        dep_ids = [key_to_id[d] for d in dict.fromkeys(step.depends_on)]
        needs_approval = bool(
            step.requires_approval
            or _SENSITIVE_STEP_RE.search(f"{step.title} {step.description}")
        )
        sub = task_manager.create_task(
            db,
            user_id=current_user.id,
            title=step.title.strip(),
            description=step.description.strip(),
            task_type=step.task_type,
            priority=payload.priority,
            project_id=payload.project_id,
            parent_task_id=parent.id,
            dependencies=dep_ids,
            requires_approval=needs_approval,
        )
        key_to_id[step.key] = sub.id
        subtasks.append(sub)

    await task_event_bus.broadcast(
        current_user.id,
        "plan_created",
        {
            "parent_task_id": parent.id,
            "steps": [serialize_task(s) for s in subtasks],
        },
    )
    return TaskDetailResponse(
        **TaskResponse.model_validate(parent).model_dump(),
        history=parent.history,
        subtasks=[TaskResponse.model_validate(s) for s in subtasks],
    )


@router.post("/{task_id}/resume", response_model=TaskResponse)
async def resume_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = task_manager.get_task(db, current_user.id, task_id)
    if task.status not in ("failed", "cancelled", "pending"):
        raise ValidationError(f"Task in status '{task.status}' cannot be resumed.")
    if task.requires_approval and not task.approved:
        raise ApprovalRequiredError()

    # Check ALL incomplete subtasks for approval BEFORE mutating state or burning resume_count!
    subtasks = (
        db.query(Task)
        .filter(Task.parent_task_id == task.id, Task.user_id == current_user.id)
        .order_by(Task.created_at.asc())
        .all()
    )
    incomplete = [s for s in subtasks if s.status != "completed"]
    if any(s.requires_approval and not s.approved for s in incomplete):
        raise ApprovalRequiredError("Approve sensitive pending subtask(s) before resuming.")

    cp = dict(task.checkpoint_json or {})
    resume_count = int(cp.get("resume_count") or 0)
    if resume_count >= 3:
        raise ValidationError("Maximum resume attempts (3) reached for this task.")
    cp["resume_count"] = resume_count + 1

    # Atomic DB-level claim prevents concurrent resume requests from executing the same task twice
    claimed = (
        db.query(Task)
        .filter(
            Task.id == task.id,
            Task.user_id == current_user.id,
            Task.status.in_(["failed", "cancelled", "pending"]),
        )
        .update(
            {"status": "running", "error_message": None, "checkpoint_json": cp},
            synchronize_session=False,
        )
    )
    db.commit()
    if claimed != 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task is already running or no longer resumable.",
        )
    db.refresh(task)

    await task_event_bus.broadcast(
        current_user.id,
        "task_recovery",
        {"parent_task_id": task.id, "resume_attempt": cp["resume_count"]},
    )
    if incomplete:
        async def _sub_runner(t: Task, dep_ctx: dict[str, str]):
            prompt = t.description or t.title
            if dep_ctx:
                prompt = "\n\n".join(dep_ctx.values()) + "\n\n" + prompt
            cap = t.task_type if t.task_type in ("chat", "reasoning", "code", "vision") else "chat"
            resp = await omni_router.route_chat(
                db=db,
                messages=[ChatMessage(role="user", content=prompt)],
                capability=cap,
                user_id=current_user.id,
            )
            return resp.content, {}

        try:
            await task_executor.execute_dag(db, incomplete, _sub_runner, parent_task=task)
            refreshed = [
                db.query(Task).filter(Task.id == s.id, Task.user_id == current_user.id).first()
                for s in incomplete
            ]
            if any(r is not None and r.status == "failed" for r in refreshed):
                await task_manager.update_status(
                    db, task, "failed", error_message="One or more resumed steps failed."
                )
            else:
                await task_manager.update_status(
                    db, task, "completed", progress=100, event_message="Resumed task completed."
                )
        except AscenException as exc:
            if task.status == "running":
                await task_manager.update_status(db, task, "failed", error_message=exc.message)
    else:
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
