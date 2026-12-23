import asyncio
import pytest
from app.agent.orchestrator import AscenAgent
from app.agent.planner import task_planner
from app.core.exceptions import ApprovalRequiredError
from app.database.models import Conversation, User
from app.router.omni_router import OmniRouter
from app.security.auth import hash_password
from app.tasks.executor import task_executor, validate_no_cycles
from app.tasks.manager import cancellation_registry, task_manager
from tests.conftest import MockAIProvider


def _create_user(db_session) -> User:
    u = User(email="agent@example.com", full_name="Agent User", password_hash=hash_password("Pass123456!"))
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


def test_planner_simple_and_complex():
    simple = task_planner.build_deterministic_plan("What is Python?")
    assert len(simple) == 1

    complex_plan = task_planner.build_deterministic_plan(
        "Research electric vehicle battery trends and also write a concise investor summary"
    )
    assert len(complex_plan) >= 3
    assert complex_plan[-1].depends_on  # Final step depends on parallel steps


@pytest.mark.asyncio
async def test_dag_parallel_and_sequential_execution(db_session):
    user = _create_user(db_session)
    t1 = task_manager.create_task(db_session, user_id=user.id, title="Step A", priority=1)
    t2 = task_manager.create_task(db_session, user_id=user.id, title="Step B", priority=1)
    t3 = task_manager.create_task(
        db_session, user_id=user.id, title="Combine", dependencies=[t1.id, t2.id]
    )

    execution_order = []

    async def runner(task, dep_ctx):
        execution_order.append((task.title, sorted(dep_ctx.values())))
        await asyncio.sleep(0.02)
        return f"out:{task.title}", {}

    outputs = await task_executor.execute_dag(db_session, [t1, t2, t3], runner)
    assert outputs[t1.id] == "out:Step A"
    assert outputs[t2.id] == "out:Step B"
    assert outputs[t3.id] == "out:Combine"
    # Combine ran last with both upstream outputs in context
    last_title, last_deps = execution_order[-1]
    assert last_title == "Combine"
    assert last_deps == ["out:Step A", "out:Step B"]


def test_cycle_detection(db_session):
    user = _create_user(db_session)
    a = task_manager.create_task(db_session, user_id=user.id, title="A")
    b = task_manager.create_task(db_session, user_id=user.id, title="B", dependencies=[a.id])
    a.dependencies = [b.id]
    db_session.commit()
    with pytest.raises(ValueError, match="Circular"):
        validate_no_cycles([a, b])


@pytest.mark.asyncio
async def test_task_approval_gating(db_session):
    user = _create_user(db_session)
    task = task_manager.create_task(
        db_session,
        user_id=user.id,
        title="Sensitive external action",
        requires_approval=True,
    )
    assert task.approved is False

    async def runner(t, ctx):
        return "should not run", {}

    with pytest.raises(ApprovalRequiredError):
        await task_executor.execute_dag(db_session, [task], runner)

    # Approve and run again
    task_manager.approve_task(db_session, user.id, task.id)
    outputs = await task_executor.execute_dag(db_session, [task], runner)
    assert outputs[task.id] == "should not run"


@pytest.mark.asyncio
async def test_agent_multi_step_orchestration_with_mock(db_session, restore_providers):
    user = _create_user(db_session)
    conv = Conversation(user_id=user.id, title="Agent Test")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)

    mock = MockAIProvider("openrouter", configured=True, reply_text="Completed step output")
    restore_providers.register(mock)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    agent = AscenAgent(router=OmniRouter(registry=restore_providers))
    result = await agent.handle_user_request(
        db=db_session,
        user_id=user.id,
        conversation=conv,
        prompt="Compare SQL and NoSQL databases and also write a migration checklist",
        attached_files=[],
    )
    assert result.status == "completed"
    assert len(result.plan_summary) >= 3
    assert result.parent_task_id is not None
    assert "Completed step output" in result.content


@pytest.mark.asyncio
async def test_task_cancellation_flag(db_session):
    user = _create_user(db_session)
    task = task_manager.create_task(db_session, user_id=user.id, title="Long Task")
    cancelled = await task_manager.cancel_task(db_session, user.id, task.id)
    assert cancelled.status == "cancelled"
    assert cancellation_registry.is_cancelled(task.id) is False  # Already finalized
