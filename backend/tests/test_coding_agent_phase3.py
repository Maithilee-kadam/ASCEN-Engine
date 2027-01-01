"""Phase 3 tests: A–E phase tracking & safe budget-exhausted continuation tasks."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.coding_loop import (
    _MAX_CONTINUATION_DEPTH,
    CodingAgentLoop,
    _can_continue_task,
    _normalize_plan_steps,
)
from app.core.exceptions import AscenException, BudgetExceededError
from app.database.models import CodeWorkspace, Task, User
from app.database.session import Base
from app.integrations.base import ProviderChatResponse, ToolCall
from app.router.token_budget import BudgetLimits, BudgetSnapshot
from app.sandbox.universal_verifier import UniversalVerificationEngine


class _NoDockerRunner:
    def detect_availability(self):
        return {"available": False, "reason": "Docker mocked off"}

    async def execute_in_sandbox(self, **_kwargs):
        raise AssertionError("Must never invoke Docker in Phase 3 tests")


def _make_db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'phase3.db'}")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    user = User(email="p3@example.com", password_hash="x", full_name="Phase 3")
    db.add(user)
    db.commit()
    db.refresh(user)
    ws = CodeWorkspace(
        user_id=user.id,
        name="p3-school",
        profile_json={"entry_points": ["frontend/src/main.jsx"]},
        file_manifest_json=[],
        conversation_history_json=[],
    )
    db.add(ws)
    db.commit()
    db.refresh(ws)
    return eng, db, user, ws


def _fake_budget(*, daily_used=1000, daily_reserved=0, daily_limit=500000, task_limit=120000, turn_limit=12):
    return SimpleNamespace(
        get_snapshot=lambda _db, *, user_id, task_id=None: BudgetSnapshot(
            user_id=user_id,
            task_id=task_id,
            task_tokens_used=0,
            task_tokens_reserved=0,
            task_turns_used=0,
            task_turns_reserved=0,
            daily_tokens_used=daily_used,
            daily_tokens_reserved=daily_reserved,
            limits=BudgetLimits(
                max_task_tokens=task_limit,
                max_turns_per_task=turn_limit,
                max_user_daily_tokens=daily_limit,
            ),
        )
    )


def _base_react_files():
    return {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"^18.2.0"}}',
        "frontend/src/main.jsx": "import App from './App.jsx'; export default App;\n",
        "frontend/src/App.jsx": "export default function App() { return <div>Home</div>; }\n",
    }


def _make_parent_task(db, user, ws, *, stop_reason="task_tokens", depth=0, root_id=None, status="failed", cp_override=None):
    default_steps = [
        {"key": "understand", "phase": "A", "title": "A", "status": "completed"},
        {"key": "plan", "phase": "B", "title": "B", "status": "completed"},
        {"key": "implement", "phase": "C", "title": "C", "status": "running"},
        {"key": "integrate", "phase": "D", "title": "D", "status": "incomplete"},
        {"key": "verify", "phase": "E", "title": "E", "status": "pending"},
    ]
    ctx = {
        "workspace_id": ws.id,
        "mode": "iterative_coding_loop",
        "stop_reason": stop_reason,
        "continuation_index": depth,
    }
    if root_id:
        ctx["root_task_id"] = root_id
    cp = {
        "mode": "iterative_coding_loop",
        "original_request": "Add Carousel and wire it into App.jsx",
        "plan_steps": default_steps,
        "phase_state": {s["key"]: s["status"] for s in default_steps},
        "current_phase": "implement",
        "completed_subtasks": ["understand", "plan"],
        "remaining_work": ["implement", "integrate", "verify"],
        "next_required_action": "Complete Phase D (integrate): wire frontend/src/components/Carousel.jsx.",
        "turns_used": 9,
        "repair_attempts": 1,
        "analyzed_files": ["frontend/src/App.jsx", "frontend/src/main.jsx"],
        "tool_trace": [{"tool": "propose_edit", "ok": True, "summary": "Staged create frontend/src/components/Carousel.jsx"}],
        "staged_manifest": [{"path": "frontend/src/components/Carousel.jsx", "action": "create"}],
        "generated_artifacts": [{"filename": "notes.txt"}],
        "errors_encountered": ["Task token budget reached (117,525/120,000 tokens)."],
        "verification_status": "PARTIALLY VERIFIED",
        "working_set": {
            "staged_files": ["frontend/src/components/Carousel.jsx"],
            "created_files": ["frontend/src/components/Carousel.jsx"],
            "analyzed_files": ["frontend/src/App.jsx", "frontend/src/main.jsx"],
            "verification_status": "PARTIALLY VERIFIED",
            "integration_warning_files": ["frontend/src/components/Carousel.jsx"],
        },
        "active_provider": "gemini",
        "active_model_id": "gemini-3.1-flash-lite",
        "stop_reason": stop_reason,
        "continuation_index": depth,
        "serialized_messages": [{"role": "system", "content": "HUGE" * 5000}],
    }
    if cp_override is not None:
        cp = cp_override
    task = Task(
        user_id=user.id,
        title="Agent: p3-school",
        description="Add Carousel",
        task_type="code",
        status=status,
        error_message="Limit hit",
        context_json=ctx,
        checkpoint_json=cp,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@pytest.mark.asyncio
async def test_phase_ae_tracking_honest_incomplete_when_unwired(tmp_path):
    """Creating an unwired file completes A/B/C but leaves D (integrate) incomplete."""
    eng, db, user, ws = _make_db(tmp_path)
    try:
        files = _base_react_files()
        calls = {"n": 0}

        async def _route(*_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="m",
                    tool_calls=[
                        ToolCall(
                            id="e1",
                            name="propose_edit",
                            arguments={
                                "path": "frontend/src/components/Carousel.jsx",
                                "content": "export default function Carousel() { return <div />; }\n",
                                "summary": "Add Carousel",
                            },
                        )
                    ],
                )
            return ProviderChatResponse(content="Done.", provider="mock", model_id="m")

        loop = CodingAgentLoop(
            router=SimpleNamespace(
                route_with_tools=_route,
                tracker=SimpleNamespace(
                    get_task_token_totals=lambda *_a, **_kw: {"total_tokens": 50, "turn_count": 1, "tokens_thinking": 0, "tokens_cached": 0},
                    get_user_daily_tokens=lambda *_a, **_kw: 50,
                ),
            ),
            ws_service=SimpleNamespace(
                read_all_files=lambda _ws: dict(files),
                resolve_workspace_file=lambda _u, _w, rel: (rel, tmp_path / rel),
                get_project_summary=lambda _ws, max_tree_lines=80: {"summary": "s", "entry_points": ["frontend/src/main.jsx"], "tree": "t"},
                sync_active_chat=lambda *_a, **_kw: None,
                save_staged_changes=lambda *_a, **_kw: None,
            ),
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
            budget=_fake_budget(),
        )
        with patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None):
            with patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None):
                res = await loop.run(db, ws=ws, user_id=user.id, instruction="Add Carousel", max_repairs_override=0)

        pstate = res["phase_state"]
        assert list(pstate.keys()) == ["understand", "plan", "implement", "integrate", "verify"]
        assert pstate["understand"] == "completed"
        assert pstate["plan"] == "completed"
        assert pstate["implement"] == "completed"
        assert pstate["integrate"] == "incomplete"  # Honest: Carousel.jsx is not wired!
        assert pstate["verify"] == "completed"

        task = db.query(Task).filter(Task.id == res["task_id"]).first()
        assert task.checkpoint_json["phase_state"] == pstate
        assert task.checkpoint_json["current_phase"] == "integrate"
        assert "Carousel.jsx" in (task.checkpoint_json["next_required_action"] or "")
    finally:
        db.close()
        eng.dispose()


def test_legacy_three_step_checkpoint_upgrades_cleanly():
    eng_dummy = SimpleNamespace(name="demo")
    loop = CodingAgentLoop()
    defaults = loop._build_initial_plan(eng_dummy, "req")
    legacy = [
        {"key": "understand", "status": "completed"},
        {"key": "implement", "status": "running"},
        {"key": "verify", "status": "pending"},
    ]
    upgraded = _normalize_plan_steps(legacy, defaults)
    assert [s["key"] for s in upgraded] == ["understand", "plan", "implement", "integrate", "verify"]
    by_k = {s["key"]: s["status"] for s in upgraded}
    assert by_k["understand"] == "completed"
    assert by_k["plan"] == "completed"
    assert by_k["implement"] == "running"
    assert by_k["integrate"] == "pending"
    assert by_k["verify"] == "pending"


def test_continuation_creation_for_token_and_turn_exhaustion_and_no_duplicates(tmp_path):
    eng, db, user, ws = _make_db(tmp_path)
    try:
        for reason in ("task_tokens", "task_turns", "max_turns_exceeded"):
            parent = _make_parent_task(db, user, ws, stop_reason=reason)
            loop = CodingAgentLoop(budget=_fake_budget(daily_used=120000, daily_limit=500000))

            cont = loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=parent)
            assert cont.id != parent.id
            assert cont.status == "pending"
            # Parent-child linkage preserved without mutating parent status/history
            db.refresh(parent)
            assert parent.status == "failed"
            assert parent.context_json["continued_by_task_id"] == cont.id
            assert cont.context_json["parent_task_id"] == parent.id
            assert cont.context_json["root_task_id"] == parent.id
            assert cont.context_json["continuation_index"] == 1
            # Phase A–E, working set, artifacts, staged manifest preserved; turns reset; bloated history omitted
            ccp = cont.checkpoint_json
            assert ccp["completed_subtasks"] == ["understand", "plan"]
            assert ccp["phase_state"]["integrate"] == "incomplete"
            assert ccp["working_set"]["integration_warning_files"] == ["frontend/src/components/Carousel.jsx"]
            assert ccp["staged_manifest"] == [{"path": "frontend/src/components/Carousel.jsx", "action": "create"}]
            assert ccp["generated_artifacts"] == [{"filename": "notes.txt"}]
            assert ccp["turns_used"] == 0
            assert "serialized_messages" not in ccp

            # Duplicate request refused cleanly with 409 continuation_already_exists
            with pytest.raises(AscenException) as dup_exc:
                loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=parent)
            assert dup_exc.value.status_code == 409
            assert dup_exc.value.error_code == "continuation_already_exists"
            assert dup_exc.value.internal_detail == cont.id
    finally:
        db.close()
        eng.dispose()


def test_daily_budget_exhaustion_blocks_continuation_and_max_depth_enforced(tmp_path):
    eng, db, user, ws = _make_db(tmp_path)
    try:
        # 1. Parent stopped on daily_user_tokens -> blocked immediately
        p_daily = _make_parent_task(db, user, ws, stop_reason="daily_user_tokens")
        loop = CodingAgentLoop(budget=_fake_budget(daily_used=500000, daily_limit=500000))
        assert _can_continue_task(p_daily) is False
        with pytest.raises(BudgetExceededError) as exc1:
            loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=p_daily)
        assert exc1.value.budget_type == "daily_user_tokens"

        # 2. Parent stopped on task_tokens, but user daily budget is now full -> blocked, no orphan row
        p_tok = _make_parent_task(db, user, ws, stop_reason="task_tokens")
        before_cnt = db.query(Task).count()
        with pytest.raises(BudgetExceededError) as exc2:
            loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=p_tok)
        assert exc2.value.budget_type == "daily_user_tokens"
        assert db.query(Task).count() == before_cnt

        # 3. Repeated continuation exhaustion caps at _MAX_CONTINUATION_DEPTH
        ok_loop = CodingAgentLoop(budget=_fake_budget(daily_used=1000, daily_limit=500000))
        current = p_tok
        root_id = p_tok.id
        for expected_depth in range(1, _MAX_CONTINUATION_DEPTH + 1):
            nxt = ok_loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=current)
            assert nxt.context_json["continuation_index"] == expected_depth
            assert nxt.context_json["root_task_id"] == root_id
            # Simulate exhaustion of this continuation too
            nxt.status = "failed"
            nctx = dict(nxt.context_json or {})
            nctx["stop_reason"] = "task_tokens"
            nxt.context_json = nctx
            ncp = dict(nxt.checkpoint_json or {})
            ncp["stop_reason"] = "task_tokens"
            nxt.checkpoint_json = ncp
            db.commit()
            current = nxt

        assert _can_continue_task(current) is False
        with pytest.raises(AscenException) as cap_exc:
            ok_loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=current)
        assert cap_exc.value.status_code == 429
        assert cap_exc.value.error_code == "continuation_limit_reached"
    finally:
        db.close()
        eng.dispose()


def test_missing_checkpoint_refused_safely(tmp_path):
    eng, db, user, ws = _make_db(tmp_path)
    try:
        bad = _make_parent_task(db, user, ws, stop_reason="task_tokens", cp_override={})
        loop = CodingAgentLoop(budget=_fake_budget())
        with pytest.raises(AscenException) as exc:
            loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=bad)
        assert exc.value.error_code == "missing_checkpoint"
    finally:
        db.close()
        eng.dispose()


@pytest.mark.asyncio
async def test_continuation_run_preserves_overlay_phases_and_chain_tokens(tmp_path):
    """Running a continuation task restores staged overlay & completed A/B phases, sends compact handoff
    prompt, wires Carousel.jsx, and reports accurate chain_tokens_used across parent + child."""
    eng, db, user, ws = _make_db(tmp_path)
    try:
        base = _base_react_files()
        # Simulate staged edit persisted from parent task
        ws.staged_changes_json = {
            "status": "pending",
            "edits": [
                {
                    "path": "frontend/src/components/Carousel.jsx",
                    "action": "create",
                    "language": "javascript",
                    "original_content": None,
                    "updated_content": "export default function Carousel() { return <div />; }\n",
                    "diff": "",
                    "summary": "Add Carousel",
                }
            ],
        }
        db.commit()

        parent = _make_parent_task(db, user, ws, stop_reason="task_tokens")
        seen_bootstrap = {"text": ""}

        def _totals_for(_db, *, user_id, task_id):
            if task_id == parent.id:
                return {"total_tokens": 117525, "turn_count": 9, "tokens_thinking": 0, "tokens_cached": 0}
            return {"total_tokens": 2400, "turn_count": 2, "tokens_thinking": 0, "tokens_cached": 0}

        calls = {"n": 0}

        async def _route(*_a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                seen_bootstrap["text"] = kw["messages"][1].content
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="m",
                    tool_calls=[
                        ToolCall(
                            id="w1",
                            name="replace_in_file",
                            arguments={
                                "path": "frontend/src/App.jsx",
                                "old_text": "export default function App() { return <div>Home</div>; }",
                                "new_text": "import Carousel from './components/Carousel.jsx';\nexport default function App() { return <Carousel />; }",
                                "summary": "Wire Carousel into App.jsx",
                            },
                        )
                    ],
                )
            return ProviderChatResponse(content="Wired Carousel into App.jsx.", provider="mock", model_id="m")

        loop = CodingAgentLoop(
            router=SimpleNamespace(
                route_with_tools=_route,
                tracker=SimpleNamespace(
                    get_task_token_totals=_totals_for,
                    get_user_daily_tokens=lambda *_a, **_kw: 119925,
                ),
            ),
            ws_service=SimpleNamespace(
                read_all_files=lambda _ws: dict(base),
                resolve_workspace_file=lambda _u, _w, rel: (rel, tmp_path / rel),
                get_project_summary=lambda _ws, max_tree_lines=80: {"summary": "s", "entry_points": ["frontend/src/main.jsx"], "tree": "t"},
                sync_active_chat=lambda *_a, **_kw: None,
                save_staged_changes=lambda *_a, **_kw: None,
            ),
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
            budget=_fake_budget(daily_used=117525, daily_limit=500000),
        )
        cont = loop.create_continuation_task(db, user_id=user.id, ws=ws, parent_task=parent)
        with patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None):
            with patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None):
                res = await loop.run(
                    db,
                    ws=ws,
                    user_id=user.id,
                    instruction="Add Carousel and wire it into App.jsx",
                    existing_task=cont,
                )

        # Compact continuation handoff prompt included parent ID, completed phases, staged files, and working set
        assert f"CONTINUING FROM PARENT TASK {parent.id}" in seen_bootstrap["text"]
        assert "Completed phases (DO NOT repeat): ['understand', 'plan']" in seen_bootstrap["text"]
        assert "Carousel.jsx" in seen_bootstrap["text"]
        # Both Carousel.jsx (from parent overlay) and App.jsx (new edit) present, and all A–E completed!
        assert res["phase_state"]["integrate"] == "completed"
        assert res["phase_state"]["verify"] == "completed"
        assert res["parent_task_id"] == parent.id
        assert res["continuation_index"] == 1
        assert res["chain_tokens_used"] == 117525 + 2400
    finally:
        db.close()
        eng.dispose()


@pytest.mark.asyncio
async def test_budget_exceeded_emits_honest_stop_reason_and_resumable_flag(tmp_path):
    eng, db, user, ws = _make_db(tmp_path)
    try:
        emitted = []

        async def _capture(_uid, _wid, _tid, event, payload, **_kw):
            emitted.append((event, payload))

        async def _boom_daily(*_a, **_kw):
            raise BudgetExceededError(
                message="Daily token limit reached (500,000/500,000 tokens today).",
                budget_type="daily_user_tokens",
                limit=500000,
                used=500000,
            )

        loop = CodingAgentLoop(
            router=SimpleNamespace(
                route_with_tools=_boom_daily,
                tracker=SimpleNamespace(get_task_token_totals=lambda *_a, **_kw: {"total_tokens": 0, "turn_count": 0}),
            ),
            ws_service=SimpleNamespace(
                read_all_files=lambda _ws: _base_react_files(),
                get_project_summary=lambda _ws, max_tree_lines=80: {"summary": "s", "entry_points": [], "tree": "t"},
                sync_active_chat=lambda *_a, **_kw: None,
                save_staged_changes=lambda *_a, **_kw: None,
            ),
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
            budget=_fake_budget(daily_used=500000, daily_limit=500000),
        )
        with patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None):
            with patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None):
                with patch.object(loop, "_emit", side_effect=_capture):
                    with pytest.raises(BudgetExceededError):
                        await loop.run(db, ws=ws, user_id=user.id, instruction="Do work")

        err_ev = next(p for e, p in emitted if e == "agent_error")
        assert err_ev["stop_reason"] == "daily_user_tokens"
        assert err_ev["resumable"] is False
        assert err_ev["continuation_available"] is False
        assert "unavailable until daily budget" in err_ev["message"].lower()
    finally:
        db.close()
        eng.dispose()


def test_resume_api_route_continuation_duplicate_and_daily_guard(client, db_session):
    from app.api import workspace as ws_api
    from tests.test_workspace_agent_recovery import _upload_demo_ws, register_and_login

    headers, _ = register_and_login(client, "p3api@example.com", "P3 API User")
    ws_data = _upload_demo_ws(client, headers, name="P3ApiWS")
    user = db_session.query(User).filter(User.email == "p3api@example.com").first()
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_data["id"]).first()

    # 1. Daily budget exhausted task -> 429 (cannot resume or continue)
    t_daily = _make_parent_task(db_session, user, ws, stop_reason="daily_user_tokens")
    r_daily = client.post(f"/api/v1/workspaces/{ws.id}/agent/{t_daily.id}/resume", headers=headers)
    assert r_daily.status_code == 429
    assert "daily token budget" in r_daily.json()["detail"].lower()

    # 2. Task token exhausted task -> creates linked continuation task & preserves parent
    t_tok = _make_parent_task(db_session, user, ws, stop_reason="task_tokens")
    launched: list[str] = []

    async def _noop_bg(**kw):
        launched.append(kw["task_id"])
        ws_api._ACTIVE_WORKSPACE_RUNS.pop(kw["workspace_id"], None)

    with patch("app.api.workspace._run_workspace_agent_bg", side_effect=_noop_bg):
        r_cont = client.post(f"/api/v1/workspaces/{ws.id}/agent/{t_tok.id}/resume", headers=headers)
    assert r_cont.status_code == 202
    body = r_cont.json()
    assert body["continuation"] is True
    assert body["parent_task_id"] == t_tok.id
    assert body["task_id"] != t_tok.id
    assert body["continuation_index"] == 1

    # 3. Duplicate resume on the same parent -> 409 (no second continuation task!)
    ws_api._ACTIVE_WORKSPACE_RUNS.pop(ws.id, None)
    r_dup = client.post(f"/api/v1/workspaces/{ws.id}/agent/{t_tok.id}/resume", headers=headers)
    assert r_dup.status_code == 409
    assert body["task_id"] in r_dup.json()["detail"]

    # 4. /agent/runs exposes accurate resumable=False on the already-continued parent
    runs_resp = client.get(f"/api/v1/workspaces/{ws.id}/agent/runs", headers=headers)
    assert runs_resp.status_code == 200
    by_id = {r["id"]: r for r in runs_resp.json()["runs"]}
    assert by_id[t_tok.id]["resumable"] is False
    assert by_id[t_tok.id]["continued_by_task_id"] == body["task_id"]
    assert by_id[t_daily.id]["resumable"] is False
