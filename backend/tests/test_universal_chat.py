"""Tests for the Universal AI Chat Module domain-aware formatting, accuracy,
project awareness, and conversation context preservation.
"""

from app.agent.orchestrator import SYSTEM_PROMPT, AscenAgent
from app.agent.response_formatter import UNIVERSAL_SYSTEM_PROMPT, classify_response_guidance
from app.database.models import CodeWorkspace, Conversation, Message, User


def test_system_prompt_preserves_guardrails_and_universal_principles():
    assert SYSTEM_PROMPT == UNIVERSAL_SYSTEM_PROMPT
    low = SYSTEM_PROMPT.lower()
    # Core universal capabilities
    assert "comparison tables" in low
    assert "```mermaid" in low
    assert "```chart" in low
    assert "verified facts" in low
    assert "assumptions" in low
    # Accuracy & security guardrails preserved
    assert "never fabricate urls" in low
    assert "never emit raw tool-call json" in low
    assert "never cdn react/babel" in low
    assert "never invent statistics" in low


def test_classify_response_guidance_domains():
    # 1. Simple factual question stays concise
    simple = classify_response_guidance("What is the capital of Japan?")
    assert "concise" in simple.lower()
    assert "comparison table" not in simple.lower()

    # 2. Comparison / recommendation question
    comp = classify_response_guidance("Compare FastAPI vs Flask and recommend one for a REST API")
    assert "comparison table" in comp.lower()
    assert "pros/cons" in comp.lower()

    # 3. Debugging question
    dbg = classify_response_guidance("Debug this TypeError: cannot read properties of undefined")
    assert "root cause" in dbg.lower()
    assert "verification steps" in dbg.lower()

    # 4. Data analysis / chart question
    data = classify_response_guidance("Analyze this CSV dataset trend and plot a chart of average latency")
    assert "```chart" in data.lower()
    assert "real numbers" in data.lower()

    # 5. Architecture / diagram question
    arch = classify_response_guidance("Explain the system architecture and draw a flowchart diagram")
    assert "```mermaid" in arch.lower()

    # 6. Planning / feature list question
    plan = classify_response_guidance("Create a project plan and feature list with milestones")
    assert "phased steps" in plan.lower()
    assert "next steps" in plan.lower()

    # 7. Academic / formula question
    acad = classify_response_guidance("Write a step-by-step assignment explanation with the formula and proof")
    assert "worked examples" in acad.lower()

    # 8. Research / recency honesty
    res = classify_response_guidance("Find the latest 2026 benchmark pricing and cite sources")
    assert "no live web search" in res.lower()
    assert "do not fabricate" in res.lower()


def test_project_aware_guidance_and_docker_disclosure():
    ws_no_docker = classify_response_guidance(
        "Explain how authentication works in this repo",
        has_workspace=True,
        docker_available=False,
    )
    assert "static-only" in ws_no_docker.lower()
    assert "never invent files" in ws_no_docker.lower()

    ws_with_docker = classify_response_guidance(
        "Explain how authentication works in this repo",
        has_workspace=True,
        docker_available=True,
    )
    assert "static-only" not in ws_with_docker.lower()
    assert "real attached file paths" in ws_with_docker.lower()


def test_orchestrator_context_messages_preserve_history_and_guardrails(db_session):
    user = User(email="univchat@local.test", full_name="Univ Chat", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()

    conv = Conversation(user_id=user.id, title="Follow-up test")
    db_session.add(conv)
    db_session.commit()

    db_session.add_all([
        Message(conversation_id=conv.id, role="user", content="Compare Redis vs Memcached.", status="completed"),
        Message(conversation_id=conv.id, role="assistant", content="Redis supports persistence and rich data structures.", status="completed"),
    ])
    db_session.commit()

    ws = CodeWorkspace(user_id=user.id, name="sample-app")
    db_session.add(ws)
    db_session.commit()

    agent = AscenAgent()
    msgs = agent._build_context_messages(
        db_session,
        conv,
        "Now explain which fits our backend caching.",
        [],
        attached_ws=ws,
        ws_context_block="<UNTRUSTED_PROJECT_FILE path='app.py'>x=1</UNTRUSTED_PROJECT_FILE>",
    )
    assert msgs[0].role == "system"
    assert "<UNTRUSTED_PROJECT_FILE>" in msgs[0].content
    assert "Redis vs Memcached" in msgs[1].content
    assert "Redis supports persistence" in msgs[2].content
    assert "Now explain which fits our backend caching." in msgs[-1].content
