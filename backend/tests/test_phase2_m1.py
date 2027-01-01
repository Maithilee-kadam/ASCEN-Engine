import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine, inspect, text
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    BudgetExceededError,
    NotFoundError,
    ProviderTimeoutError,
    TaskCancelledError,
)
from app.database.models import UsageRecord, User
from app.database.session import _ensure_usage_record_columns
from app.integrations.base import ChatMessage, ProviderChatResponse
from app.integrations.gemini import GeminiProvider, _parse_gemini_usage
from app.router.omni_router import OmniRouter
from app.router.quota import QuotaTracker
from app.router.token_budget import (
    BudgetLimits,
    TokenBudgetService,
    compute_accounting_total,
)
from app.security.api_keys import refresh_dynamic_key_cache
from app.tasks.executor import task_executor
from app.tasks.manager import cancellation_registry, task_manager
from tests.conftest import MockAIProvider, register_and_login


def _make_user(db_session, email: str = "m1@example.com") -> User:
    u = User(email=email, full_name="M1 User", password_hash="hashed")
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


# ---------------- Token Usage Tracking ----------------

def test_gemini_usage_metadata_parsing_and_missing_fields():
    # Full metadata including thinking & cached tokens
    p_in, p_out, p_think, p_cached, p_tot = _parse_gemini_usage({
        "promptTokenCount": 1000,
        "candidatesTokenCount": 250,
        "thoughtsTokenCount": 400,
        "cachedContentTokenCount": 600,
        "totalTokenCount": 1650,
    })
    assert (p_in, p_out, p_think, p_cached, p_tot) == (1000, 250, 400, 600, 1650)

    # Missing metadata stays None (never invents counts)
    assert _parse_gemini_usage({}) == (None, None, None, None, None)
    assert _parse_gemini_usage(None) == (None, None, None, None, None)
    assert _parse_gemini_usage({"promptTokenCount": 50}) == (50, None, None, None, None)
    assert _parse_gemini_usage({"thoughtsTokenCount": True, "candidatesTokenCount": "bad"}) == (
        None, None, None, None, None
    )


@pytest.mark.asyncio
async def test_gemini_provider_returns_thinking_and_cached_tokens(monkeypatch):
    from app.integrations import gemini as gemini_mod

    monkeypatch.setattr(gemini_mod, "get_effective_api_key", lambda p, user_id=None: "AIzaSyMockKey1234567890")
    monkeypatch.setattr(gemini_mod, "get_provider_base_url", lambda p: "https://generativelanguage.googleapis.com/v1beta")

    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Done"}]}}],
        "usageMetadata": {
            "promptTokenCount": 120,
            "candidatesTokenCount": 30,
            "thoughtsTokenCount": 80,
            "cachedContentTokenCount": 50,
            "totalTokenCount": 230,
        },
    }
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.return_value = fake_resp

    with patch("app.integrations.gemini.httpx.AsyncClient", return_value=mock_client):
        res = await GeminiProvider().generate_chat(
            [ChatMessage(role="user", content="hi")],
            model_id="gemini-3.1-flash-lite",
        )
    assert res.content == "Done"
    assert res.tokens_in == 120
    assert res.tokens_out == 30
    assert res.tokens_thinking == 80
    assert res.tokens_cached == 50
    assert res.total_tokens == 230


def test_accounting_total_does_not_double_count_cached_tokens():
    # Uses total_tokens verbatim when provided
    assert compute_accounting_total(1000, 200, 300, 600, total_tokens=1500) == 1500
    # Without total_tokens: sums in + out + thinking; NEVER adds cached on top of in
    assert compute_accounting_total(1000, 200, 300, 600, total_tokens=None) == 1500
    # Missing metadata yields 0 cleanly
    assert compute_accounting_total(None, None, None, None, None) == 0


@pytest.mark.asyncio
async def test_failover_and_retry_do_not_double_count_tokens_or_turns(db_session, restore_providers):
    user = _make_user(db_session, "failover_m1@example.com")
    task = task_manager.create_task(db_session, user_id=user.id, title="Failover accounting")

    class _BackupWithThinking(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            self.calls.append({"model_id": model_id})
            return ProviderChatResponse(
                content="backup ok",
                provider=self.name,
                model_id=model_id,
                tokens_in=100,
                tokens_out=40,
                tokens_thinking=60,
                tokens_cached=50,
                total_tokens=200,
                latency_ms=10,
            )

    restore_providers.register(MockAIProvider("openrouter", configured=True, error=ProviderTimeoutError("slow")))
    restore_providers.register(_BackupWithThinking("gemini", configured=True))

    tracker = QuotaTracker()
    budget = TokenBudgetService(tracker=tracker)
    router = OmniRouter(registry=restore_providers, tracker=tracker, budget=budget)

    res = await router.route_chat(
        db_session,
        [ChatMessage(role="user", content="hello")],
        capability="chat",
        user_id=user.id,
        task_id=task.id,
    )
    assert res.content == "backup ok"
    assert budget.active_reservation_count() == 0

    rows = db_session.query(UsageRecord).filter(UsageRecord.task_id == task.id).all()
    failed_rows = [r for r in rows if not r.success]
    ok_rows = [r for r in rows if r.success]
    assert len(failed_rows) >= 1
    assert all(r.tokens_in == 0 and r.tokens_out == 0 and r.tokens_thinking == 0 and r.tokens_cached == 0 for r in failed_rows)
    assert len(ok_rows) == 1
    assert ok_rows[0].tokens_thinking == 60
    assert ok_rows[0].tokens_cached == 50

    totals = tracker.get_task_token_totals(db_session, user_id=user.id, task_id=task.id)
    assert totals["total_tokens"] == 200  # 100 + 40 + 60 (cached NOT double-counted)
    assert totals["turn_count"] == 1  # Only 1 logical turn!


def test_additive_usage_record_migration_preserves_existing_rows(tmp_path, monkeypatch):
    import app.database.session as session_mod

    db_file = tmp_path / "legacy.db"
    eng = create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    with eng.begin() as conn:
        conn.execute(text(
            """
            CREATE TABLE usage_records (
                id VARCHAR(36) PRIMARY KEY,
                user_id VARCHAR(36),
                provider VARCHAR(48) NOT NULL,
                model_id VARCHAR(160) NOT NULL,
                capability VARCHAR(48) NOT NULL,
                tier VARCHAR(16) NOT NULL DEFAULT 'free',
                usage_date VARCHAR(10) NOT NULL,
                tokens_in INTEGER NOT NULL DEFAULT 0,
                tokens_out INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                success BOOLEAN NOT NULL DEFAULT 1,
                error_code VARCHAR(64),
                was_fallback BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        ))
        conn.execute(text(
            """
            INSERT INTO usage_records (id, user_id, provider, model_id, capability, usage_date, tokens_in, tokens_out, success)
            VALUES ('row-1', 'u-1', 'gemini', 'gemini-3.1-flash-lite', 'chat', '2026-12-23', 42, 18, 1)
            """
        ))

    monkeypatch.setattr(session_mod, "engine", eng)
    _ensure_usage_record_columns()
    # Idempotent second run must also succeed
    _ensure_usage_record_columns()

    cols = {c["name"] for c in inspect(eng).get_columns("usage_records")}
    assert "tokens_thinking" in cols
    assert "tokens_cached" in cols
    assert "conversation_id" in cols
    assert "task_id" in cols

    with eng.connect() as conn:
        row = conn.execute(
            text("SELECT id, tokens_in, tokens_out, tokens_thinking, tokens_cached FROM usage_records WHERE id = 'row-1'")
        ).fetchone()
    assert row == ("row-1", 42, 18, 0, 0)
    eng.dispose()


# ---------------- Budget Enforcement ----------------

def test_default_budget_settings_match_approved_limits():
    cfg = Settings(_env_file=None)
    assert cfg.AGENT_MAX_TASK_TOKENS == 120000
    assert cfg.AGENT_MAX_TURNS_PER_TASK == 24
    assert cfg.AGENT_MAX_USER_DAILY_TOKENS == 500000


def test_task_token_turn_and_daily_user_budget_limits(db_session):
    user_a = _make_user(db_session, "budget_a@example.com")
    user_b = _make_user(db_session, "budget_b@example.com")
    task_a = task_manager.create_task(db_session, user_id=user_a.id, title="Task A")
    tracker = QuotaTracker()
    budget = TokenBudgetService(tracker=tracker)

    # 1. Task token limit
    tracker.record(
        db_session, provider="gemini", model_id="m", capability="chat",
        user_id=user_a.id, task_id=task_a.id,
        tokens_in=600, tokens_out=200, tokens_thinking=200, tokens_cached=300, success=True,
    )
    limits_tok = BudgetLimits(max_task_tokens=1000, max_turns_per_task=10, max_user_daily_tokens=5000)
    with pytest.raises(BudgetExceededError) as exc_tok:
        budget.check_and_reserve(db_session, user_id=user_a.id, task_id=task_a.id, limits=limits_tok)
    assert exc_tok.value.budget_type == "task_tokens"
    assert exc_tok.value.used == 1000  # 600 + 200 + 200 (cached excluded!)
    assert budget.active_reservation_count() == 0

    # 2. Task turn limit
    limits_turn = BudgetLimits(max_task_tokens=10000, max_turns_per_task=1, max_user_daily_tokens=50000)
    with pytest.raises(BudgetExceededError) as exc_turn:
        budget.check_and_reserve(db_session, user_id=user_a.id, task_id=task_a.id, limits=limits_turn)
    assert exc_turn.value.budget_type == "task_turns"
    assert budget.active_reservation_count() == 0

    # 3. Daily user limit (User B remains unaffected!)
    limits_daily = BudgetLimits(max_task_tokens=10000, max_turns_per_task=10, max_user_daily_tokens=1000)
    with pytest.raises(BudgetExceededError) as exc_daily:
        budget.check_and_reserve(db_session, user_id=user_a.id, task_id=None, limits=limits_daily)
    assert exc_daily.value.budget_type == "daily_user_tokens"

    res_b = budget.check_and_reserve(db_session, user_id=user_b.id, task_id=None, limits=limits_daily)
    assert res_b.user_id == user_b.id
    budget.release_reservation(res_b)
    assert budget.active_reservation_count() == 0


def test_concurrent_budget_reservations_cannot_bypass_limit(db_session):
    user = _make_user(db_session, "conc_budget@example.com")
    tracker = QuotaTracker()
    budget = TokenBudgetService(tracker=tracker)
    limits = BudgetLimits(max_task_tokens=1000, max_turns_per_task=10, max_user_daily_tokens=1000)

    r1 = budget.check_and_reserve(db_session, user_id=user.id, estimated_tokens=700, limits=limits)
    try:
        with pytest.raises(BudgetExceededError) as exc:
            budget.check_and_reserve(db_session, user_id=user.id, estimated_tokens=500, limits=limits)
        assert exc.value.budget_type == "daily_user_tokens"
    finally:
        budget.release_reservation(r1)

    # Once released, capacity is available again
    r2 = budget.check_and_reserve(db_session, user_id=user.id, estimated_tokens=500, limits=limits)
    budget.release_reservation(r2)
    assert budget.active_reservation_count() == 0


@pytest.mark.asyncio
async def test_no_provider_call_after_budget_exceeded(db_session, restore_providers, monkeypatch):
    user = _make_user(db_session, "nocall@example.com")
    task = task_manager.create_task(db_session, user_id=user.id, title="No call after limit")
    cfg = get_settings()
    monkeypatch.setattr(cfg, "AGENT_MAX_TASK_TOKENS", 50)

    spy = MockAIProvider("openrouter", configured=True, reply_text="should not happen")
    restore_providers.register(spy)
    tracker = QuotaTracker()
    tracker.record(
        db_session, provider="openrouter", model_id="m", capability="chat",
        user_id=user.id, task_id=task.id, tokens_in=40, tokens_out=20, success=True,
    )
    router = OmniRouter(registry=restore_providers, tracker=tracker, budget=TokenBudgetService(tracker=tracker))

    with pytest.raises(BudgetExceededError):
        await router.route_chat(
            db_session, [ChatMessage(role="user", content="hi")],
            capability="chat", user_id=user.id, task_id=task.id,
        )
    assert spy.calls == []


# ---------------- Hard Asynchronous Cancellation ----------------

@pytest.mark.asyncio
async def test_hard_async_cancellation_aborts_inflight_and_preserves_state(db_session):
    user_a = _make_user(db_session, "cancel_a@example.com")
    user_b = _make_user(db_session, "cancel_b@example.com")
    task = task_manager.create_task(
        db_session, user_id=user_a.id, title="Long HTTP task"
    )
    saved_cp = {"step": "edit", "staged_files": ["src/app.py"]}
    saved_res = {"staged": True}
    task.checkpoint_json = saved_cp
    task.result_data = saved_res
    db_session.commit()

    started = asyncio.Event()
    interrupted = False

    async def slow_runner(t, _ctx):
        nonlocal interrupted
        started.set()
        try:
            await asyncio.sleep(30)  # Simulates slow in-flight provider HTTP call
            return "never", {}
        except asyncio.CancelledError:
            interrupted = True
            raise

    # User B cannot cancel User A's task
    with pytest.raises(NotFoundError):
        await task_manager.cancel_task(db_session, user_b.id, task.id)

    exec_task = asyncio.create_task(task_executor.execute_dag(db_session, [task], slow_runner))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Confirm handle is actively registered while in flight
    assert cancellation_registry.has_active_handles(task.id) is True

    # User B cannot cancel User A's live handle directly
    assert cancellation_registry.cancel(task.id, user_id=user_b.id) is False

    t0 = time.perf_counter()
    cancelled = await task_manager.cancel_task(db_session, user_a.id, task.id)
    assert cancelled.status == "cancelled"

    with pytest.raises(TaskCancelledError):
        await asyncio.wait_for(exec_task, timeout=2.0)
    elapsed = time.perf_counter() - t0

    assert interrupted is True
    assert elapsed < 2.0  # Aborted immediately, did NOT wait 30s!
    assert cancellation_registry.has_active_handles(task.id) is False

    # Checkpoint and result_data preserved intact
    db_session.refresh(task)
    assert task.status == "cancelled"
    assert task.checkpoint_json == saved_cp
    assert task.result_data == saved_res

    # History contains cancellation event
    assert any(h.status == "cancelled" for h in task.history)

    # Repeating cancel on an already-cancelled task is safe/idempotent
    again = await task_manager.cancel_task(db_session, user_a.id, task.id)
    assert again.status == "cancelled"


@pytest.mark.asyncio
async def test_cancellation_handles_released_on_success_and_failure(db_session):
    user = _make_user(db_session, "cleanup@example.com")
    t_ok = task_manager.create_task(db_session, user_id=user.id, title="OK task")
    t_fail = task_manager.create_task(db_session, user_id=user.id, title="Fail task")

    async def ok_runner(_t, _ctx):
        assert cancellation_registry.has_active_handles(t_ok.id) is True
        return "done", {}

    async def fail_runner(_t, _ctx):
        assert cancellation_registry.has_active_handles(t_fail.id) is True
        raise RuntimeError("boom")

    await task_executor.execute_dag(db_session, [t_ok], ok_runner)
    assert cancellation_registry.has_active_handles(t_ok.id) is False

    with pytest.raises(RuntimeError):
        await task_executor.execute_dag(db_session, [t_fail], fail_runner)
    assert cancellation_registry.has_active_handles(t_fail.id) is False


@pytest.mark.asyncio
async def test_cancel_aborts_mocked_inflight_httpx_request(db_session, monkeypatch):
    from app.integrations import gemini as gemini_mod

    monkeypatch.setattr(gemini_mod, "get_effective_api_key", lambda p, user_id=None: "AIzaSyMockKey1234567890")
    monkeypatch.setattr(gemini_mod, "get_provider_base_url", lambda p: "https://generativelanguage.googleapis.com/v1beta")

    user = _make_user(db_session, "httpcancel@example.com")
    task = task_manager.create_task(db_session, user_id=user.id, title="In-flight httpx")
    req_started = asyncio.Event()
    post_cancelled = False

    async def hanging_post(*_args, **_kwargs):
        nonlocal post_cancelled
        req_started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            post_cancelled = True
            raise

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.side_effect = hanging_post

    async def runner(_t, _ctx):
        with patch("app.integrations.gemini.httpx.AsyncClient", return_value=mock_client):
            resp = await GeminiProvider().generate_chat(
                [ChatMessage(role="user", content="slow request")],
                model_id="gemini-3.1-flash-lite",
            )
            return resp.content, {}

    exec_task = asyncio.create_task(task_executor.execute_dag(db_session, [task], runner))
    await asyncio.wait_for(req_started.wait(), timeout=2.0)

    t0 = time.perf_counter()
    await task_manager.cancel_task(db_session, user.id, task.id)
    with pytest.raises(TaskCancelledError):
        await asyncio.wait_for(exec_task, timeout=2.0)

    assert post_cancelled is True
    assert (time.perf_counter() - t0) < 2.0
    assert cancellation_registry.has_active_handles(task.id) is False


# ---------------- M1 Audit: Preflight Capping, Reconciliation & Turn Counting ----------------

@pytest.mark.asyncio
async def test_route_chat_caps_max_output_tokens_and_reconciles_actual_usage(
    db_session, restore_providers, monkeypatch
):
    from app.router.token_budget import estimate_input_tokens

    user = _make_user(db_session, "cap_audit@example.com")
    task = task_manager.create_task(db_session, user_id=user.id, title="Output cap audit")
    cfg = get_settings()
    monkeypatch.setattr(cfg, "AGENT_MAX_TASK_TOKENS", 120000)

    captured_max_tokens: list[int] = []
    seen_reserved_during_call: list[int] = []
    budget = TokenBudgetService(tracker=QuotaTracker())

    class _CapturingProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            captured_max_tokens.append(max_tokens)
            seen_reserved_during_call.append(budget.active_reserved_tokens(user_id=user.id, task_id=task.id))
            return ProviderChatResponse(
                content="capped ok",
                provider=self.name,
                model_id=model_id,
                tokens_in=10,
                tokens_out=25,
                tokens_thinking=15,
                total_tokens=50,
                latency_ms=5,
            )

    restore_providers.register(_CapturingProvider("openrouter", configured=True))
    budget.tracker.record(
        db_session, provider="openrouter", model_id="m", capability="chat",
        user_id=user.id, task_id=task.id, tokens_in=119800, tokens_out=0, success=True,
    )
    router = OmniRouter(registry=restore_providers, tracker=budget.tracker, budget=budget)
    msgs = [ChatMessage(role="user", content="Short prompt")]
    est_in = estimate_input_tokens(msgs)

    res = await router.route_chat(
        db_session, msgs, capability="chat", user_id=user.id, task_id=task.id, max_tokens=4000
    )
    assert res.content == "capped ok"
    # Remaining budget was 200; provider MUST have been capped so est_in + max_tokens <= 200
    expected_cap = 200 - est_in
    assert captured_max_tokens == [expected_cap]
    assert seen_reserved_during_call == [200]
    # Reconciled cleanly: temporary reservation released, actual 50 tokens persisted (total 119850)
    assert budget.active_reservation_count() == 0
    totals = budget.tracker.get_task_token_totals(db_session, user_id=user.id, task_id=task.id)
    assert totals["total_tokens"] == 119850


@pytest.mark.asyncio
async def test_route_chat_and_task_failover_block_when_input_exceeds_remaining_budget(
    db_session, restore_providers, monkeypatch
):
    from app.agent.task_failover import SafeFileStaging, TaskFailoverEngine

    user = _make_user(db_session, "in_headroom@example.com")
    task = task_manager.create_task(db_session, user_id=user.id, title="Input exceeds remaining")
    cfg = get_settings()
    monkeypatch.setattr(cfg, "AGENT_MAX_TASK_TOKENS", 120000)

    spy = MockAIProvider("openrouter", configured=True, reply_text="should not run")
    restore_providers.register(spy)
    tracker = QuotaTracker()
    budget = TokenBudgetService(tracker=tracker)
    tracker.record(
        db_session, provider="openrouter", model_id="m", capability="chat",
        user_id=user.id, task_id=task.id, tokens_in=119995, tokens_out=0, success=True,
    )
    router = OmniRouter(registry=restore_providers, tracker=tracker, budget=budget)

    # 1. OmniRouter.route_chat blocks before calling provider
    with pytest.raises(BudgetExceededError) as exc1:
        await router.route_chat(
            db_session, [ChatMessage(role="user", content="Prompt larger than 5 tokens")],
            capability="chat", user_id=user.id, task_id=task.id, max_tokens=500,
        )
    assert exc1.value.budget_type == "task_tokens"
    assert spy.calls == []
    assert budget.active_reservation_count() == 0

    # 2. TaskFailoverEngine.execute_step_with_failover also blocks before calling provider
    failover = TaskFailoverEngine(router=router, budget=budget)
    with pytest.raises(BudgetExceededError) as exc2:
        await failover.execute_step_with_failover(
            db_session,
            task_obj=task,
            parent_task=None,
            user_id=user.id,
            capability="chat",
            system_prompt="System prompt",
            user_prompt="User prompt exceeding remaining 5 tokens",
            original_request="Test",
            plan_steps=[],
            completed_subtasks=[],
            remaining_work=[],
            staging=SafeFileStaging(),
            max_tokens=500,
        )
    assert exc2.value.budget_type == "task_tokens"
    assert spy.calls == []
    assert budget.active_reservation_count() == 0


@pytest.mark.asyncio
async def test_concurrent_route_chat_requests_cannot_bypass_remaining_budget(
    db_session, restore_providers, monkeypatch
):
    user = _make_user(db_session, "conc_route@example.com")
    task = task_manager.create_task(db_session, user_id=user.id, title="Concurrent route")
    cfg = get_settings()
    monkeypatch.setattr(cfg, "AGENT_MAX_TASK_TOKENS", 100)
    monkeypatch.setattr(cfg, "AGENT_MAX_USER_DAILY_TOKENS", 100)

    entered = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    class _SlowProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            nonlocal call_count
            call_count += 1
            entered.set()
            await release.wait()
            return ProviderChatResponse(
                content="only one",
                provider=self.name,
                model_id=model_id,
                tokens_in=6,
                tokens_out=40,
                total_tokens=46,
                latency_ms=5,
            )

    restore_providers.register(_SlowProvider("openrouter", configured=True))
    budget = TokenBudgetService(tracker=QuotaTracker())
    router = OmniRouter(registry=restore_providers, tracker=budget.tracker, budget=budget)

    # First call reserves full 100-token remaining budget (est_in + capped max_out = 100)
    t1 = asyncio.create_task(
        router.route_chat(
            db_session, [ChatMessage(role="user", content="hi")],
            capability="chat", user_id=user.id, task_id=task.id, max_tokens=100,
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    # Second concurrent call sees 0 remaining headroom and MUST fail before calling provider
    with pytest.raises(BudgetExceededError) as exc:
        await router.route_chat(
            db_session, [ChatMessage(role="user", content="hi")],
            capability="chat", user_id=user.id, task_id=task.id, max_tokens=100,
        )
    assert exc.value.budget_type == "task_tokens"

    release.set()
    res = await t1
    assert res.content == "only one"
    assert call_count == 1
    assert budget.active_reservation_count() == 0


@pytest.mark.asyncio
async def test_turn_counting_persists_across_releases_and_excludes_failed_retries(
    db_session, restore_providers, monkeypatch
):
    user = _make_user(db_session, "turns12@example.com")
    task = task_manager.create_task(db_session, user_id=user.id, title="12 turn boundary")
    cfg = get_settings()
    monkeypatch.setattr(cfg, "AGENT_MAX_TURNS_PER_TASK", 12)
    monkeypatch.setattr(cfg, "AGENT_MAX_TASK_TOKENS", 120000)

    tracker = QuotaTracker()
    budget = TokenBudgetService(tracker=tracker)

    # Turns 1..11 succeed normally; releasing reservations must NEVER erase turn count
    restore_providers.register(MockAIProvider("openrouter", configured=True, reply_text="ok"))
    router = OmniRouter(registry=restore_providers, tracker=tracker, budget=budget)
    for idx in range(11):
        await router.route_chat(
            db_session, [ChatMessage(role="user", content=f"turn {idx + 1}")],
            capability="chat", user_id=user.id, task_id=task.id,
        )
        assert budget.active_reservation_count() == 0
        assert tracker.get_task_token_totals(db_session, user_id=user.id, task_id=task.id)["turn_count"] == idx + 1

    # Turn 12: primary fails (timeout) -> backup succeeds; must count as EXACTLY 1 logical turn!
    spy_fail = MockAIProvider("openrouter", configured=True, error=ProviderTimeoutError("timeout"))
    spy_ok = MockAIProvider("gemini", configured=True, reply_text="backup turn 12")
    restore_providers.register(spy_fail)
    restore_providers.register(spy_ok)

    res12 = await router.route_chat(
        db_session, [ChatMessage(role="user", content="turn 12")],
        capability="chat", user_id=user.id, task_id=task.id,
    )
    assert res12.content == "backup turn 12"
    assert budget.active_reservation_count() == 0
    assert tracker.get_task_token_totals(db_session, user_id=user.id, task_id=task.id)["turn_count"] == 12

    # Turn 13 MUST be blocked before calling any provider!
    calls_before_13 = len(spy_fail.calls) + len(spy_ok.calls)
    with pytest.raises(BudgetExceededError) as exc:
        await router.route_chat(
            db_session, [ChatMessage(role="user", content="turn 13")],
            capability="chat", user_id=user.id, task_id=task.id,
        )
    assert exc.value.budget_type == "task_turns"
    assert exc.value.limit == 12
    assert exc.value.used == 12
    assert len(spy_fail.calls) + len(spy_ok.calls) == calls_before_13

