"""Phase 2 tests: In-loop tool-output/context compaction & working-set ledger."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.agent.coding_loop import (
    CodingAgentLoop,
    _build_working_set_ledger,
    _compact_tool_history,
    _deserialize_messages,
    _serialize_messages,
)
from app.agent.workspace_tools import WorkspaceOverlay
from app.integrations.base import ChatMessage, ProviderChatResponse, ToolCall, ToolResult
from app.sandbox.universal_verifier import UniversalVerificationEngine


class _NoDockerRunner:
    def detect_availability(self):
        return {"available": False, "reason": "Docker mocked off"}

    async def execute_in_sandbox(self, **_kwargs):
        raise AssertionError("Must never execute Docker in compaction tests")


def _make_read_turn(idx: int, path: str, body_chars: int = 2400, *, sig: str | None = None):
    call_id = f"call_{idx}"
    tc = ToolCall(
        id=call_id,
        name="read_file",
        arguments={"path": path, "start_line": 1, "end_line": 200},
        thought_signature=sig,
        raw_provider="gemini" if sig else None,
        raw_model_id="gemini-test" if sig else None,
    )
    asst = ChatMessage(
        role="assistant",
        content="",
        tool_calls=[tc],
        provider_metadata={"thought_signature": sig} if sig else {},
    )
    res = ToolResult(
        call_id=call_id,
        name="read_file",
        content={
            "ok": True,
            "path": path,
            "start_line": 1,
            "end_line": 120,
            "content": "x" * body_chars,
        },
        is_error=False,
    )
    tool_msg = ChatMessage(role="tool", content="", tool_results=[res])
    return asst, tool_msg


def test_compacts_older_read_only_turns_and_preserves_recent_and_signatures():
    msgs = [
        ChatMessage(role="system", content="SYSTEM"),
        ChatMessage(role="user", content="INITIAL REQUEST"),
    ]
    for i in range(1, 5):
        a, t = _make_read_turn(i, f"src/file_{i}.js", body_chars=2500, sig=f"sig-{i}")
        msgs.extend([a, t])

    compacted, evicted = _compact_tool_history(msgs, keep_recent_tool_turns=2)

    # System and bootstrap user message untouched
    assert compacted[0].content == "SYSTEM"
    assert compacted[1].content == "INITIAL REQUEST"

    # Older 2 turns (call_1, call_2) compacted; recent 2 turns (call_3, call_4) intact
    t1 = compacted[3].tool_results[0]
    t2 = compacted[5].tool_results[0]
    t3 = compacted[7].tool_results[0]
    t4 = compacted[9].tool_results[0]
    assert t1.content["compacted"] is True
    assert "Read src/file_1.js (L1–120)" == t1.content["summary"]
    assert t1.content["original_chars"] > 2500
    assert t2.content["compacted"] is True
    assert "content" in t3.content and len(t3.content["content"]) == 2500
    assert "content" in t4.content and len(t4.content["content"]) == 2500

    # Gemini thought signatures and call IDs remain completely intact
    assert compacted[2].tool_calls[0].thought_signature == "sig-1"
    assert compacted[2].provider_metadata == {"thought_signature": "sig-1"}
    assert t1.call_id == "call_1"

    # Evicted list records compacted calls for duplicate-cache invalidation
    assert len(evicted) == 2
    assert evicted[0] == ("read_file", {"path": "src/file_1.js", "start_line": 1, "end_line": 200})
    assert evicted[1] == ("read_file", {"path": "src/file_2.js", "start_line": 1, "end_line": 200})

    # Serialization + deserialization round-trip succeeds cleanly
    restored = _deserialize_messages(_serialize_messages(compacted))
    assert len(restored) == len(compacted)
    assert restored[2].tool_calls[0].thought_signature == "sig-1"
    assert restored[3].tool_results[0].content["compacted"] is True


def test_never_compacts_edits_errors_or_verification_results():
    msgs = [
        ChatMessage(role="system", content="SYS"),
        ChatMessage(role="user", content="REQ"),
        # Old edit result
        ChatMessage(role="assistant", content="", tool_calls=[ToolCall(id="e1", name="propose_edit", arguments={"path": "a.py"})]),
        ChatMessage(role="tool", content="", tool_results=[ToolResult(call_id="e1", name="propose_edit", content={"ok": True, "detail": "e" * 1000})]),
        # Old error on read_file
        ChatMessage(role="assistant", content="", tool_calls=[ToolCall(id="r_err", name="read_file", arguments={"path": "missing.py"})]),
        ChatMessage(role="tool", content="", tool_results=[ToolResult(call_id="r_err", name="read_file", content={"ok": False, "error": "x" * 1000}, is_error=True)]),
        # Old verify_staged result
        ChatMessage(role="assistant", content="", tool_calls=[ToolCall(id="v1", name="verify_staged", arguments={})]),
        ChatMessage(role="tool", content="", tool_results=[ToolResult(call_id="v1", name="verify_staged", content={"ok": True, "passed": False, "issues": ["i" * 1000]})]),
        # 2 recent read turns
        *_make_read_turn(1, "b.py", body_chars=1200),
        *_make_read_turn(2, "c.py", body_chars=1200),
    ]
    compacted, evicted = _compact_tool_history(msgs, keep_recent_tool_turns=2)
    assert evicted == []
    assert "compacted" not in compacted[3].tool_results[0].content
    assert "compacted" not in compacted[5].tool_results[0].content
    assert "compacted" not in compacted[7].tool_results[0].content


def test_10_turn_read_heavy_loop_bounded_growth():
    raw_msgs = [
        ChatMessage(role="system", content="SYSTEM"),
        ChatMessage(role="user", content="BOOTSTRAP"),
    ]
    compacted_msgs = list(raw_msgs)
    for i in range(1, 11):
        a, t = _make_read_turn(i, f"src/module_{i}.py", body_chars=4000)
        raw_msgs.extend([a, t])
        compacted_msgs.extend([a, t])
        compacted_msgs, _ = _compact_tool_history(compacted_msgs, keep_recent_tool_turns=2)

    raw_size = len(json.dumps(_serialize_messages(raw_msgs), default=str))
    compact_size = len(json.dumps(_serialize_messages(compacted_msgs), default=str))
    # Uncompacted ~40k+ chars; compacted keeps only 2 full reads + 8 tiny stubs (~10k chars)
    assert compact_size < raw_size * 0.4


def test_working_set_ledger_captures_key_state():
    overlay = WorkspaceOverlay(base_files={"src/App.jsx": "export default function App(){}"})
    overlay.edits["src/New.jsx"] = {"path": "src/New.jsx", "action": "create", "updated_content": "", "summary": "New"}
    overlay.record_analyzed("src/App.jsx")
    overlay.last_verification = {
        "overall_status": "PARTIALLY VERIFIED",
        "integration_warnings": [{"file_path": "src/New.jsx", "category": "unwired_component"}],
    }
    ledger = _build_working_set_ledger(overlay)
    assert ledger["staged_files"] == ["src/New.jsx"]
    assert ledger["created_files"] == ["src/New.jsx"]
    assert ledger["analyzed_files"] == ["src/App.jsx"]
    assert ledger["verification_status"] == "PARTIALLY VERIFIED"
    assert ledger["integration_warning_files"] == ["src/New.jsx"]


@pytest.mark.asyncio
async def test_coding_loop_compacts_history_persists_working_set_and_allows_reread(tmp_path):
    """End-to-end check: after 3 reads, turn 1's bulky payload is compacted before turn 4,
    working_set is saved in checkpoint_json, and re-reading file_a executes freshly (not cached_duplicate)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database.models import CodeWorkspace, Task, User
    from app.database.session import Base

    test_engine = create_engine(f"sqlite:///{tmp_path / 'cmp.db'}")
    Base.metadata.create_all(bind=test_engine)
    db = sessionmaker(bind=test_engine)()
    try:
        user = User(email="cmp@example.com", password_hash="x", full_name="Cmp")
        db.add(user)
        db.commit()
        db.refresh(user)
        ws = CodeWorkspace(
            user_id=user.id,
            name="cmp-ws",
            profile_json={},
            file_manifest_json=[],
            conversation_history_json=[],
        )
        db.add(ws)
        db.commit()
        db.refresh(ws)

        files = {
            "a.py": "alpha = 1\n" * 120,
            "b.py": "beta = 2\n" * 120,
            "c.py": "gamma = 3\n" * 120,
        }
        seen_turn4_a_compacted = {"flag": False}
        seen_turn5_reread_full = {"flag": False}
        calls = {"n": 0}

        async def _route(*_args, **kwargs):
            calls["n"] += 1
            msgs = kwargs["messages"]
            if calls["n"] == 1:
                return ProviderChatResponse(content="", provider="mock", model_id="m", tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.py"})])
            if calls["n"] == 2:
                return ProviderChatResponse(content="", provider="mock", model_id="m", tool_calls=[ToolCall(id="c2", name="read_file", arguments={"path": "b.py"})])
            if calls["n"] == 3:
                return ProviderChatResponse(content="", provider="mock", model_id="m", tool_calls=[ToolCall(id="c3", name="read_file", arguments={"path": "c.py"})])
            if calls["n"] == 4:
                # On turn 4, a.py (turn 1) MUST be compacted!
                for m in msgs:
                    for tr in m.tool_results:
                        if tr.call_id == "c1" and isinstance(tr.content, dict) and tr.content.get("compacted") is True:
                            seen_turn4_a_compacted["flag"] = True
                # Now legitimately re-read a.py
                return ProviderChatResponse(content="", provider="mock", model_id="m", tool_calls=[ToolCall(id="c4", name="read_file", arguments={"path": "a.py"})])
            # On turn 5, the fresh re-read of a.py MUST contain real content (NOT cached_duplicate!)
            for m in msgs:
                for tr in m.tool_results:
                    if tr.call_id == "c4" and isinstance(tr.content, dict) and "alpha = 1" in str(tr.content.get("content", "")):
                        seen_turn5_reread_full["flag"] = True
            return ProviderChatResponse(content="Done inspecting.", provider="mock", model_id="m")

        loop = CodingAgentLoop(
            router=SimpleNamespace(
                route_with_tools=_route,
                tracker=SimpleNamespace(
                    get_task_token_totals=lambda *_a, **_kw: {"total_tokens": 0, "turn_count": 0, "tokens_thinking": 0, "tokens_cached": 0},
                    get_user_daily_tokens=lambda *_a, **_kw: 0,
                ),
            ),
            ws_service=SimpleNamespace(
                read_all_files=lambda _ws: dict(files),
                resolve_workspace_file=lambda _uid, _wid, rel: (rel, tmp_path / rel),
                read_file_range=lambda _ws, rel, start_line=1, end_line=200, max_chars=10000: {
                    "path": rel,
                    "start_line": start_line,
                    "end_line": end_line,
                    "total_lines": 120,
                    "truncated": False,
                    "content": files[rel],
                },
                get_project_summary=lambda _ws, max_tree_lines=80: {"summary": "s", "entry_points": [], "tree": "a.py\nb.py\nc.py"},
                sync_active_chat=lambda *_a, **_kw: None,
                save_staged_changes=lambda *_a, **_kw: None,
            ),
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
        )
        with (
            patch("app.agent.coding_loop._LOOP_COMPACT_KEEP_RECENT_TOOL_TURNS", 2),
            patch("app.agent.coding_loop._LOOP_COMPACT_RESULT_CHAR_THRESHOLD", 450),
            patch("app.agent.coding_loop._LOOP_COMPACT_MAX_UNCOMPACTED_CHARS", 0),
            patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None),
            patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None),
        ):
            res = await loop.run(db, ws=ws, user_id=user.id, instruction="Inspect files", max_turns_override=8)

        assert seen_turn4_a_compacted["flag"] is True
        assert seen_turn5_reread_full["flag"] is True
        task = db.query(Task).filter(Task.id == res["task_id"]).first()
        assert task is not None
        assert "working_set" in (task.checkpoint_json or {})
        assert set(task.checkpoint_json["working_set"]["analyzed_files"]) >= {"a.py", "b.py", "c.py"}
    finally:
        db.close()
        test_engine.dispose()


def test_budget_aware_compaction_keeps_small_working_set_and_compacts_only_over_budget():
    msgs = [
        ChatMessage(role="system", content="SYSTEM"),
        ChatMessage(role="user", content="INITIAL REQUEST"),
    ]
    # 5 small files (~900 chars each, ~5k total) -> must all remain intact under 24k budget
    for i in range(1, 6):
        a, t = _make_read_turn(i, f"src/small_{i}.js", body_chars=900)
        msgs.extend([a, t])

    compacted, evicted = _compact_tool_history(
        msgs,
        keep_recent_tool_turns=2,
        char_threshold=450,
        max_uncompacted_chars=24_000,
    )
    assert evicted == []
    for i in range(1, 6):
        tr = compacted[1 + i * 2].tool_results[0]
        assert "compacted" not in tr.content
        assert len(tr.content["content"]) == 900

    # With a tight 3,200-char budget, oldest turns are compacted first while newest fit
    tight, tight_evicted = _compact_tool_history(
        msgs,
        keep_recent_tool_turns=2,
        char_threshold=450,
        max_uncompacted_chars=3_200,
    )
    assert len(tight_evicted) >= 2
    assert tight[3].tool_results[0].content["compacted"] is True
    assert "compacted" not in tight[-1].tool_results[0].content
    assert "compacted" not in tight[-3].tool_results[0].content


@pytest.mark.asyncio
async def test_small_multi_file_working_set_not_compacted_prematurely(tmp_path):
    """Regression test: reading 5 small files (like StudentList.jsx, api.js, students.py, etc.)
    must keep all 5 full in context so the model never enters a read-only thrashing loop."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database.models import CodeWorkspace, User
    from app.database.session import Base

    test_engine = create_engine(f"sqlite:///{tmp_path / 'small_ws.db'}")
    Base.metadata.create_all(bind=test_engine)
    db = sessionmaker(bind=test_engine)()
    try:
        user = User(email="small@example.com", password_hash="x", full_name="Small")
        db.add(user)
        db.commit()
        db.refresh(user)
        ws = CodeWorkspace(
            user_id=user.id,
            name="library-ws",
            profile_json={},
            file_manifest_json=[],
            conversation_history_json=[],
        )
        db.add(ws)
        db.commit()
        db.refresh(ws)

        files = {
            "frontend/src/components/StudentList.jsx": "export default function StudentList() {}\n" * 20,
            "frontend/src/services/api.js": "export const api = {};\n" * 20,
            "backend/app/routers/students.py": "@router.get('/students')\ndef list_students(): pass\n" * 12,
            "frontend/src/components/BookList.jsx": "export default function BookList() {}\n" * 40,
            "backend/app/routers/loans.py": "@router.post('/issue')\ndef issue(): pass\n" * 16,
        }
        paths = list(files.keys())
        turn = {"n": 0}
        compacted_seen_on_final_turn = []

        async def _route(*_args, **kwargs):
            turn["n"] += 1
            if turn["n"] <= len(paths):
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="m",
                    tool_calls=[ToolCall(id=f"c{turn['n']}", name="read_file", arguments={"path": paths[turn["n"] - 1]})],
                )
            for m in kwargs["messages"]:
                for tr in m.tool_results:
                    if isinstance(tr.content, dict) and tr.content.get("compacted") is True:
                        compacted_seen_on_final_turn.append(tr.call_id)
            return ProviderChatResponse(content="All 5 files analyzed and still in context.", provider="mock", model_id="m")

        loop = CodingAgentLoop(
            router=SimpleNamespace(
                route_with_tools=_route,
                tracker=SimpleNamespace(
                    get_task_token_totals=lambda *_a, **_kw: {"total_tokens": 0, "turn_count": 0, "tokens_thinking": 0, "tokens_cached": 0},
                    get_user_daily_tokens=lambda *_a, **_kw: 0,
                ),
            ),
            ws_service=SimpleNamespace(
                read_all_files=lambda _ws: dict(files),
                resolve_workspace_file=lambda _uid, _wid, rel: (rel, tmp_path / rel),
                read_file_range=lambda _ws, rel, start_line=1, end_line=200, max_chars=10000: {
                    "path": rel,
                    "start_line": start_line,
                    "end_line": end_line,
                    "total_lines": 40,
                    "truncated": False,
                    "content": files[rel],
                },
                get_project_summary=lambda _ws, max_tree_lines=80: {"summary": "s", "entry_points": [], "tree": "\n".join(paths)},
                sync_active_chat=lambda *_a, **_kw: None,
                save_staged_changes=lambda *_a, **_kw: None,
            ),
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
        )
        with (
            patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None),
            patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None),
        ):
            res = await loop.run(db, ws=ws, user_id=user.id, instruction="complete all files", max_turns_override=12)

        assert res["status"] == "completed"
        assert compacted_seen_on_final_turn == []
    finally:
        db.close()
        test_engine.dispose()


@pytest.mark.asyncio
async def test_redundant_reread_thrashing_is_blocked_across_default_line_args(tmp_path):
    """Regression test: even under tight compaction, cycling A->B->C reads (with or without
    explicit default start_line=1, end_line=200) must be blocked by the reread cap instead of
    looping until max_turns_exceeded."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database.models import CodeWorkspace, User
    from app.database.session import Base

    test_engine = create_engine(f"sqlite:///{tmp_path / 'thrash.db'}")
    Base.metadata.create_all(bind=test_engine)
    db = sessionmaker(bind=test_engine)()
    try:
        user = User(email="thrash@example.com", password_hash="x", full_name="Thrash")
        db.add(user)
        db.commit()
        db.refresh(user)
        ws = CodeWorkspace(
            user_id=user.id,
            name="thrash-ws",
            profile_json={},
            file_manifest_json=[],
            conversation_history_json=[],
        )
        db.add(ws)
        db.commit()
        db.refresh(ws)

        files = {
            "a.py": "alpha = 1\n" * 120,
            "b.py": "beta = 2\n" * 120,
            "c.py": "gamma = 3\n" * 120,
        }
        paths = ["a.py", "b.py", "c.py"]
        turn = {"n": 0}
        blocked_count = {"n": 0}

        async def _route(*_args, **kwargs):
            for m in kwargs["messages"]:
                for tr in m.tool_results:
                    if isinstance(tr.content, dict) and tr.content.get("reread_blocked") is True:
                        blocked_count["n"] += 1
            idx = turn["n"]
            turn["n"] += 1
            target = paths[idx % 3]
            # Alternate omitting vs explicitly passing default start_line=1, end_line=200
            args = {"path": target} if (idx // 3) % 2 == 0 else {"path": target, "start_line": 1, "end_line": 200}
            return ProviderChatResponse(
                content="",
                provider="mock",
                model_id="m",
                tool_calls=[ToolCall(id=f"r{idx}", name="read_file", arguments=args)],
            )

        loop = CodingAgentLoop(
            router=SimpleNamespace(
                route_with_tools=_route,
                tracker=SimpleNamespace(
                    get_task_token_totals=lambda *_a, **_kw: {"total_tokens": 0, "turn_count": 0, "tokens_thinking": 0, "tokens_cached": 0},
                    get_user_daily_tokens=lambda *_a, **_kw: 0,
                ),
            ),
            ws_service=SimpleNamespace(
                read_all_files=lambda _ws: dict(files),
                resolve_workspace_file=lambda _uid, _wid, rel: (rel, tmp_path / rel),
                read_file_range=lambda _ws, rel, start_line=1, end_line=200, max_chars=10000: {
                    "path": rel,
                    "start_line": start_line,
                    "end_line": end_line,
                    "total_lines": 120,
                    "truncated": False,
                    "content": files[rel],
                },
                get_project_summary=lambda _ws, max_tree_lines=80: {"summary": "s", "entry_points": [], "tree": "a.py\nb.py\nc.py"},
                sync_active_chat=lambda *_a, **_kw: None,
                save_staged_changes=lambda *_a, **_kw: None,
            ),
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
        )
        with (
            patch("app.agent.coding_loop._LOOP_COMPACT_KEEP_RECENT_TOOL_TURNS", 2),
            patch("app.agent.coding_loop._LOOP_COMPACT_RESULT_CHAR_THRESHOLD", 450),
            patch("app.agent.coding_loop._LOOP_COMPACT_MAX_UNCOMPACTED_CHARS", 0),
            patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None),
            patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None),
        ):
            res = await loop.run(db, ws=ws, user_id=user.id, instruction="complete all files", max_turns_override=12)

        assert blocked_count["n"] >= 1
        # Stops on dup_streak==3 at turn 9 instead of burning all 12 turns and raising max_turns_exceeded
        assert res["turns_used"] == 9
        assert "repeated" in res["message"].lower()
    finally:
        db.close()
        test_engine.dispose()
