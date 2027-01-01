import asyncio
from typing import Any, Awaitable, Callable
from sqlalchemy.orm import Session
from app.core.exceptions import (
    ApprovalRequiredError,
    AscenException,
    TaskCancelledError,
)
from app.database.models import Task
from app.tasks.manager import cancellation_registry, task_manager

StepRunner = Callable[[Task, dict[str, str]], Awaitable[tuple[str, dict[str, Any]]]]


def validate_no_cycles(tasks: list[Task]) -> None:
    """Detects circular dependencies among a batch of tasks using DFS."""
    by_id = {t.id: t for t in tasks}
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited

    def visit(tid: str) -> None:
        if state.get(tid) == 1:
            raise ValueError("Circular dependency detected in task plan.")
        if state.get(tid) == 2:
            return
        state[tid] = 1
        task = by_id.get(tid)
        if task:
            for dep in (task.dependencies or []):
                if dep in by_id:
                    visit(dep)
        state[tid] = 2

    for t in tasks:
        if state.get(t.id, 0) == 0:
            visit(t.id)


class TaskExecutor:
    """Executes DAG task graphs with parallel independent waves and sequential dependencies."""

    async def execute_dag(
        self,
        db: Session,
        tasks: list[Task],
        runner: StepRunner,
        parent_task: Task | None = None,
    ) -> dict[str, str]:
        """Executes all tasks respecting dependencies and priority.
        Returns mapping {task_id: result_text}.
        """
        if not tasks:
            return {}

        validate_no_cycles(tasks)
        task_map = {t.id: t for t in tasks}
        pending_ids = {t.id for t in tasks}
        completed_outputs: dict[str, str] = {}
        failed_ids: set[str] = set()
        total = len(tasks)
        done_count = 0

        if parent_task:
            cancellation_registry.register(parent_task.id, user_id=parent_task.user_id)
        for t in tasks:
            cancellation_registry.register(t.id, user_id=t.user_id)

        try:
            while pending_ids:
                # Cooperative cancellation check
                if parent_task and cancellation_registry.is_cancelled(parent_task.id):
                    for tid in list(pending_ids):
                        await task_manager.update_status(
                            db,
                            task_map[tid],
                            "cancelled",
                            event_message="Cancelled because parent task was stopped.",
                        )
                    raise TaskCancelledError()

                # Identify ready wave (all dependencies completed)
                ready: list[Task] = []
                blocked_by_failure: list[Task] = []

                for tid in list(pending_ids):
                    t = task_map[tid]
                    deps = [d for d in (t.dependencies or []) if d in task_map]
                    if any(d in failed_ids for d in deps):
                        blocked_by_failure.append(t)
                    elif all(d in completed_outputs for d in deps):
                        ready.append(t)

                # Fail tasks whose upstream dependencies failed
                for bt in blocked_by_failure:
                    pending_ids.discard(bt.id)
                    failed_ids.add(bt.id)
                    await task_manager.update_status(
                        db,
                        bt,
                        "failed",
                        error_message="Skipped because a required earlier step could not finish.",
                        event_message="Dependency failed.",
                    )
                    done_count += 1

                if not ready and not blocked_by_failure:
                    if pending_ids:
                        raise RuntimeError("Task execution stalled due to unsatisfied dependencies.")
                    break
                if not ready:
                    continue

                # Sort ready wave by priority (1=highest)
                ready.sort(key=lambda x: x.priority)

                # Transition all eligible tasks in the wave to 'running' sequentially
                # BEFORE asyncio.gather so SQLAlchemy Session is never mutated concurrently.
                runnable: list[tuple[Task, dict[str, str]]] = []
                immediate_results: list[tuple[Task, str | None, dict[str, Any], Exception | None]] = []

                for task_obj in ready:
                    if cancellation_registry.is_cancelled(task_obj.id):
                        immediate_results.append((task_obj, None, {}, TaskCancelledError()))
                        continue
                    if task_obj.requires_approval and not task_obj.approved:
                        immediate_results.append((task_obj, None, {}, ApprovalRequiredError()))
                        continue
                    dep_context = {
                        dep_id: completed_outputs[dep_id]
                        for dep_id in (task_obj.dependencies or [])
                        if dep_id in completed_outputs
                    }
                    await task_manager.update_status(
                        db,
                        task_obj,
                        "running",
                        progress=15,
                        event_message="Processing task step.",
                    )
                    runnable.append((task_obj, dep_context))

                # Run independent tasks in this wave in parallel
                async def _run_one(
                    task_obj: Task, dep_context: dict[str, str]
                ) -> tuple[Task, str | None, dict[str, Any], Exception | None]:
                    try:
                        with cancellation_registry.track_asyncio_task(
                            task_obj.id, user_id=task_obj.user_id
                        ):
                            if parent_task:
                                with cancellation_registry.track_asyncio_task(
                                    parent_task.id, user_id=parent_task.user_id
                                ):
                                    text, data = await runner(task_obj, dep_context)
                            else:
                                text, data = await runner(task_obj, dep_context)
                        if cancellation_registry.is_cancelled(task_obj.id) or (
                            parent_task and cancellation_registry.is_cancelled(parent_task.id)
                        ):
                            return task_obj, None, {}, TaskCancelledError()
                        return task_obj, text, data, None
                    except asyncio.CancelledError:
                        return task_obj, None, {}, TaskCancelledError()
                    except Exception as exc:
                        return task_obj, None, {}, exc

                if len(runnable) == 1:
                    ran_results = [await _run_one(runnable[0][0], runnable[0][1])]
                elif runnable:
                    ran_results = await asyncio.gather(*[_run_one(t, ctx) for t, ctx in runnable])
                else:
                    ran_results = []

                results = immediate_results + list(ran_results)

                for task_obj, text, data, err in results:
                    pending_ids.discard(task_obj.id)
                    done_count += 1
                    if err is None:
                        completed_outputs[task_obj.id] = text or ""
                        await task_manager.update_status(
                            db,
                            task_obj,
                            "completed",
                            progress=100,
                            result_text=text or "",
                            result_data=data or {},
                            event_message="Step completed successfully.",
                        )
                    elif isinstance(err, TaskCancelledError):
                        if task_obj.status != "cancelled":
                            await task_manager.update_status(
                                db,
                                task_obj,
                                "cancelled",
                                event_message="Step cancelled by user.",
                            )
                        raise err
                    else:
                        failed_ids.add(task_obj.id)
                        safe_msg = (
                            err.message
                            if isinstance(err, AscenException)
                            else "This step could not be completed."
                        )
                        await task_manager.update_status(
                            db,
                            task_obj,
                            "failed",
                            error_message=safe_msg,
                            event_message=safe_msg,
                        )
                        # Store original error so parent can report accurately
                        completed_outputs[f"__err__:{task_obj.id}"] = str(safe_msg)
                        if parent_task is None and len(tasks) == 1:
                            raise err

                if parent_task:
                    pct = int((done_count / max(total, 1)) * 90) + 5
                    await task_manager.update_status(
                        db,
                        parent_task,
                        "running",
                        progress=min(pct, 95),
                    )

            return completed_outputs
        finally:
            if parent_task:
                cancellation_registry.clear(parent_task.id)
            for t in tasks:
                cancellation_registry.clear(t.id)


task_executor = TaskExecutor()
