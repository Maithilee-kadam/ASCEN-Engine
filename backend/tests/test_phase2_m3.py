import json
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
import pytest
from app.core.exceptions import ProviderError, ProviderTimeoutError
from app.database.models import UsageRecord, User
from app.integrations.base import (
    BaseAIProvider,
    ChatMessage,
    ProviderChatResponse,
    ToolCall,
    ToolDefinition,
    ToolResult,
)
from app.integrations.gemini import GeminiProvider
from app.integrations.openrouter import OpenRouterProvider
from app.router.omni_router import OmniRouter
from app.router.quota import QuotaTracker
from app.router.token_budget import TokenBudgetService
from app.tasks.manager import task_manager


def _tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(name="list_files", description="List files", parameters={"type": "object", "properties": {}}),
        ToolDefinition(name="read_file", description="Read file", parameters={"type": "object", "properties": {"path": {"type": "string"}}}),
        ToolDefinition(name="propose_edit", description="Edit file", parameters={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}}),
    ]


@pytest.mark.asyncio
async def test_gemini_sequential_tool_calls_preserve_exact_thought_signatures(monkeypatch):
    from app.integrations import gemini as gemini_mod

    monkeypatch.setattr(gemini_mod, "get_effective_api_key", lambda p, user_id=None: "AIzaSyMock1234567890")
    monkeypatch.setattr(gemini_mod, "get_provider_base_url", lambda p: "https://generativelanguage.googleapis.com/v1beta")

    sent_payloads: list[dict] = []
    responses = [
        {
            "candidates": [{"content": {"parts": [{"functionCall": {"name": "list_files", "args": {}}, "thoughtSignature": "SIG_TURN_1"}]}}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10, "thoughtsTokenCount": 20, "totalTokenCount": 80},
        },
        {
            "candidates": [{"content": {"parts": [{"functionCall": {"name": "read_file", "args": {"path": "app.py"}}, "thoughtSignature": "SIG_TURN_2"}]}}],
            "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 12, "thoughtsTokenCount": 15, "totalTokenCount": 117},
        },
        {
            "candidates": [{"content": {"parts": [{"functionCall": {"name": "propose_edit", "args": {"path": "app.py", "content": "x = 2\n"}}, "thoughtSignature": "SIG_TURN_3"}]}}],
            "usageMetadata": {"promptTokenCount": 130, "candidatesTokenCount": 20, "thoughtsTokenCount": 25, "totalTokenCount": 175},
        },
        {
            "candidates": [{"content": {"parts": [{"text": "Updated app.py cleanly."}]}}],
            "usageMetadata": {"promptTokenCount": 160, "candidatesTokenCount": 8, "totalTokenCount": 168},
        },
    ]
    call_idx = 0

    async def fake_post(url, params=None, json=None):
        nonlocal call_idx
        sent_payloads.append(json)
        r = MagicMock()
        r.raise_for_status = MagicMock()
        r.json.return_value = responses[call_idx]
        call_idx += 1
        return r

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.side_effect = fake_post

    prov = GeminiProvider()
    messages = [ChatMessage(role="user", content="Update x to 2 in app.py")]
    results_seq = [
        {"files": ["app.py"]},
        {"content": "x = 1\n"},
        {"staged": True, "path": "app.py"},
    ]

    with patch("app.integrations.gemini.httpx.AsyncClient", return_value=mock_client):
        for step in range(3):
            res = await prov.generate_with_tools(messages, _tools(), model_id="gemini-3.1-flash-lite")
            assert len(res.tool_calls) == 1
            tc = res.tool_calls[0]
            assert tc.thought_signature == f"SIG_TURN_{step + 1}"
            assert res.provider_metadata["thought_signatures"] == [f"SIG_TURN_{step + 1}"]
            messages.append(
                ChatMessage(
                    role="assistant",
                    content=res.content,
                    tool_calls=res.tool_calls,
                    provider_metadata=res.provider_metadata,
                )
            )
            messages.append(
                ChatMessage(
                    role="tool",
                    content="",
                    tool_results=[ToolResult(call_id=tc.id, name=tc.name, content=results_seq[step])],
                )
            )

        final = await prov.generate_with_tools(messages, _tools(), model_id="gemini-3.1-flash-lite")
        assert final.content == "Updated app.py cleanly."
        assert final.tool_calls == []

    # Verify turn 4 payload echoed ALL 3 previous thoughtSignatures verbatim!
    final_contents = sent_payloads[3]["contents"]
    echoed_sigs = [
        p.get("thoughtSignature")
        for turn in final_contents
        if turn["role"] == "model"
        for p in turn["parts"]
        if "thoughtSignature" in p
    ]
    assert echoed_sigs == ["SIG_TURN_1", "SIG_TURN_2", "SIG_TURN_3"]
    # Verify tool declarations sent natively
    assert "functionDeclarations" in sent_payloads[0]["tools"][0]


def test_incompatible_thought_signatures_are_stripped_across_models_and_providers():
    gemini_tc = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "a.py"},
        thought_signature="GEMINI_SECRET_SIG",
        raw_provider="gemini",
        raw_model_id="gemini-3.1-flash-lite",
    )
    msgs = [
        ChatMessage(role="user", content="check"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[gemini_tc],
            provider_metadata={"provider": "gemini", "model_id": "gemini-3.1-flash-lite", "raw_parts": [{"functionCall": {"name": "read_file", "args": {"path": "a.py"}}, "thoughtSignature": "GEMINI_SECRET_SIG"}]},
        ),
        ChatMessage(role="tool", content="", tool_results=[ToolResult(call_id="c1", name="read_file", content={"ok": True})]),
    ]

    # Switching to a DIFFERENT Gemini model strips old model's signature
    _, contents_other_gem = GeminiProvider()._build_tool_contents(msgs, model_id="gemini-3.8-flash")
    assert "GEMINI_SECRET_SIG" not in json.dumps(contents_other_gem)

    # Switching to OpenRouter strips ALL Gemini thought signatures and maps tool_call_id properly
    or_msgs = OpenRouterProvider()._format_tool_messages(msgs)
    assert "GEMINI_SECRET_SIG" not in json.dumps(or_msgs)
    assert or_msgs[1]["tool_calls"][0]["id"] == "c1"
    assert or_msgs[2]["role"] == "tool"
    assert or_msgs[2]["tool_call_id"] == "c1"


@pytest.mark.asyncio
async def test_openrouter_tool_calling_and_unsupported_capability(monkeypatch):
    from app.integrations import openrouter as or_mod

    monkeypatch.setattr(or_mod, "get_effective_api_key", lambda p, user_id=None: "sk-or-v1-mock12345678")
    monkeypatch.setattr(or_mod, "get_provider_base_url", lambda p: "https://openrouter.ai/api/v1")

    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_abc",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path": "main.py"}'},
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 40, "completion_tokens": 15, "total_tokens": 55, "completion_tokens_details": {"reasoning_tokens": 5}},
    }
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.return_value = fake_resp

    with patch("app.integrations.openrouter.httpx.AsyncClient", return_value=mock_client):
        res = await OpenRouterProvider().generate_with_tools(
            [ChatMessage(role="user", content="Read main.py")],
            _tools(),
            model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
        )
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].id == "call_abc"
    assert res.tool_calls[0].arguments == {"path": "main.py"}
    assert res.tokens_thinking == 5

    # Unsupported model HTTP 404 maps cleanly to tools_not_supported
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    bad = httpx.Response(404, request=req, text='{"error":{"message":"No endpoints found that support tool use"}}')
    mock_bad = AsyncMock()
    mock_bad.__aenter__.return_value.post.side_effect = httpx.HTTPStatusError("404", request=req, response=bad)

    with patch("app.integrations.openrouter.httpx.AsyncClient", return_value=mock_bad):
        with pytest.raises(ProviderError) as exc:
            await OpenRouterProvider().generate_with_tools(
                [ChatMessage(role="user", content="hi")],
                _tools(),
                model_id="no-tools-model:free",
            )
    assert exc.value.error_code == "tools_not_supported"


@pytest.mark.asyncio
async def test_omni_router_route_with_tools_skips_unsupported_and_fails_over(db_session, restore_providers):
    user = User(email="m3router@example.com", full_name="M3", password_hash="x")
    db_session.add(user)
    db_session.commit()
    task = task_manager.create_task(db_session, user_id=user.id, title="Tool route")

    class _NoToolProv(BaseAIProvider):
        name = "cohere"
        supports_tools = False
        def is_configured(self): return True

    class _FailToolProv(BaseAIProvider):
        name = "openrouter"
        supports_tools = True
        def is_configured(self): return True
        async def generate_with_tools(self, *args, **kwargs):
            raise ProviderTimeoutError("openrouter timed out")

    class _GoodToolProv(BaseAIProvider):
        name = "gemini"
        supports_tools = True
        def is_configured(self): return True
        async def generate_with_tools(self, messages, tools, model_id, **kwargs):
            return ProviderChatResponse(
                content="",
                provider=self.name,
                model_id=model_id,
                tokens_in=60,
                tokens_out=15,
                tokens_thinking=10,
                total_tokens=85,
                tool_calls=[ToolCall(id="g1", name="list_files", arguments={}, thought_signature="SIG", raw_provider="gemini", raw_model_id=model_id)],
                provider_metadata={"provider": "gemini", "model_id": model_id, "thought_signatures": ["SIG"]},
            )

    restore_providers.register(_NoToolProv())
    restore_providers.register(_FailToolProv())
    restore_providers.register(_GoodToolProv())

    budget = TokenBudgetService(tracker=QuotaTracker())
    router = OmniRouter(registry=restore_providers, tracker=budget.tracker, budget=budget)

    res = await router.route_with_tools(
        db_session,
        [ChatMessage(role="user", content="inspect repo")],
        _tools(),
        capability="code",
        user_id=user.id,
        task_id=task.id,
    )
    assert res.provider == "gemini"
    assert res.tool_calls[0].name == "list_files"
    assert budget.active_reservation_count() == 0

    totals = budget.tracker.get_task_token_totals(db_session, user_id=user.id, task_id=task.id)
    assert totals["total_tokens"] == 85
    assert totals["turn_count"] == 1
