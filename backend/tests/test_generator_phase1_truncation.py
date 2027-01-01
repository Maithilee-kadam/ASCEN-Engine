"""Generator Phase 1 tests: Truncation detection, safe fence stripping & partial file preservation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.project_builder import (
    is_response_truncated,
    parse_multi_file_output,
    parse_multi_file_output_detailed,
)
from app.agent.task_failover import (
    SafeFileStaging,
    TaskFailoverEngine,
    classify_failure,
    default_output_validator,
)
from app.core.exceptions import ProviderError
from app.database.models import ModelConfiguration, Task, User
from app.database.session import Base
from app.integrations.base import ProviderChatResponse
from app.integrations.cohere import CohereProvider
from app.integrations.huggingface import HuggingFaceProvider
from app.router.token_budget import BudgetLimits, BudgetReservation


def test_stray_opening_jsx_fence_always_stripped_and_flagged_truncated():
    raw = (
        "=== FILE: frontend/src/App.jsx ===\n"
        "```jsx\n"
        "import React from 'react';\n"
        "export default function App() {\n"
        "  return <div>Half"
    )
    detailed = parse_multi_file_output_detailed(raw)
    assert "frontend/src/App.jsx" in detailed.files
    assert not detailed.files["frontend/src/App.jsx"].lstrip().startswith("```")
    assert "import React" in detailed.files["frontend/src/App.jsx"]
    assert detailed.truncated_files == ["frontend/src/App.jsx"]
    assert detailed.stripped_fences == ["frontend/src/App.jsx"]
    assert detailed.unclosed_tail is True
    assert detailed.complete_files == {}
    # Backward-compatible wrapper also never leaks raw ```jsx
    plain = parse_multi_file_output(raw)
    assert not plain["frontend/src/App.jsx"].lstrip().startswith("```")


def test_commerce_backend_truncation_preserves_complete_files_only():
    raw = (
        "=== FILE: backend/app/config.py ===\n"
        "```python\n"
        "PORT = 8000\n"
        "```\n\n"
        "=== FILE: backend/app/database.py ===\n"
        "```python\n"
        "DATABASE_URL = 'sqlite:///./ecommerce.db'\n"
        "```\n\n"
        "=== FILE: backend/app/routes/orders.py ===\n"
        "```python\n"
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter(prefix='/api/orders')\n"
        "@router.post('')\n"
        "def create_order(db: Session = Depends"
    )
    detailed = parse_multi_file_output_detailed(raw)
    assert set(detailed.complete_files.keys()) == {"backend/app/config.py", "backend/app/database.py"}
    assert detailed.truncated_files == ["backend/app/routes/orders.py"]
    assert "backend/app/routes/orders.py" not in detailed.complete_files
    assert "```" not in detailed.files["backend/app/routes/orders.py"]

    val_err = default_output_validator(raw, expect_files=True)
    assert val_err is not None
    assert val_err.startswith("truncated_output:")
    assert "orders.py" in val_err


def test_end_file_marker_and_nested_markdown_fences():
    raw = (
        "=== FILE: README.md ===\n"
        "```markdown\n"
        "# Demo\n"
        "```text\n"
        "backend/\n"
        "  main.py\n"
        "```\n"
        "Run instructions here.\n"
        "```\n"
        "=== END FILE ===\n\n"
        "=== FILE: backend/main.py ===\n"
        "```python\n"
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "```\n"
        "=== END FILE ===\n"
    )
    detailed = parse_multi_file_output_detailed(raw)
    assert detailed.truncated_files == []
    assert detailed.unclosed_tail is False
    assert set(detailed.complete_files.keys()) == {"README.md", "backend/main.py"}
    assert "```text" in detailed.files["README.md"]
    assert not detailed.files["backend/main.py"].startswith("```")


def test_is_response_truncated_and_classify_failure():
    assert is_response_truncated("ok", {"finish_reason": "stop", "truncated": False})[0] is False
    assert is_response_truncated("cut", {"finish_reason": "length"})[0] is True
    assert is_response_truncated("cut", {"finish_reason": "MAX_TOKENS"})[0] is True
    assert is_response_truncated("cut", {"truncated": True})[0] is True
    assert is_response_truncated(
        "=== FILE: a.py ===\n```python\nx = 1",
        {},
        expect_files=True,
    )[0] is True

    fc = classify_failure(ProviderError(error_code="truncated_output", internal_detail="cut"))
    assert fc.category == "truncated_output"
    assert fc.strategy == "immediate_failover"


@pytest.mark.asyncio
async def test_failover_detects_finish_reason_truncation_preserves_valid_files_and_recovers(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'tf_trunc.db'}")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    try:
        user = User(email="tf@example.com", password_hash="x", full_name="TF")
        db.add(user)
        db.commit()
        db.refresh(user)
        task = Task(
            user_id=user.id,
            title="Generate fastapi backend files",
            description="E-commerce backend",
            task_type="code",
            status="running",
            context_json={"key": "build_backend"},
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        class _PrimaryTrunc:
            async def generate_chat(self, **_kw):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/config.py ===\n```python\nPORT = 8000\n```\n\n"
                        "=== FILE: backend/orders.py ===\n```python\ndef create(db=Depends"
                    ),
                    provider="p1",
                    model_id="m1",
                    raw_metadata={"finish_reason": "length", "truncated": True},
                )

        class _BackupComplete:
            async def generate_chat(self, **kw):
                # Recovery context should preserve valid config.py and ask not to overwrite unrelated files
                assert "backend/config.py" in kw["messages"][1].content
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/orders.py ===\n```python\ndef create(): return {'ok': True}\n```\n\n"
                        "=== FILE: backend/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n"
                    ),
                    provider="p2",
                    model_id="m2",
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )

        cfgs = [
            SimpleNamespace(provider="p1", model_id="m1", capability="code", tier=1, is_enabled=True, timeout_seconds=30),
            SimpleNamespace(provider="p2", model_id="m2", capability="code", tier=2, is_enabled=True, timeout_seconds=30),
        ]
        recorded = []
        fake_router = SimpleNamespace(
            registry=SimpleNamespace(get=lambda name: _PrimaryTrunc() if name == "p1" else _BackupComplete()),
            tracker=SimpleNamespace(record=lambda *a, **kw: recorded.append(kw)),
            _raise_if_none=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should have candidates")),
        )
        fake_budget = SimpleNamespace(
            check_and_reserve=lambda *a, **kw: SimpleNamespace(
                reservation_id="r1",
                user_id=user.id,
                task_id=task.id,
                reserved_tokens=1000,
                reserved_turns=1,
                effective_max_output_tokens=8000,
            ),
            reconcile_and_release=lambda _res, fn: fn(),
            release_reservation=lambda _res: None,
        )
        engine = TaskFailoverEngine(router=fake_router, budget=fake_budget)
        staging = SafeFileStaging()

        with patch.object(engine, "_select_candidates", return_value=(cfgs, True, False, False)):
            with patch("app.agent.task_failover.mark_dynamic_key_used", lambda *a, **kw: None):
                with patch("app.agent.task_failover.get_active_cooldown", return_value=None):
                    resp = await engine.execute_step_with_failover(
                        db=db,
                        task_obj=task,
                        parent_task=None,
                        user_id=user.id,
                        capability="code",
                        system_prompt="SYS",
                        user_prompt="Build backend",
                        original_request="E-commerce",
                        plan_steps=[],
                        completed_subtasks=[],
                        remaining_work=["build_backend"],
                        staging=staging,
                        max_tokens=8000,
                        output_validator=lambda txt: default_output_validator(txt, expect_files=True),
                    )

        assert resp.provider == "p2"
        # Valid file from truncated primary attempt was PRESERVED (not lost!)
        assert "backend/config.py" in staging.files
        # Truncated file from primary was NOT saved as complete!
        assert "backend/orders.py" not in staging.files
        # Recorded failure reason was truncated_output
        assert any(r.get("error_code") == "truncated_output" for r in recorded)
        assert task.checkpoint_json["truncated"] is False
        assert task.checkpoint_json["finish_reason"] == "stop"
    finally:
        db.close()
        eng.dispose()


@pytest.mark.asyncio
async def test_cohere_and_huggingface_populate_truncation_metadata():
    # Cohere MAX_TOKENS
    cohere_resp = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "message": {"content": [{"text": "partial"}]},
            "finish_reason": "MAX_TOKENS",
            "usage": {"tokens": {"input_tokens": 10, "output_tokens": 50, "total_tokens": 60}},
        },
    )
    hf_resp = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 50, "total_tokens": 60},
        },
    )

    class _FakeClient:
        def __init__(self, reply):
            self._reply = reply

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return self._reply

    from app.integrations.base import ChatMessage
    msgs = [ChatMessage(role="user", content="hi")]

    with patch("app.integrations.cohere.get_effective_api_key", return_value="k"):
        with patch("app.integrations.cohere.httpx.AsyncClient", return_value=_FakeClient(cohere_resp)):
            c_out = await CohereProvider().generate_chat(msgs, "command-r")
    assert c_out.raw_metadata["finish_reason"] == "MAX_TOKENS"
    assert c_out.raw_metadata["truncated"] is True

    with patch("app.integrations.huggingface.get_effective_api_key", return_value="k"):
        with patch("app.integrations.huggingface.httpx.AsyncClient", return_value=_FakeClient(hf_resp)):
            h_out = await HuggingFaceProvider().generate_chat(msgs, "model")
    assert h_out.raw_metadata["finish_reason"] == "length"
    assert h_out.raw_metadata["truncated"] is True
