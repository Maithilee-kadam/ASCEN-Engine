"""Regression tests for ASCEN Chat Module quality, accuracy, truncation, and interruption handling."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.agent.coding_classifier import classify_coding_request
from app.agent.orchestrator import AscenAgent
from app.agent.response_formatter import UNIVERSAL_SYSTEM_PROMPT, classify_response_guidance
from app.core.exceptions import ProviderError
from app.database.models import Conversation, Message, Task, User
from app.integrations.base import ProviderChatResponse
from app.integrations.gemini import GeminiProvider
from app.integrations.openai_compat import OpenAICompatibleProvider
from app.integrations.openrouter import OpenRouterProvider


def _make_user_and_conv(db_session, email: str = "chatqa@example.com") -> tuple[User, Conversation]:
    user = User(email=email, full_name="Chat QA", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    conv = Conversation(user_id=user.id, title="QA Chat")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)
    return user, conv


def test_universal_prompt_and_guidance_cover_all_quality_rules():
    assert "ALL required imports" in UNIVERSAL_SYSTEM_PROMPT
    assert "API request/response formats" in UNIVERSAL_SYSTEM_PROMPT
    assert "preserve ALL previous requirements" in UNIVERSAL_SYSTEM_PROMPT
    assert "Never invent percentages, benchmarks, measurements" in UNIVERSAL_SYSTEM_PROMPT
    assert "time and space complexity" in UNIVERSAL_SYSTEM_PROMPT
    assert "word-count" in UNIVERSAL_SYSTEM_PROMPT
    assert "Never claim to remember details beyond" in UNIVERSAL_SYSTEM_PROMPT
    assert "distinguish static code inspection/review from real execution evidence" in UNIVERSAL_SYSTEM_PROMPT

    wc_hint = classify_response_guidance("Explain recursion in under 80 words")
    assert "word count" in wc_hint.lower()

    fu_hint = classify_response_guidance("Now also add error handling and return the complete updated code")
    assert "preserve all earlier requirements" in fu_hint.lower()

    algo_hint = classify_response_guidance("Explain binary search time complexity and edge cases")
    assert "time and space complexity" in algo_hint.lower()
    assert "limitations" in algo_hint.lower()

    code_intent = classify_coding_request("Write a Python function to reverse a linked list")
    assert "ALL required imports" in code_intent.prompt_hint
    assert "Do not claim the code was executed" in code_intent.prompt_hint


def test_context_window_expands_and_discloses_omitted_history(db_session):
    _, conv = _make_user_and_conv(db_session)
    for i in range(24):
        role = "user" if i % 2 == 0 else "assistant"
        db_session.add(Message(
            conversation_id=conv.id,
            role=role,
            content=f"Turn message {i}",
            status="completed",
        ))
    db_session.commit()

    agent = AscenAgent()
    msgs = agent._build_context_messages(db_session, conv, "Follow up", [])
    sys_msg = msgs[0].content
    assert "4 earlier message(s)" in sys_msg
    assert "Do not claim to remember details from omitted earlier messages" in sys_msg
    # Recent message #23 is preserved, oldest message #0 is omitted
    joined = "\n".join(m.content for m in msgs[1:])
    assert "Turn message 23" in joined
    assert "Turn message 0" not in joined


@pytest.mark.asyncio
async def test_gemini_raises_empty_content_and_propagates_max_tokens(monkeypatch):
    prov = GeminiProvider()
    monkeypatch.setattr(prov, "is_configured", lambda: True)

    def _mock_client(json_body):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value=json_body)
        client = AsyncMock()
        client.post = AsyncMock(return_value=resp)
        cm = AsyncMock()
        cm.__aenter__.return_value = client
        cm.__aexit__.return_value = False
        return cm

    # Empty text (e.g. SAFETY / thinking-only) must raise retryable=False so router fails over
    empty_body = {"candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}]}
    with patch("app.integrations.gemini.httpx.AsyncClient", return_value=_mock_client(empty_body)), \
         patch("app.integrations.gemini.get_effective_api_key", return_value="fake-key"):
        with pytest.raises(ProviderError) as exc_info:
            await prov.generate_chat([], model_id="gemini-test")
    assert exc_info.value.error_code == "empty_content"
    assert exc_info.value.retryable is False

    # MAX_TOKENS must flag raw_metadata["truncated"] == True
    trunc_body = {
        "candidates": [{"content": {"parts": [{"text": "def foo():\n    x = 1"}]}, "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 50, "totalTokenCount": 60},
    }
    with patch("app.integrations.gemini.httpx.AsyncClient", return_value=_mock_client(trunc_body)), \
         patch("app.integrations.gemini.get_effective_api_key", return_value="fake-key"):
        res = await prov.generate_chat([], model_id="gemini-test")
    assert res.raw_metadata["finish_reason"] == "MAX_TOKENS"
    assert res.raw_metadata["truncated"] is True


@pytest.mark.asyncio
async def test_openrouter_and_openai_compat_propagate_finish_reason(monkeypatch):
    def _mock_client(json_body):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value=json_body)
        client = AsyncMock()
        client.post = AsyncMock(return_value=resp)
        cm = AsyncMock()
        cm.__aenter__.return_value = client
        cm.__aexit__.return_value = False
        return cm

    body = {
        "choices": [{"message": {"content": "partial code"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 100, "total_tokens": 105},
    }

    or_prov = OpenRouterProvider()
    monkeypatch.setattr(or_prov, "is_configured", lambda: True)
    with patch("app.integrations.openrouter.httpx.AsyncClient", return_value=_mock_client(body)), \
         patch("app.integrations.openrouter.get_effective_api_key", return_value="fake-key"):
        r1 = await or_prov.generate_chat([], model_id="m1")
    assert r1.raw_metadata == {"finish_reason": "length", "truncated": True}

    compat = OpenAICompatibleProvider("custom_compat", default_base_url="https://example.com/v1")
    monkeypatch.setattr(compat, "is_configured", lambda: True)
    with patch("app.integrations.openai_compat.httpx.AsyncClient", return_value=_mock_client(body)), \
         patch("app.integrations.openai_compat.get_effective_api_key", return_value="fake-key"):
        r2 = await compat.generate_chat([], model_id="m2")
    assert r2.raw_metadata == {"finish_reason": "length", "truncated": True}


@pytest.mark.asyncio
async def test_orchestrator_warns_on_truncation_and_uses_higher_code_budget(db_session):
    user, conv = _make_user_and_conv(db_session, "trunc@example.com")
    agent = AscenAgent()
    captured: dict = {}

    async def _fake_route_chat(**kwargs):
        captured.update(kwargs)
        return ProviderChatResponse(
            content="```python\nimport math\nprint(math.sqrt(16))",
            provider="openrouter",
            model_id="mock-code",
            tokens_in=20,
            tokens_out=4096,
            raw_metadata={"finish_reason": "length", "truncated": True},
        )

    with patch.object(agent.router, "route_chat", side_effect=_fake_route_chat):
        res = await agent.handle_user_request(
            db_session,
            user_id=user.id,
            conversation=conv,
            prompt="Write a Python program to calculate square roots",
            attached_files=[],
        )

    assert captured["max_tokens"] == 4096
    assert captured["temperature"] == 0.3
    assert res.status == "completed"
    assert "output token limit" in res.content
    assert "may be incomplete" in res.content


@pytest.mark.asyncio
async def test_orchestrator_fails_honestly_on_partial_dag_error(db_session):
    user, conv = _make_user_and_conv(db_session, "dagfail@example.com")
    agent = AscenAgent()

    async def _partial_dag(db, tasks, runner, parent_task=None):
        return {
            tasks[0].id: "Partial draft only",
            f"__err__:{tasks[-1].id}": "Upstream provider interrupted.",
        }

    with patch("app.agent.orchestrator.task_executor.execute_dag", side_effect=_partial_dag):
        res = await agent.handle_user_request(
            db_session,
            user_id=user.id,
            conversation=conv,
            prompt="Compare FastAPI and Django, then design a scalable API architecture, and finally write deployment configs",
            attached_files=[],
        )

    assert res.status == "failed"
    assert res.content == ""
    assert "interrupted" in (res.error_message or "").lower()


@pytest.mark.asyncio
async def test_orchestrator_marks_cancelled_on_asyncio_cancel(db_session):
    user, conv = _make_user_and_conv(db_session, "cancel@example.com")
    agent = AscenAgent()

    with patch("app.agent.orchestrator.task_executor.execute_dag", side_effect=asyncio.CancelledError()):
        with pytest.raises(asyncio.CancelledError):
            await agent.handle_user_request(
                db_session,
                user_id=user.id,
                conversation=conv,
                prompt="Explain hash maps",
                attached_files=[],
            )

    t = (
        db_session.query(Task)
        .filter(Task.conversation_id == conv.id, Task.parent_task_id.is_(None))
        .order_by(Task.created_at.desc())
        .first()
    )
    assert t is not None
    assert t.status == "cancelled"
