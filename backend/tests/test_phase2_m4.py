import asyncio
import pytest
from app.agent.coding_loop import CodingAgentLoop
from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.core.config import get_settings
from app.core.exceptions import BudgetExceededError, ProviderError
from app.database.models import User
from app.integrations.base import BaseAIProvider, ProviderChatResponse, ToolCall
from app.router.omni_router import OmniRouter
from app.router.quota import QuotaTracker
from app.router.token_budget import TokenBudgetService
from app.services.workspace_service import workspace_service
from app.tasks.manager import task_manager


def _make_ws(db_session, tmp_path, monkeypatch, user_id: str):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    return workspace_service.ingest_folder_entries(
        db_session,
        user_id=user_id,
        entries=[
            ("proj/app.py", b"def greet(name):\n    return f'hi {name}'\n"),
            ("proj/utils.py", b"from app import greet\nTOKEN = 'AIzaSyTestSecretValue1234567890123'\n"),
            ("proj/requirements.txt", b"fastapi\n"),
            ("proj/.env", b"SECRET_KEY=do_not_expose\n"),
        ],
        name="proj",
    )


def _make_user(db_session, email: str) -> User:
    u = User(email=email, full_name="M4 User", password_hash="hashed")
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


@pytest.mark.asyncio
async def test_m4_all_10_workspace_tools_and_security_guards(db_session, tmp_path, monkeypatch):
    user = _make_user(db_session, "tools_m4@example.com")
    ws = _make_ws(db_session, tmp_path, monkeypatch, user.id)
    overlay = WorkspaceOverlay(base_files=workspace_service.read_all_files(ws))
    tx = WorkspaceToolExecutor(ws, overlay, user_id=user.id)

    # Read-only tools
    assert (await tx.execute("list_files", {}))["ok"] is True
    assert (await tx.execute("get_project_summary", {}))["ok"] is True
    assert (await tx.execute("get_project_api_map", {}))["ok"] is True
    rel = await tx.execute("get_related_files", {"path": "utils.py"})
    assert rel["ok"] is True and "app.py" in rel["imports"]

    rd = await tx.execute("read_file", {"path": "utils.py", "start_line": 1, "end_line": 10})
    assert rd["ok"] is True
    assert "AIzaSyTestSecretValue1234567890123" not in rd["content"]
    assert "[REDACTED_SECRET]" in rd["content"]

    sr = await tx.execute("search_code", {"query": "TOKEN"})
    assert sr["ok"] is True and "AIzaSyTestSecretValue1234567890123" not in str(sr)

    # Security denials
    assert (await tx.execute("read_file", {"path": ".env"}))["ok"] is False
    assert (await tx.execute("read_file", {"path": "../../etc/passwd"}))["ok"] is False
    assert (await tx.execute("propose_edit", {"path": ".env", "content": "X=1"}))["ok"] is False
    assert (await tx.execute("propose_edit", {"path": "../evil.py", "content": "pass"}))["ok"] is False

    # Staged write tools (original disk files MUST stay unchanged!)
    orig_app = workspace_service.read_single_file(ws, "app.py")["content"]
    patch_bad = await tx.execute("replace_in_file", {"path": "app.py", "old_text": "NON_EXISTENT", "new_text": "x"})
    assert patch_bad["ok"] is False

    patch_ok = await tx.execute("replace_in_file", {"path": "app.py", "old_text": "hi {name}", "new_text": "hello {name}"})
    assert patch_ok["ok"] is True and patch_ok["staged"] is True

    new_f = await tx.execute("propose_edit", {"path": "new_mod.py", "content": "def helper():\n    return 42\n"})
    assert new_f["ok"] is True

    del_f = await tx.execute("propose_delete", {"path": "utils.py", "summary": "unused"})
    assert del_f["ok"] is True and del_f["requires_approval"] is True

    # Disk files still untouched!
    assert workspace_service.read_single_file(ws, "app.py")["content"] == orig_app

    # Static verify (static-only, never runtime)
    ver = await tx.execute("verify_staged", {})
    assert ver["ok"] is True
    assert ver["stages"]["static"] == "PASSED"


@pytest.mark.asyncio
async def test_m4_iterative_loop_multi_file_repair_limit_and_duplicate_guard(db_session, tmp_path, monkeypatch, restore_providers):
    user = _make_user(db_session, "loop_m4@example.com")
    ws = _make_ws(db_session, tmp_path, monkeypatch, user.id)
    cfg = get_settings()
    monkeypatch.setattr(cfg, "AGENT_MAX_REPAIR_ATTEMPTS", 2)

    # Scripted tool-calling model:
    # Turn 1: inspect summary + propose broken Python syntax
    # Turn 2: say "done" -> loop auto-runs verify_staged -> triggers repair 1/2!
    # Turn 3: still broken -> triggers repair 2/2!
    # Turn 4: still broken -> reaches max repair limit (2) and stops cleanly!
    script = [
        ProviderChatResponse(
            content="",
            provider="gemini",
            model_id="gemini-3.1-flash-lite",
            tokens_in=50,
            tokens_out=20,
            total_tokens=70,
            tool_calls=[
                ToolCall(id="c1", name="get_project_summary", arguments={}, thought_signature="S1", raw_provider="gemini", raw_model_id="gemini-3.1-flash-lite"),
                ToolCall(id="c2", name="propose_edit", arguments={"path": "broken.py", "content": "def broken(:\n    pass\n"}, thought_signature="S1", raw_provider="gemini", raw_model_id="gemini-3.1-flash-lite"),
            ],
            provider_metadata={"provider": "gemini", "model_id": "gemini-3.1-flash-lite", "thought_signatures": ["S1"]},
        ),
        ProviderChatResponse(content="Finished editing.", provider="gemini", model_id="gemini-3.1-flash-lite", tokens_in=60, tokens_out=10, total_tokens=70),
        ProviderChatResponse(
            content="",
            provider="gemini",
            model_id="gemini-3.1-flash-lite",
            tokens_in=65,
            tokens_out=15,
            total_tokens=80,
            tool_calls=[
                ToolCall(id="c3", name="propose_edit", arguments={"path": "broken.py", "content": "def still_broken(:\n    pass\n"}, thought_signature="S2", raw_provider="gemini", raw_model_id="gemini-3.1-flash-lite"),
            ],
            provider_metadata={"provider": "gemini", "model_id": "gemini-3.1-flash-lite", "thought_signatures": ["S2"]},
        ),
        ProviderChatResponse(content="Tried repair 1.", provider="gemini", model_id="gemini-3.1-flash-lite", tokens_in=70, tokens_out=10, total_tokens=80),
        ProviderChatResponse(
            content="",
            provider="gemini",
            model_id="gemini-3.1-flash-lite",
            tokens_in=75,
            tokens_out=15,
            total_tokens=90,
            tool_calls=[
                ToolCall(id="c4", name="propose_edit", arguments={"path": "broken.py", "content": "def still_broken_2(:\n    pass\n"}, thought_signature="S3", raw_provider="gemini", raw_model_id="gemini-3.1-flash-lite"),
            ],
            provider_metadata={"provider": "gemini", "model_id": "gemini-3.1-flash-lite", "thought_signatures": ["S3"]},
        ),
        ProviderChatResponse(content="Tried repair 2.", provider="gemini", model_id="gemini-3.1-flash-lite", tokens_in=80, tokens_out=10, total_tokens=90),
    ]
    idx = {"i": 0}

    class _ScriptedGemini(BaseAIProvider):
        name = "gemini"
        supports_tools = True
        def is_configured(self): return True
        async def generate_with_tools(self, messages, tools, model_id, **kwargs):
            i = min(idx["i"], len(script) - 1)
            idx["i"] += 1
            return script[i]

    class _DisabledOR(BaseAIProvider):
        name = "openrouter"
        supports_tools = False
        def is_configured(self): return False

    restore_providers.register(_ScriptedGemini())
    restore_providers.register(_DisabledOR())
    budget = TokenBudgetService(tracker=QuotaTracker())
    router = OmniRouter(registry=restore_providers, tracker=budget.tracker, budget=budget)
    loop = CodingAgentLoop(router=router, budget=budget)

    res = await loop.run(db_session, ws=ws, user_id=user.id, instruction="Add broken.py")
    assert res["status"] == "staged"
    assert res["repair_attempts"] == 2  # Hard capped at AGENT_MAX_REPAIR_ATTEMPTS
    assert res["verification"]["overall_status"] == "FAILED"
    assert "broken.py" not in workspace_service.read_all_files(ws)  # Still NOT on disk!
    assert ws.staged_changes_json["status"] == "pending"

    # Duplicate-call guard stops after 3 repeated identical calls
    dup_script_calls = 0

    class _DupGemini(BaseAIProvider):
        name = "gemini"
        supports_tools = True
        def is_configured(self): return True
        async def generate_with_tools(self, messages, tools, model_id, **kwargs):
            nonlocal dup_script_calls
            dup_script_calls += 1
            return ProviderChatResponse(
                content="",
                provider="gemini",
                model_id=model_id,
                tokens_in=20,
                tokens_out=10,
                total_tokens=30,
                tool_calls=[ToolCall(id=f"d{dup_script_calls}", name="list_files", arguments={}, raw_provider="gemini", raw_model_id=model_id)],
            )

    restore_providers.register(_DupGemini())
    res_dup = await loop.run(db_session, ws=ws, user_id=user.id, instruction="Loop test", max_turns_override=8)
    assert dup_script_calls == 4  # 1 original + 3 duplicates -> stopped before turn 8!
    assert "repeated identical" in res_dup["message"].lower()


@pytest.mark.asyncio
async def test_m4_tools_not_supported_falls_back_to_structured_handoff_and_resume(db_session, tmp_path, monkeypatch, restore_providers):
    user = _make_user(db_session, "handoff_m4@example.com")
    ws = _make_ws(db_session, tmp_path, monkeypatch, user.id)

    class _NoToolsProv(BaseAIProvider):
        name = "gemini"
        supports_tools = False
        def is_configured(self): return True
        async def generate_chat(self, messages, model_id, **kwargs):
            return ProviderChatResponse(
                content="=== SUMMARY ===\nAdded greeting module.\n=== FILE: hello.py ===\ndef hello():\n    return 'hi'\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
                tokens_in=80,
                tokens_out=40,
                total_tokens=120,
            )

    class _OffOR(BaseAIProvider):
        name = "openrouter"
        supports_tools = False
        def is_configured(self): return False

    restore_providers.register(_NoToolsProv())
    restore_providers.register(_OffOR())
    budget = TokenBudgetService(tracker=QuotaTracker())
    router = OmniRouter(registry=restore_providers, tracker=budget.tracker, budget=budget)
    loop = CodingAgentLoop(router=router, budget=budget)

    res = await loop.run(db_session, ws=ws, user_id=user.id, instruction="Create hello.py")
    assert res["status"] == "staged"
    assert any(e["path"] == "hello.py" for e in res["staged"]["edits"])
    assert "hello.py" not in workspace_service.read_all_files(ws)  # Still staged only!

    # Test resume preserves previously staged edits and avoids losing them
    prev_task = task_manager.get_task(db_session, user.id, res["task_id"])
    res_resume = await loop.run(db_session, ws=ws, user_id=user.id, instruction="Create hello.py", existing_task=prev_task)
    assert res_resume["status"] == "staged"
    assert any(e["path"] == "hello.py" for e in res_resume["staged"]["edits"])
