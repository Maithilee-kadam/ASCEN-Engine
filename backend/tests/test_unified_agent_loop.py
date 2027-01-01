import asyncio
import time
from unittest.mock import AsyncMock, patch

from app.agent.agent_loop import ChatAgentLoop, _partition_tool_calls
from app.agent.chat_tools import build_chat_tool_definitions, is_parallel_safe_chat_tool
from app.agent.coding_loop import CodingAgentLoop, _partition_tool_calls_for_parallel
from app.core.exceptions import ProviderError
from app.database.models import Conversation, User
from app.integrations.base import ChatMessage, ProviderChatResponse, ToolCall
from app.services.workspace_service import workspace_service
from tests.conftest import register_and_login


def _make_user_and_conv(client, db_session, email: str, name: str):
    headers, _ = register_and_login(client, email, name)
    user = db_session.query(User).filter(User.email == email).first()
    conv = Conversation(user_id=user.id, title="Agent Loop Test")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)
    return headers, user, conv


def test_partition_helpers_group_readonly_and_isolate_mutations():
    calls = [
        ToolCall(id="1", name="ws_list_files", arguments={}),
        ToolCall(id="2", name="ws_read_file", arguments={"path": "a.py"}),
        ToolCall(id="3", name="generate_file", arguments={"filename": "out.md"}),
        ToolCall(id="4", name="search_documents", arguments={"query": "x"}),
        ToolCall(id="5", name="read_document", arguments={"file_id": "f1"}),
    ]
    groups = _partition_tool_calls(calls)
    assert [(par, [tc.id for tc in g]) for par, g in groups] == [
        (True, ["1", "2"]),
        (False, ["3"]),
        (True, ["4", "5"]),
    ]

    ws_calls = [
        ToolCall(id="a", name="list_files", arguments={}),
        ToolCall(id="b", name="read_file", arguments={"path": "app.py"}),
        ToolCall(id="c", name="propose_edit", arguments={"path": "app.py", "content": "x"}),
        ToolCall(id="d", name="verify_staged", arguments={}),
    ]
    ws_groups = _partition_tool_calls_for_parallel(ws_calls)
    assert [(par, [tc.id for tc in g]) for par, g in ws_groups] == [
        (True, ["a", "b"]),
        (False, ["c"]),
        (False, ["d"]),
    ]
    assert is_parallel_safe_chat_tool("ws_read_file") is True
    assert is_parallel_safe_chat_tool("execute_code") is False
    assert is_parallel_safe_chat_tool("ask_user") is False


def test_build_chat_tool_definitions_scopes_by_context():
    minimal = {t.name for t in build_chat_tool_definitions()}
    assert "execute_code" in minimal
    assert "generate_file" in minimal
    assert "ask_user" in minimal
    assert "ws_read_file" not in minimal
    assert "profile_dataset" not in minimal

    full = {
        t.name
        for t in build_chat_tool_definitions(
            has_documents=True, has_datasets=True, has_workspace=True
        )
    }
    assert {"search_documents", "profile_dataset", "query_dataset", "ws_read_file", "ws_search_code"}.issubset(full)


def test_chat_agent_loop_runs_parallel_reads_and_emits_live_events(client, db_session):
    headers, user2, conv2 = _make_user_and_conv(client, db_session, "loop_par2@example.com", "Loop Par 2")

    ws_json = client.post(
        "/api/v1/workspaces/upload-folder",
        files=[
            ("files", ("a.py", b"def alpha():\n    return 1\n", "text/x-python")),
            ("files", ("b.py", b"def beta():\n    return 2\n", "text/x-python")),
        ],
        data={"paths": '["a.py","b.py"]', "name": "ParWS"},
        headers=headers,
    ).json()
    ws = workspace_service.get_user_workspace(db_session, user2.id, ws_json["id"])

    turn_calls = 0

    async def fake_route_with_tools(db, messages, tools, **kwargs):
        nonlocal turn_calls
        turn_calls += 1
        if turn_calls == 1:
            return ProviderChatResponse(
                content="",
                provider="gemini",
                model_id="gemini-test",
                tool_calls=[
                    ToolCall(id="c1", name="ws_read_file", arguments={"path": "a.py"}),
                    ToolCall(id="c2", name="ws_read_file", arguments={"path": "b.py"}),
                ],
                tokens_in=50,
                tokens_out=20,
                total_tokens=70,
            )
        return ProviderChatResponse(
            content="Found `alpha` in `a.py` and `beta` in `b.py`.",
            provider="gemini",
            model_id="gemini-test",
            tokens_in=80,
            tokens_out=15,
            total_tokens=95,
        )

    events: list[tuple[str, dict]] = []

    async def on_event(ev_name: str, payload: dict):
        events.append((ev_name, payload))

    active_count = 0
    max_concurrent = 0
    orig_exec = __import__("app.agent.chat_tools", fromlist=["ChatToolExecutor"]).ChatToolExecutor.execute

    async def slow_exec(self, name, arguments):
        nonlocal active_count, max_concurrent
        active_count += 1
        max_concurrent = max(max_concurrent, active_count)
        await asyncio.sleep(0.05)
        try:
            return await orig_exec(self, name, arguments)
        finally:
            active_count -= 1

    loop = ChatAgentLoop()
    loop.router.route_with_tools = fake_route_with_tools  # type: ignore[method-assign]

    async def _run():
        with patch("app.agent.chat_tools.ChatToolExecutor.execute", slow_exec):
            return await loop.run(
                db_session,
                user_id=user2.id,
                conversation=conv2,
                prompt="Explain a.py and b.py",
                history_messages=[ChatMessage(role="user", content="Explain a.py and b.py")],
                workspace=ws,
                capability="code",
                on_event=on_event,
            )

    res = asyncio.run(_run())
    assert res.status == "completed"
    assert "alpha" in res.content and "beta" in res.content
    assert max_concurrent == 2, f"Expected parallel execution of 2 reads, got {max_concurrent}"
    ev_names = [e[0] for e in events]
    assert "agent_plan" in ev_names
    assert ev_names.count("agent_tool_call") == 2
    assert ev_names.count("agent_tool_result") == 2
    assert res.artifacts[0]["type"] == "agent_trace"
    assert all(tc["parallel"] is True for tc in res.artifacts[0]["tool_calls"])


def test_chat_agent_loop_ask_user_pauses_with_clarification_artifact(client, db_session):
    _, user, conv = _make_user_and_conv(client, db_session, "loop_ask@example.com", "Loop Ask")

    async def fake_route_with_tools(db, messages, tools, **kwargs):
        return ProviderChatResponse(
            content="",
            provider="gemini",
            model_id="gemini-test",
            tool_calls=[
                ToolCall(
                    id="ask1",
                    name="ask_user",
                    arguments={
                        "question": "Which format should I export?",
                        "options": ["PDF", "DOCX", "Markdown"],
                    },
                )
            ],
            tokens_in=30,
            tokens_out=15,
            total_tokens=45,
        )

    loop = ChatAgentLoop()
    loop.router.route_with_tools = fake_route_with_tools  # type: ignore[method-assign]
    res = asyncio.run(
        loop.run(
            db_session,
            user_id=user.id,
            conversation=conv,
            prompt="Export this report",
            history_messages=[ChatMessage(role="user", content="Export this report")],
        )
    )
    assert res.status == "completed"
    assert res.content == "Which format should I export?"
    assert res.agent_trace["paused_for_user"] is True
    clarifs = [a for a in res.artifacts if a.get("type") == "clarification"]
    assert len(clarifs) == 1
    assert clarifs[0]["options"] == ["PDF", "DOCX", "Markdown"]


def test_chat_agent_loop_raises_tools_not_supported_for_clean_fallback(client, db_session):
    _, user, conv = _make_user_and_conv(client, db_session, "loop_fb@example.com", "Loop FB")

    async def fake_unsupported(db, messages, tools, **kwargs):
        raise ProviderError(
            message="No tools",
            status_code=501,
            error_code="tools_not_supported",
            retryable=False,
        )

    loop = ChatAgentLoop()
    loop.router.route_with_tools = fake_unsupported  # type: ignore[method-assign]
    try:
        asyncio.run(
            loop.run(
                db_session,
                user_id=user.id,
                conversation=conv,
                prompt="Hello",
                history_messages=[ChatMessage(role="user", content="Hello")],
            )
        )
        assert False, "Expected tools_not_supported ProviderError"
    except ProviderError as exc:
        assert exc.error_code == "tools_not_supported"


def test_coding_loop_executes_consecutive_readonly_tools_in_parallel(client, db_session):
    headers, _ = register_and_login(client, "cloop_par@example.com", "CLoop Par")
    user = db_session.query(User).filter(User.email == "cloop_par@example.com").first()
    ws_json = client.post(
        "/api/v1/workspaces/upload-folder",
        files=[
            ("files", ("one.py", b"x = 1\n", "text/x-python")),
            ("files", ("two.py", b"y = 2\n", "text/x-python")),
        ],
        data={"paths": '["one.py","two.py"]', "name": "CLoopParWS"},
        headers=headers,
    ).json()
    ws = workspace_service.get_user_workspace(db_session, user.id, ws_json["id"])

    calls_seen = 0

    async def fake_route_with_tools(db, messages, tools, **kwargs):
        nonlocal calls_seen
        calls_seen += 1
        if calls_seen == 1:
            return ProviderChatResponse(
                content="",
                provider="gemini",
                model_id="gemini-test",
                tool_calls=[
                    ToolCall(id="r1", name="read_file", arguments={"path": "one.py"}),
                    ToolCall(id="r2", name="read_file", arguments={"path": "two.py"}),
                ],
                tokens_in=20,
                tokens_out=10,
                total_tokens=30,
            )
        # Ensure tool results arrived in exact order [r1, r2]
        last_tool_msg = messages[-1]
        assert [tr.call_id for tr in last_tool_msg.tool_results] == ["r1", "r2"]
        return ProviderChatResponse(
            content="Read one.py and two.py in parallel.",
            provider="gemini",
            model_id="gemini-test",
            tokens_in=40,
            tokens_out=10,
            total_tokens=50,
        )

    active = 0
    peak = 0
    from app.agent.workspace_tools import WorkspaceToolExecutor
    orig_exec = WorkspaceToolExecutor.execute

    async def tracked_exec(self, name, arguments):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        try:
            return await orig_exec(self, name, arguments)
        finally:
            active -= 1

    agent = CodingAgentLoop()
    agent.router.route_with_tools = fake_route_with_tools  # type: ignore[method-assign]

    async def _run():
        with patch.object(WorkspaceToolExecutor, "execute", tracked_exec):
            return await agent.run(
                db_session,
                ws=ws,
                user_id=user.id,
                instruction="Inspect one.py and two.py",
            )

    res = asyncio.run(_run())
    assert peak == 2, f"Expected 2 concurrent read_file calls, got {peak}"
    assert "parallel" in (res.get("message") or "").lower()


def test_chat_stream_emits_live_agent_events_for_workspace(client, db_session):
    headers, user, conv = _make_user_and_conv(client, db_session, "sse_agent@example.com", "SSE Agent")
    ws_json = client.post(
        "/api/v1/workspaces/upload-folder",
        files=[("files", ("hello.py", b"def greet():\n    return 'hi'\n", "text/x-python"))],
        data={"paths": '["hello.py"]', "name": "SseWS"},
        headers=headers,
    ).json()

    calls = 0

    async def fake_route_with_tools(db, messages, tools, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ProviderChatResponse(
                content="",
                provider="gemini",
                model_id="gemini-test",
                tool_calls=[ToolCall(id="t1", name="ws_read_file", arguments={"path": "hello.py"})],
                tokens_in=25,
                tokens_out=10,
                total_tokens=35,
            )
        return ProviderChatResponse(
            content="`hello.py` defines `greet()` which returns `'hi'`.",
            provider="gemini",
            model_id="gemini-test",
            tokens_in=45,
            tokens_out=12,
            total_tokens=57,
        )

    from app.agent.agent_loop import chat_agent_loop
    from app.agent.orchestrator import ascen_agent

    with patch.object(ascen_agent, "_has_tool_capable_provider", return_value=True), patch.object(
        chat_agent_loop.router, "route_with_tools", fake_route_with_tools
    ):
        resp = client.post(
            f"/api/v1/conversations/{conv.id}/messages/stream",
            json={"content": "Explain hello.py", "workspace_id": ws_json["id"]},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert "event: agent_plan" in body
    assert "event: agent_tool_call" in body
    assert "event: agent_tool_result" in body
    assert "event: done" in body
    assert "agent_trace" in body
    assert "greet" in body
