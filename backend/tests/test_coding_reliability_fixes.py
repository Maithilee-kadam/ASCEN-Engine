"""Regression tests for coding reliability fixes:
1. Lightweight coding model batch-size capping without breaking healthy default (6).
2. Autonomous repair loop rolls back regressing patch and retries with regression feedback.
3. Workspace coding loop injects corrective hint on duplicate tool calls and reports failed status on stall.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agent.autonomous import (
    AutonomousAgentEngine,
    REPAIR_STATUS_UNVERIFIED,
    _build_targeted_repair_prompt,
)
from app.agent.coding_loop import CodingAgentLoop
from app.agent.task_failover import (
    ModelDegradationTracker,
    SafeFileStaging,
    compute_adaptive_batch_size,
    is_lightweight_coding_model,
)
from app.core.config import get_settings
from app.database.models import CodeWorkspace, Task, User
from app.integrations.base import ProviderChatResponse, ToolCall
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from app.services.workspace_service import workspace_service
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


def test_lightweight_model_detection_and_batch_cap():
    assert is_lightweight_coding_model("gemini-3.1-flash-lite") is True
    assert is_lightweight_coding_model("nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free") is True
    assert is_lightweight_coding_model("Qwen/Qwen2.5-7B-Instruct") is True
    assert is_lightweight_coding_model("gemini-2.5-flash") is False
    assert is_lightweight_coding_model("gemini-2.5-pro") is False
    assert is_lightweight_coding_model(None) is False

    tracker = ModelDegradationTracker(threshold=2, window_seconds=300.0, cooldown_seconds=180.0)
    # Without cap -> existing healthy contract stays 6
    assert compute_adaptive_batch_size("gemini", "gemini-2.5-pro", tracker=tracker) == 6
    # With lightweight cap -> capped at 3 when healthy, shrinks to 2 when degraded
    assert compute_adaptive_batch_size("gemini", "gemini-3.1-flash-lite", max_files_cap=3, tracker=tracker) == 3
    tracker.record_failure("gemini", "gemini-3.1-flash-lite", "truncated_output", now=10.0)
    tracker.record_failure("gemini", "gemini-3.1-flash-lite", "truncated_output", now=15.0)
    assert compute_adaptive_batch_size("gemini", "gemini-3.1-flash-lite", max_files_cap=3, tracker=tracker, now=20.0) == 2


def test_targeted_repair_prompt_includes_regression_feedback():
    prompt = _build_targeted_repair_prompt(
        "build portal",
        {"failed_checks": [], "diagnosis": {}},
        {"backend/app/main.py": "from fastapi import FastAPI\n"},
        attempt=2,
        max_attempts=3,
        regression_feedback="check:python_cross_file_references regressed PASSED -> FAILED",
    )
    assert "PREVIOUS REPAIR ATTEMPT WAS ROLLED BACK DUE TO REGRESSION" in prompt
    assert "python_cross_file_references regressed PASSED -> FAILED" in prompt


@pytest.mark.asyncio
async def test_repair_loop_retries_with_feedback_after_regression(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))

    user = User(email="retry-reg@example.com", full_name="Retry", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(user_id=user.id, title="p", task_type="autonomous_goal", status="running")
    db_session.add(parent)
    db_session.commit()
    sub = Task(user_id=user.id, parent_task_id=parent.id, title="v", task_type="code", status="running", checkpoint_json={})
    db_session.add(sub)
    db_session.commit()

    seen_prompts: list[str] = []

    class RegressionThenFixProvider(MockAIProvider):
        def __init__(self):
            super().__init__("gemini", configured=True)
            self.calls = 0

        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            self.calls += 1
            seen_prompts.append(messages[-1].content)
            if self.calls == 1:
                # Attempt 1 is syntactically valid but breaks python_local_imports_resolve (regression PASSED -> FAILED)
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\n"
                        "import requests\n"
                        "from app.missing_helper import helper\n"
                        "app = FastAPI()\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id=model_id,
                )
            # Attempt 2 applies clean fix: declares missing requests dependency
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/requirements.txt ===\n```text\n"
                    "fastapi\nuvicorn\nrequests\n"
                    "```\n=== END FILE ===\n"
                ),
                provider="gemini",
                model_id=model_id,
            )

    provider = RegressionThenFixProvider()
    restore_providers.register(provider)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    staging = SafeFileStaging()
    # Missing declared dep 'requests' causes initial static failure while python_syntax passes.
    staging.stage_and_merge(
        task_id="t1",
        candidate_files={
            "backend/app/main.py": "from fastapi import FastAPI\nimport requests\napp = FastAPI()\n",
            "backend/requirements.txt": "fastapi\nuvicorn\n",
        },
    )

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    _s, _m, rep, _z, _a, _b = await engine._verify_repair_and_package(
        db_session,
        db_lock=asyncio.Lock(),
        user_id=user.id,
        task_obj=sub,
        parent_task=parent,
        cleaned_goal="Create a FastAPI app",
        stack={"slug": "retry-reg-app"},
        staging=staging,
        dep_context={},
        blueprint={},
        plan_snapshot=[],
        completed_keys=[],
        max_repair_attempts=3,
    )
    assert provider.calls == 2
    assert "ROLLED BACK DUE TO REGRESSION" in seen_prompts[1]
    assert rep["repair_summary"]["attempts"] == 2
    assert rep["repair_attempts_detail"][0]["rollback_status"] == "rolled_back"
    assert rep["repair_attempts_detail"][1]["regression_result"] == "PASSED"
    assert rep["repair_status"] == REPAIR_STATUS_UNVERIFIED
    # Valid main.py was preserved (rolled back from attempt 1) and requirements.txt was fixed.
    assert "app = FastAPI()" in staging.files["backend/app/main.py"]
    assert "requests" in staging.files["backend/requirements.txt"]


@pytest.mark.asyncio
async def test_coding_loop_warns_on_dup_streak_and_fails_on_stall(
    client, db_session, restore_providers, tmp_path: Path, monkeypatch
):
    import io
    import zipfile
    from tests.conftest import register_and_login

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))

    headers, _ = register_and_login(client, "dup-loop@example.com", "DupLoop")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/app.py", "print('hello')\n")
    buf.seek(0)
    resp = client.post(
        "/api/v1/workspaces/upload-zip",
        headers=headers,
        data={"name": "dup-ws"},
        files={"file": ("demo.zip", buf, "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    user = db_session.query(User).filter(User.email == "dup-loop@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, resp.json()["id"])

    seen_hints: list[str] = []

    class StuckLoopProvider(MockAIProvider):
        def __init__(self):
            super().__init__("gemini", configured=True)
            self.supports_tools = True

        async def generate_with_tools(self, messages, tools, model_id, timeout_seconds=45.0, temperature=0.2, max_tokens=2048):
            for m in messages:
                if m.role == "user" and "STOP re-running the same tool call" in (m.content or ""):
                    seen_hints.append(m.content)
            return ProviderChatResponse(
                content="",
                provider="gemini",
                model_id=model_id,
                tool_calls=[
                    ToolCall(
                        id=f"call_{len(seen_hints)}",
                        name="read_file",
                        arguments={"path": "app.py"},
                    )
                ],
            )

    restore_providers.register(StuckLoopProvider())
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    loop = CodingAgentLoop(router=OmniRouter(registry=restore_providers))
    result = await loop.run(
        db_session,
        ws=ws,
        user_id=user.id,
        instruction="Inspect and update app.py",
    )
    assert seen_hints, "Expected corrective user hint when dup_streak hits 2"
    assert result["status"] == "failed"
    assert result["turns_used"] == 4
    task_row = db_session.query(Task).filter(Task.id == result["task_id"]).first()
    assert task_row is not None
    assert task_row.status == "failed"
    assert "repeated identical tool calls" in (task_row.error_message or "")
    assert task_row.result_data["stopped_on_duplicate_calls"] is True
    assert all(st != "completed" for st in result["phase_state"].values())


@pytest.mark.asyncio
async def test_coding_loop_stops_repeated_distinct_search_code_queries(
    client, db_session, restore_providers, tmp_path: Path, monkeypatch
):
    import io
    import zipfile
    from tests.conftest import register_and_login

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))

    headers, _ = register_and_login(client, "search-loop@example.com", "SearchLoop")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/app.py", "THEME = 'light'\n")
    buf.seek(0)
    resp = client.post(
        "/api/v1/workspaces/upload-zip",
        headers=headers,
        data={"name": "search-ws"},
        files={"file": ("demo.zip", buf, "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    user = db_session.query(User).filter(User.email == "search-loop@example.com").first()
    ws = workspace_service.get_user_workspace(db_session, user.id, resp.json()["id"])

    warn_hints: list[str] = []
    limit_notices = 0

    class SearchChurnProvider(MockAIProvider):
        def __init__(self):
            super().__init__("gemini", configured=True)
            self.supports_tools = True
            self.step = 0

        async def generate_with_tools(self, messages, tools, model_id, timeout_seconds=45.0, temperature=0.2, max_tokens=2048):
            nonlocal limit_notices
            for m in messages:
                if m.role == "user" and "Stop doing exploratory keyword searches" in (m.content or ""):
                    warn_hints.append(m.content)
                for tr in m.tool_results or []:
                    if isinstance(tr.content, dict) and tr.content.get("search_limit_reached"):
                        limit_notices += 1
            self.step += 1
            return ProviderChatResponse(
                content="",
                provider="gemini",
                model_id=model_id,
                tool_calls=[
                    ToolCall(
                        id=f"search_{self.step}",
                        name="search_code",
                        arguments={"query": f"theme_token_{self.step}"},
                    )
                ],
            )

    restore_providers.register(SearchChurnProvider())
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    loop = CodingAgentLoop(router=OmniRouter(registry=restore_providers))
    result = await loop.run(
        db_session,
        ws=ws,
        user_id=user.id,
        instruction="change theme of ui",
    )
    assert warn_hints, "Expected warning after hitting search_code warn threshold"
    assert limit_notices > 0, "Expected search_limit_reached block after 8 distinct searches"
    assert result["status"] == "failed"
    assert result["turns_used"] == 11  # 8 searches + 3 blocked retries, far below 24-turn limit
