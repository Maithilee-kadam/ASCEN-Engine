import asyncio
import pytest
from app.agent.coding_loop import CodingAgentLoop
from app.api import workspace as ws_api
from app.core.config import get_settings
from app.database.models import CodeWorkspace, Task, User
from app.integrations.base import BaseAIProvider, ProviderChatResponse, ToolCall
from app.router.omni_router import OmniRouter
from app.router.quota import QuotaTracker
from app.router.token_budget import TokenBudgetService
from app.services.workspace_service import workspace_service
from app.tasks.events import task_event_bus
from app.tasks.manager import cancellation_registry, task_manager
from tests.conftest import register_and_login


def _make_user(db_session, email: str) -> User:
    u = User(email=email, full_name="Fix Tester", password_hash="hashed")
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


def _make_ws(db_session, tmp_path, monkeypatch, user_id: str) -> CodeWorkspace:
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    return workspace_service.ingest_folder_entries(
        db_session,
        user_id=user_id,
        entries=[
            ("proj/main.py", b"def run():\n    return 1\n"),
            ("proj/requirements.txt", b"fastapi\n"),
        ],
        name="fixproj",
    )


@pytest.mark.asyncio
async def test_mid_loop_user_cancel_preserves_staged_edits_checkpoint_and_emits_event(
    db_session, tmp_path, monkeypatch, restore_providers
):
    user = _make_user(db_session, "fix1_cancel@example.com")
    ws = _make_ws(db_session, tmp_path, monkeypatch, user.id)
    started = asyncio.Event()
    emitted: list[tuple[str, dict]] = []

    async def capture_emit(uid, event, payload):
        if uid == user.id:
            emitted.append((event, payload))

    monkeypatch.setattr(task_event_bus, "broadcast", capture_emit)

    class _SlowAfterStage(BaseAIProvider):
        name = "gemini"
        supports_tools = True

        def __init__(self):
            self.n = 0

        def is_configured(self):
            return True

        async def generate_with_tools(self, *args, **kwargs):
            self.n += 1
            if self.n == 1:
                return ProviderChatResponse(
                    content="",
                    provider=self.name,
                    model_id="m",
                    tokens_in=20,
                    tokens_out=10,
                    total_tokens=30,
                    tool_calls=[
                        ToolCall(
                            id="s1",
                            name="propose_edit",
                            arguments={"path": "partial.py", "content": "X = 1\n"},
                            raw_provider="gemini",
                            raw_model_id="m",
                        )
                    ],
                )
            started.set()
            await asyncio.sleep(30)

    class _OffOR(BaseAIProvider):
        name = "openrouter"
        supports_tools = False

        def is_configured(self):
            return False

    restore_providers.register(_SlowAfterStage())
    restore_providers.register(_OffOR())
    budget = TokenBudgetService(tracker=QuotaTracker())
    router = OmniRouter(registry=restore_providers, tracker=budget.tracker, budget=budget)
    loop = CodingAgentLoop(router=router, budget=budget)

    run_task = asyncio.create_task(loop.run(db_session, ws=ws, user_id=user.id, instruction="Stage partial then cancel"))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    tid = next(iter(cancellation_registry._flags.keys()))
    await task_manager.cancel_task(db_session, user.id, tid)
    result = await asyncio.wait_for(run_task, timeout=2.0)

    assert result["status"] == "cancelled"
    assert any(e["path"] == "partial.py" for e in (result["staged"] or {}).get("edits", []))

    db_session.refresh(ws)
    assert ws.staged_changes_json["status"] == "pending"
    assert any(e["path"] == "partial.py" for e in ws.staged_changes_json["edits"])
    # Original disk files untouched
    assert "partial.py" not in workspace_service.read_all_files(ws)

    task_row = db_session.query(Task).filter(Task.id == tid).first()
    assert task_row.status == "cancelled"
    assert (task_row.checkpoint_json or {}).get("staged_manifest") == [
        {"path": "partial.py", "action": "create", "summary": "Created partial.py", "requires_approval": False}
    ]
    assert any(ev == "agent_cancelled" and p.get("staged_count") == 1 for ev, p in emitted)
    assert not cancellation_registry.has_active_handles(tid)


@pytest.mark.asyncio
async def test_external_cancelled_error_persists_state_and_reraises(
    db_session, tmp_path, monkeypatch, restore_providers
):
    user = _make_user(db_session, "fix1_shutdown@example.com")
    ws = _make_ws(db_session, tmp_path, monkeypatch, user.id)
    started = asyncio.Event()
    emitted: list[tuple[str, dict]] = []

    async def capture_emit(uid, event, payload):
        if uid == user.id:
            emitted.append((event, payload))

    monkeypatch.setattr(task_event_bus, "broadcast", capture_emit)

    class _SlowProvider(BaseAIProvider):
        name = "gemini"
        supports_tools = True

        def __init__(self):
            self.n = 0

        def is_configured(self):
            return True

        async def generate_with_tools(self, *args, **kwargs):
            self.n += 1
            if self.n == 1:
                return ProviderChatResponse(
                    content="",
                    provider=self.name,
                    model_id="m",
                    tokens_in=15,
                    tokens_out=10,
                    total_tokens=25,
                    tool_calls=[
                        ToolCall(id="e1", name="propose_edit", arguments={"path": "ext.py", "content": "Y = 2\n"})
                    ],
                )
            started.set()
            await asyncio.sleep(30)

    class _OffOR(BaseAIProvider):
        name = "openrouter"
        supports_tools = False

        def is_configured(self):
            return False

    restore_providers.register(_SlowProvider())
    restore_providers.register(_OffOR())
    budget = TokenBudgetService(tracker=QuotaTracker())
    loop = CodingAgentLoop(router=OmniRouter(registry=restore_providers, tracker=budget.tracker, budget=budget), budget=budget)

    run_task = asyncio.create_task(loop.run(db_session, ws=ws, user_id=user.id, instruction="External shutdown"))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Cancel asyncio.Task directly WITHOUT setting TaskManager cancellation flag
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run_task, timeout=2.0)

    db_session.refresh(ws)
    assert ws.staged_changes_json is not None
    assert any(e["path"] == "ext.py" for e in ws.staged_changes_json["edits"])
    assert any(ev == "agent_cancelled" for ev, _ in emitted)


@pytest.mark.asyncio
async def test_unexpected_background_exception_marks_failed_emits_error_and_releases_lock(
    db_session, tmp_path, monkeypatch
):
    user = _make_user(db_session, "fix2_bgerr@example.com")
    ws = _make_ws(db_session, tmp_path, monkeypatch, user.id)
    task = task_manager.create_task(
        db_session,
        user_id=user.id,
        title="Agent crash test",
        description="Crash",
        context_json={"workspace_id": ws.id},
    )
    await task_manager.update_status(db_session, task, "running")
    emitted: list[tuple[str, dict]] = []

    async def capture_emit(uid, event, payload):
        if uid == user.id:
            emitted.append((event, payload))

    async def boom(*_args, **_kwargs):
        raise RuntimeError("sensitive internal detail AIzaSyDoNotLeak1234567890")

    monkeypatch.setattr(ws_api, "SessionLocal", lambda: db_session)
    # Prevent db.close() inside _run_workspace_agent_bg from breaking fixture session inspection
    orig_close = db_session.close
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(task_event_bus, "broadcast", capture_emit)
    monkeypatch.setattr(ws_api.coding_agent_loop, "run", boom)

    ws_api._ACTIVE_WORKSPACE_RUNS[ws.id] = task.id
    try:
        await ws_api._run_workspace_agent_bg(
            workspace_id=ws.id,
            user_id=user.id,
            task_id=task.id,
            instruction="crash",
            active_file=None,
            attached_paths=[],
        )
    finally:
        monkeypatch.setattr(db_session, "close", orig_close)

    assert ws.id not in ws_api._ACTIVE_WORKSPACE_RUNS
    db_session.refresh(task)
    assert task.status == "failed"
    assert "AIzaSyDoNotLeak" not in (task.error_message or "")

    err_events = [p for ev, p in emitted if ev == "agent_error"]
    assert len(err_events) == 1
    assert err_events[0]["workspace_id"] == ws.id
    assert err_events[0]["task_id"] == task.id
    assert "AIzaSyDoNotLeak" not in str(err_events[0])


def test_rapid_cancel_then_run_or_resume_blocks_overlap_until_cleanup_finishes(client, monkeypatch):
    import io, zipfile

    headers, _ = register_and_login(client, "fix3_race@example.com", "Race User")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/app.py", "x = 1\n")
    buf.seek(0)
    ws_id = client.post(
        "/api/v1/workspaces/upload-zip",
        headers=headers,
        files={"file": ("demo.zip", buf, "application/zip")},
    ).json()["id"]

    cleanup_gate: dict[str, asyncio.Event] = {}

    async def slow_bg(*, workspace_id, task_id, **_kwargs):
        ev = asyncio.Event()
        cleanup_gate[task_id] = ev
        try:
            await asyncio.sleep(0.2)
        finally:
            if ws_api._ACTIVE_WORKSPACE_RUNS.get(workspace_id) == task_id:
                ws_api._ACTIVE_WORKSPACE_RUNS.pop(workspace_id, None)
            ev.set()

    monkeypatch.setattr(ws_api, "_run_workspace_agent_bg", slow_bg)
    ws_api._ACTIVE_WORKSPACE_RUNS.clear()
    try:
        r1 = client.post(
            f"/api/v1/workspaces/{ws_id}/agent/run",
            headers=headers,
            json={"instruction": "Start first run"},
        )
        assert r1.status_code == 202
        task_id = r1.json()["task_id"]

        # Cancel marks task cancelled, BUT must NOT release _ACTIVE_WORKSPACE_RUNS before cleanup finishes!
        rc = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/cancel", headers=headers)
        assert rc.status_code == 200
        assert rc.json()["status"] == "cancelled"
        assert ws_api._ACTIVE_WORKSPACE_RUNS.get(ws_id) == task_id

        # Immediate Run and Resume MUST return 409 Conflict while previous task is still cleaning up
        assert client.post(
            f"/api/v1/workspaces/{ws_id}/agent/run",
            headers=headers,
            json={"instruction": "Overlapping run"},
        ).status_code == 409
        assert client.post(
            f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume",
            headers=headers,
        ).status_code == 409

        # Once background cleanup finishes, Resume succeeds with 202
        ws_api._ACTIVE_WORKSPACE_RUNS.clear()
        rr = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume", headers=headers)
        assert rr.status_code == 202
        assert rr.json()["task_id"] == task_id
    finally:
        ws_api._ACTIVE_WORKSPACE_RUNS.clear()
