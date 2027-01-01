"""P0-1.3: Model degradation detection and temporary cooldown regression tests.

Covers:
1. Repeated timeouts trigger temporary cooldown (2-5 min).
2. Repeated incomplete responses trigger cooldown.
3. Repeated truncated outputs and empty responses trigger cooldown.
4. One isolated short valid response does NOT trigger cooldown.
5. Cooldown expires automatically.
6. Degradation is isolated by (provider, model_id), never provider-wide.
7. Continuation avoids a degraded/truncated source model.
8. Repair prefers a healthy alternative over a degraded model.
9. No alternative model available: safe fallback still attempts eligible model.
10. ALLOW_PAID_FALLBACK=false remains strictly enforced.
11. Existing P0-1.2 provenance remains intact; no secrets/prompts in cooldown metadata.
12. Thread-safe and bounded tracker state.
"""

import json
import threading

import pytest

from app.agent.task_failover import (
    ModelDegradationTracker,
    SafeFileStaging,
    TaskFailoverEngine,
    default_output_validator,
    is_under_generated_code_batch,
    model_degradation_tracker,
)
from app.core.exceptions import ProviderTimeoutError
from app.database.models import ModelConfiguration, Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from tests.conftest import MockAIProvider


@pytest.fixture(autouse=True)
def _reset_degradation_tracker():
    model_degradation_tracker.clear()
    yield
    model_degradation_tracker.clear()


def _seed_code_models(db, rows):
    db.query(ModelConfiguration).filter(ModelConfiguration.capability.in_(("code", "chat"))).delete()
    for provider, model_id, priority, tier in rows:
        db.add(
            ModelConfiguration(
                provider=provider,
                model_id=model_id,
                capability="code",
                priority=priority,
                daily_limit=100,
                is_enabled=True,
                tier=tier,
            )
        )
    db.commit()


def _make_task(db, user_id: str, cp=None):
    t = Task(
        user_id=user_id,
        title="Gen step",
        description="Generate files",
        task_type="code",
        status="running",
        context_json={"key": "build_backend"},
        checkpoint_json=cp or {},
    )
    db.add(t)
    db.commit()
    return t


def test_repeated_timeouts_and_incomplete_responses_trigger_cooldown_and_expire():
    tracker = ModelDegradationTracker(threshold=2, window_seconds=300.0, cooldown_seconds=180.0)

    # First timeout does NOT trigger cooldown
    r1 = tracker.record_failure("gemini", "gemini-3.1-flash-lite", "timeout", now=1000.0)
    assert r1["cooldown_active"] is False
    assert tracker.is_degraded("gemini", "gemini-3.1-flash-lite", now=1000.0) is False

    # Second timeout triggers 3-minute cooldown
    r2 = tracker.record_failure("gemini", "gemini-3.1-flash-lite", "timeout", now=1020.0)
    assert r2["cooldown_active"] is True
    assert 120.0 <= r2["remaining_seconds"] <= 300.0
    assert tracker.is_degraded("gemini", "gemini-3.1-flash-lite", now=1100.0) is True

    # Cooldown expires automatically after 180s
    assert tracker.is_degraded("gemini", "gemini-3.1-flash-lite", now=1201.0) is False
    assert tracker.get_snapshot(now=1201.0) == []

    # Repeated incomplete_result triggers cooldown
    tracker.record_failure("cohere", "command-a-03-2025", "incomplete_result", now=2000.0)
    assert tracker.is_degraded("cohere", "command-a-03-2025", now=2001.0) is False
    tracker.record_failure("cohere", "command-a-03-2025", "incomplete_result", now=2010.0)
    cd = tracker.get_cooldown("cohere", "command-a-03-2025", now=2015.0)
    assert cd is not None
    assert cd["reason"] == "incomplete_result"


def test_isolated_short_valid_response_does_not_trigger_cooldown():
    tracker = ModelDegradationTracker(threshold=2, window_seconds=300.0, cooldown_seconds=180.0)
    assert is_under_generated_code_batch(files_received=1, files_expected=1, tokens_out=40) is False
    assert is_under_generated_code_batch(files_received=1, files_expected=4, tokens_out=80) is True

    # One under-generated batch alone does NOT cool down
    tracker.record_success("gemini", "gemini-3.1-flash-lite", under_generated=True, now=100.0)
    assert tracker.is_degraded("gemini", "gemini-3.1-flash-lite", now=101.0) is False

    # A healthy response resets the streak
    tracker.record_success("gemini", "gemini-3.1-flash-lite", under_generated=False, now=105.0)
    tracker.record_success("gemini", "gemini-3.1-flash-lite", under_generated=True, now=110.0)
    assert tracker.is_degraded("gemini", "gemini-3.1-flash-lite", now=111.0) is False

    # Two consecutive under-generated batches DO trigger cooldown
    tracker.record_success("gemini", "gemini-3.1-flash-lite", under_generated=True, now=120.0)
    assert tracker.is_degraded("gemini", "gemini-3.1-flash-lite", now=121.0) is True


def test_degradation_isolated_by_model_id_and_bounded_thread_safe():
    tracker = ModelDegradationTracker(threshold=2, window_seconds=300.0, cooldown_seconds=180.0, max_entries=12)
    tracker.record_failure("gemini", "gemini-3.1-flash-lite", "empty_response", now=500.0)
    tracker.record_failure("gemini", "gemini-3.1-flash-lite", "empty_response", now=505.0)
    assert tracker.is_degraded("gemini", "gemini-3.1-flash-lite", now=510.0) is True
    # Different model on the SAME provider is NOT degraded
    assert tracker.is_degraded("gemini", "gemini-2.5-pro", now=510.0) is False

    # Thread-safe bounded eviction
    def _worker(idx: int):
        for j in range(5):
            tracker.record_failure("openrouter", f"model-{idx}-{j}", "timeout", now=600.0 + idx)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(tracker._entries) <= 12


@pytest.mark.asyncio
async def test_continuation_and_repair_avoid_degraded_model_and_preserve_provenance(
    db_session, restore_providers
):
    user = User(email="deg1@example.com", full_name="Deg1", password_hash="x")
    db_session.add(user)
    db_session.commit()
    _seed_code_models(
        db_session,
        [
            ("gemini", "gemini-3.1-flash-lite", 1, "free"),
            ("gemini", "gemini-2.5-pro", 2, "free"),
            ("gemini", "paid-model-x", 0, "paid"),
        ],
    )

    called_models: list[str] = []

    class RecordingProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            called_models.append(model_id)
            return ProviderChatResponse(
                content="=== FILE: a.py ===\n```python\nX = 1\n```\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
                tokens_out=220,
                raw_metadata={"finish_reason": "STOP", "truncated": False},
            )

    restore_providers.register(RecordingProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    # Cool down flash-lite via repeated truncated_output
    model_degradation_tracker.record_failure("gemini", "gemini-3.1-flash-lite", "truncated_output")
    model_degradation_tracker.record_failure("gemini", "gemini-3.1-flash-lite", "truncated_output")

    existing_prov = [
        {
            "batch_key": "backend_core",
            "provider": "gemini",
            "model_id": "gemini-3.1-flash-lite",
            "tokens_out": 200,
            "output_chars": 800,
            "finish_reason": "length",
            "truncated": True,
            "files_received": 1,
            "files_expected": 2,
        }
    ]
    task = _make_task(
        db_session,
        user.id,
        cp={"batch_provenance": existing_prov, "file_provenance": {"b.py": {"batch_key": "backend_core", "provider": "gemini", "model_id": "gemini-3.1-flash-lite", "version": 1}}},
    )
    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))

    # 1. Continuation avoids degraded flash-lite, picks healthy 2.5-pro, never touches paid-model-x
    resp_cont = await engine.execute_step_with_failover(
        db=db_session,
        task_obj=task,
        parent_task=None,
        user_id=user.id,
        capability="code",
        system_prompt="sys",
        user_prompt="CONTINUATION FOR: build shop\nGenerate a.py",
        original_request="build shop",
        plan_steps=[],
        completed_subtasks=[],
        remaining_work=[],
        staging=SafeFileStaging(),
        output_validator=lambda txt: default_output_validator(txt, expect_files=True),
    )
    assert resp_cont.model_id == "gemini-2.5-pro"
    assert "paid-model-x" not in called_models
    assert task.checkpoint_json["batch_provenance"] == existing_prov
    assert task.checkpoint_json["file_provenance"]["b.py"]["model_id"] == "gemini-3.1-flash-lite"
    avoided = task.checkpoint_json["degradation_avoided"]
    assert any(a["model_id"] == "gemini-3.1-flash-lite" for a in avoided)
    assert "api_key" not in json.dumps(avoided).lower()
    assert "CONTINUATION FOR" not in json.dumps(avoided)

    # 2. Repair also prefers healthy alternative (2.5-pro)
    resp_rep = await engine.execute_step_with_failover(
        db=db_session,
        task_obj=task,
        parent_task=None,
        user_id=user.id,
        capability="code",
        system_prompt="sys",
        user_prompt="Fix the following issues (repair attempt 1/2).",
        original_request="build shop",
        plan_steps=[],
        completed_subtasks=[],
        remaining_work=[],
        staging=SafeFileStaging(),
        output_validator=lambda txt: default_output_validator(txt, expect_files=True),
    )
    assert resp_rep.model_id == "gemini-2.5-pro"
    assert "paid-model-x" not in called_models


@pytest.mark.asyncio
async def test_no_healthy_alternative_still_falls_back_safely(db_session, restore_providers):
    user = User(email="deg2@example.com", full_name="Deg2", password_hash="x")
    db_session.add(user)
    db_session.commit()
    _seed_code_models(db_session, [("gemini", "gemini-3.1-flash-lite", 1, "free")])

    restore_providers.register(
        MockAIProvider("gemini", configured=True, reply_text="=== FILE: ok.py ===\n```python\nA = 1\n```\n=== END FILE ===\n")
    )
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    # Even when the ONLY eligible model is degraded/excluded, failover still attempts it safely
    model_degradation_tracker.record_failure("gemini", "gemini-3.1-flash-lite", "timeout")
    model_degradation_tracker.record_failure("gemini", "gemini-3.1-flash-lite", "timeout")

    task = _make_task(db_session, user.id)
    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    resp = await engine.execute_step_with_failover(
        db=db_session,
        task_obj=task,
        parent_task=None,
        user_id=user.id,
        capability="code",
        system_prompt="sys",
        user_prompt="Generate ok.py",
        original_request="demo",
        plan_steps=[],
        completed_subtasks=[],
        remaining_work=[],
        staging=SafeFileStaging(),
        exclude_pairs={("gemini", "gemini-3.1-flash-lite")},
        output_validator=lambda txt: default_output_validator(txt, expect_files=True),
    )
    assert resp.model_id == "gemini-3.1-flash-lite"


@pytest.mark.asyncio
async def test_live_repeated_timeouts_inside_failover_trigger_cooldown(db_session, restore_providers):
    user = User(email="deg3@example.com", full_name="Deg3", password_hash="x")
    db_session.add(user)
    db_session.commit()
    _seed_code_models(
        db_session,
        [
            ("gemini", "gemini-3.1-flash-lite", 1, "free"),
            ("gemini", "gemini-2.5-pro", 2, "free"),
        ],
    )

    class FlakyProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            if model_id == "gemini-3.1-flash-lite":
                raise ProviderTimeoutError(internal_detail="timeout")
            return ProviderChatResponse(
                content="=== FILE: ok.py ===\n```python\nA = 1\n```\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
                tokens_out=200,
            )

    restore_providers.register(FlakyProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    for _ in range(2):
        task = _make_task(db_session, user.id)
        resp = await engine.execute_step_with_failover(
            db=db_session,
            task_obj=task,
            parent_task=None,
            user_id=user.id,
            capability="code",
            system_prompt="sys",
            user_prompt="Generate ok.py",
            original_request="demo",
            plan_steps=[],
            completed_subtasks=[],
            remaining_work=[],
            staging=SafeFileStaging(),
        )
        assert resp.model_id == "gemini-2.5-pro"

    assert model_degradation_tracker.is_degraded("gemini", "gemini-3.1-flash-lite") is True
    assert model_degradation_tracker.is_degraded("gemini", "gemini-2.5-pro") is False
