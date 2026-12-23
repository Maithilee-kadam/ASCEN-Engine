import pytest
from app.agent.autonomous import AutonomousAgentEngine
from app.agent.task_failover import (
    SafeFileStaging,
    TaskFailoverEngine,
    default_output_validator,
    recover_unfinished_tasks,
)
from app.core.config import get_settings
from app.core.exceptions import (
    AllProvidersFailedError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    TaskCancelledError,
)
from app.database.models import ModelConfiguration, Task, TaskExecutionHistory, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter, get_active_cooldown
from app.tasks.manager import cancellation_registry
from tests.conftest import MockAIProvider


def _make_user_and_task(db_session, email: str = "tfo@example.com"):
    user = User(email=email, full_name="Task Failover QA", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent = Task(
        user_id=user.id,
        title="Goal: Multi-model failover",
        description="Build a complete project",
        task_type="autonomous_goal",
        status="running",
    )
    db_session.add(parent)
    db_session.commit()
    sub = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Generate backend",
        description="Write backend code",
        task_type="chat",
        status="running",
        context_json={"key": "build_backend"},
    )
    db_session.add(sub)
    db_session.commit()
    return user, parent, sub


@pytest.mark.asyncio
async def test_1_primary_model_succeeds(db_session, restore_providers):
    user, parent, sub = _make_user_and_task(db_session, "t1@example.com")
    p1 = MockAIProvider("openrouter", configured=True, reply_text="Primary succeeded")
    p2 = MockAIProvider("gemini", configured=True, reply_text="Backup unused")
    restore_providers.register(p1)
    restore_providers.register(p2)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.execute_step_with_failover(
        db_session,
        task_obj=sub,
        parent_task=parent,
        user_id=user.id,
        capability="chat",
        system_prompt="sys",
        user_prompt="Build backend",
        original_request="School Management System",
        plan_steps=[{"key": "plan"}, {"key": "build_backend"}],
        completed_subtasks=["plan"],
        remaining_work=["build_frontend"],
        staging=SafeFileStaging(),
    )
    assert res.content == "Primary succeeded"
    assert len(p1.calls) == 1
    assert len(p2.calls) == 0
    assert sub.checkpoint_json["original_request"] == "School Management System"
    assert sub.checkpoint_json["recovery_active"] is False


@pytest.mark.asyncio
async def test_2_and_7_primary_timeout_secondary_succeeds_with_context(db_session, restore_providers):
    user, parent, sub = _make_user_and_task(db_session, "t2@example.com")
    staging = SafeFileStaging()
    staging.stage_and_merge(task_id="prev_task", candidate_files={"plan.md": "# Plan"})

    p1 = MockAIProvider("openrouter", configured=True, error=ProviderTimeoutError("Timed out"))
    p2 = MockAIProvider("gemini", configured=True, reply_text="Recovered by secondary")
    restore_providers.register(p1)
    restore_providers.register(p2)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.execute_step_with_failover(
        db_session,
        task_obj=sub,
        parent_task=parent,
        user_id=user.id,
        capability="chat",
        system_prompt="sys",
        user_prompt="Continue backend",
        original_request="School Management System",
        plan_steps=[{"key": "plan"}, {"key": "build_backend"}],
        completed_subtasks=["plan"],
        remaining_work=["build_frontend"],
        staging=staging,
    )
    assert res.provider == "gemini"
    assert len(p1.calls) == 1
    assert len(p2.calls) == 1
    # Verify recovery context + previous failure reason + existing files forwarded!
    prompt_seen = p2.calls[0]["messages"][-1].content
    assert "Request timed out" in prompt_seen
    assert "plan.md" in prompt_seen
    assert sub.checkpoint_json["previous_failure_reason"] == "Request timed out"


@pytest.mark.asyncio
async def test_3_two_models_fail_third_succeeds(db_session, restore_providers):
    user, parent, sub = _make_user_and_task(db_session, "t3@example.com")
    p1 = MockAIProvider("openrouter", configured=True, error=ProviderTimeoutError("timeout"))
    p2 = MockAIProvider("gemini", configured=True, error=ProviderError(internal_detail="HTTP 503 server error"))
    p3 = MockAIProvider("cohere", configured=True, reply_text="Third model saved the day")
    restore_providers.register(p1)
    restore_providers.register(p2)
    restore_providers.register(p3)
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.execute_step_with_failover(
        db_session,
        task_obj=sub,
        parent_task=parent,
        user_id=user.id,
        capability="chat",
        system_prompt="sys",
        user_prompt="Do step",
        original_request="Test 3-tier failover",
        plan_steps=[],
        completed_subtasks=[],
        remaining_work=[],
        staging=SafeFileStaging(),
    )
    assert res.provider == "cohere"
    assert res.content == "Third model saved the day"
    assert len(p1.calls) == 1 and len(p2.calls) == 1 and len(p3.calls) == 1


@pytest.mark.asyncio
async def test_4_and_5_daily_quota_cooldown_and_auto_skip(db_session, restore_providers):
    user, parent, sub = _make_user_and_task(db_session, "t4@example.com")
    p1 = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderRateLimitError(
            "free-models-per-day limit=50 remaining=0",
            is_daily_quota=True,
            reset_after_seconds=3600.0,
            scope_provider=True,
        ),
    )
    p2 = MockAIProvider("gemini", configured=True, reply_text="Gemini ok")
    restore_providers.register(p1)
    restore_providers.register(p2)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    await engine.execute_step_with_failover(
        db_session, task_obj=sub, parent_task=parent, user_id=user.id, capability="chat",
        system_prompt="sys", user_prompt="Step 1", original_request="req",
        plan_steps=[], completed_subtasks=[], remaining_work=[], staging=SafeFileStaging(),
    )
    assert get_active_cooldown("openrouter", "any") is not None

    # Second step skips OpenRouter completely
    await engine.execute_step_with_failover(
        db_session, task_obj=sub, parent_task=parent, user_id=user.id, capability="chat",
        system_prompt="sys", user_prompt="Step 2", original_request="req",
        plan_steps=[], completed_subtasks=[], remaining_work=[], staging=SafeFileStaging(),
    )
    assert len(p1.calls) == 1
    assert len(p2.calls) == 2


@pytest.mark.asyncio
async def test_6_invalid_and_malformed_model_output_triggers_failover(db_session, restore_providers):
    user, parent, sub = _make_user_and_task(db_session, "t6@example.com")
    bad = MockAIProvider(
        "openrouter",
        configured=True,
        reply_text='{"action": "dalle.text2im", "action_input": "{}"}',
    )
    good = MockAIProvider(
        "gemini",
        configured=True,
        reply_text="=== FILE: app.py ===\n```python\nprint('ok')\n```",
    )
    restore_providers.register(bad)
    restore_providers.register(good)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.execute_step_with_failover(
        db_session, task_obj=sub, parent_task=parent, user_id=user.id, capability="chat",
        system_prompt="sys", user_prompt="Write files", original_request="req",
        plan_steps=[], completed_subtasks=[], remaining_work=[], staging=SafeFileStaging(),
        output_validator=lambda txt: default_output_validator(txt, expect_files=True),
    )
    assert res.provider == "gemini"
    assert len(bad.calls) == 1
    assert len(good.calls) == 1


def test_8_safe_file_staging_preserves_versions_and_blocks_cross_task_overwrite():
    staging = SafeFileStaging()
    r1 = staging.stage_and_merge(
        task_id="backend_task",
        candidate_files={"backend/App.java": "class App { int v = 1; }"},
    )
    assert r1["accepted"] == ["backend/App.java"]

    # Another subtask (e.g., frontend fallback) MUST NOT overwrite backend's completed file!
    r2 = staging.stage_and_merge(
        task_id="frontend_task",
        candidate_files={
            "backend/App.java": "CLOBBERED",
            "frontend/App.jsx": "export default function App() {}",
        },
    )
    assert "backend/App.java" in r2["skipped_conflicts"]
    assert staging.files["backend/App.java"] == "class App { int v = 1; }"
    assert "frontend/App.jsx" in staging.files

    # Same task updating its own file increments version cleanly
    staging.stage_and_merge(
        task_id="backend_task",
        candidate_files={"backend/App.java": "class App { int v = 2; }"},
    )
    manifest = {m["path"]: m["version"] for m in staging.manifest()}
    assert manifest["backend/App.java"] == 2


@pytest.mark.asyncio
async def test_9_and_11_backend_restart_recovery_resumes_without_duplicate_subtasks(
    db_session, restore_providers
):
    user = User(email="restart@example.com", full_name="Restart QA", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent = Task(
        user_id=user.id,
        title="Goal: Restart recovery",
        description="Build project",
        task_type="autonomous_goal",
        status="running",
        progress=50,
    )
    db_session.add(parent)
    db_session.commit()
    s1 = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Backend",
        description="Build backend",
        task_type="chat",
        status="completed",
        result_text="=== FILE: backend/app.py ===\n```python\nX = 1\n```",
        dependencies=[],
        context_json={"key": "step_backend"},
    )
    db_session.add(s1)
    db_session.commit()
    s2 = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Docs",
        description="Write README",
        task_type="chat",
        status="running",  # Stuck mid-flight during simulated crash!
        dependencies=[s1.id],
        context_json={"key": "step_docs"},
    )
    db_session.add(s2)
    db_session.commit()

    # Simulate backend startup recovery
    count = recover_unfinished_tasks(db_session)
    assert count == 2
    db_session.refresh(parent)
    db_session.refresh(s1)
    db_session.refresh(s2)
    assert parent.status == "failed"
    assert parent.checkpoint_json["interrupted_by_restart"] is True
    assert s1.status == "completed"  # Completed subtask untouched!
    assert s2.status == "failed"

    # Resume unfinished task -> s1 MUST NOT run again; only s2 runs!
    mock = MockAIProvider("gemini", configured=True, reply_text="=== FILE: README.md ===\n```md\n# Done\n```")
    restore_providers.register(mock)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "completed"
    assert len(mock.calls) == 1  # Zero duplicate completed subtasks!


@pytest.mark.asyncio
async def test_10_cancellation_during_failover_stops_immediately(db_session, restore_providers):
    user, parent, sub = _make_user_and_task(db_session, "t10@example.com")
    cancellation_registry.register(parent.id)
    cancellation_registry.register(sub.id)
    cancellation_registry.cancel(parent.id)

    p1 = MockAIProvider("openrouter", configured=True, reply_text="Should never run")
    p2 = MockAIProvider("gemini", configured=True, reply_text="Should never run")
    restore_providers.register(p1)
    restore_providers.register(p2)

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    try:
        with pytest.raises(TaskCancelledError):
            await engine.execute_step_with_failover(
                db_session, task_obj=sub, parent_task=parent, user_id=user.id, capability="chat",
                system_prompt="sys", user_prompt="Hello", original_request="req",
                plan_steps=[], completed_subtasks=[], remaining_work=[], staging=SafeFileStaging(),
            )
    finally:
        cancellation_registry.clear(parent.id)
        cancellation_registry.clear(sub.id)
    assert len(p1.calls) == 0
    assert len(p2.calls) == 0


@pytest.mark.asyncio
async def test_12_no_paid_or_disabled_model_fallback(db_session, restore_providers, monkeypatch):
    monkeypatch.setattr(get_settings(), "ALLOW_PAID_FALLBACK", False)
    user, parent, sub = _make_user_and_task(db_session, "t12@example.com")

    # Disable all other free chat providers and add a paid model
    for row in db_session.query(ModelConfiguration).filter(ModelConfiguration.capability == "chat").all():
        if row.provider != "openrouter":
            row.is_enabled = False
    db_session.add(
        ModelConfiguration(
            provider="gemini",
            model_id="paid-enterprise-model",
            capability="chat",
            tier="paid",
            priority=9,
            daily_limit=1000,
        )
    )
    db_session.commit()

    p1 = MockAIProvider("openrouter", configured=True, error=ProviderTimeoutError("down"))
    paid = MockAIProvider("gemini", configured=True, reply_text="PAID NEVER ALLOWED")
    restore_providers.register(p1)
    restore_providers.register(paid)

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    with pytest.raises(AllProvidersFailedError):
        await engine.execute_step_with_failover(
            db_session, task_obj=sub, parent_task=parent, user_id=user.id, capability="chat",
            system_prompt="sys", user_prompt="Hello", original_request="req",
            plan_steps=[], completed_subtasks=[], remaining_work=[], staging=SafeFileStaging(),
        )
    assert len(paid.calls) == 0
