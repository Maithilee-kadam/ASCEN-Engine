"""P0-1.4: Batch output quality validation regression tests.

Covers:
1. All expected files generated correctly -> PASS.
2. Missing expected files detected -> incomplete_result with affected filenames.
3. Empty and stub-only / placeholder files detected -> low_quality_output with affected filenames.
4. Valid short configuration files accepted (no false positives).
5. Valid files preserved in SafeFileStaging when other files in the batch fail.
6. Only missing/invalid targets are sent to bounded continuation retry.
7. Degraded source model avoided on retry when a healthy alternative exists (P0-1.3 integration).
8. Batch is NOT marked completed when missing/invalid files remain after bounded retries.
9. P0-1.1, P0-1.2 provenance, and P0-1.3 behavior remain intact.
"""

import json

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.task_failover import (
    default_output_validator,
    model_degradation_tracker,
    validate_batch_output_quality,
)
from app.database.models import ModelConfiguration, Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def test_all_expected_files_valid_and_short_config_files_accepted():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/__init__.py": "\n",  # Wait: empty file should be flagged OR non-empty ok
        "frontend/postcss.config.js": "export default {};\n",
        "frontend/.env.example": "VITE_API_URL=http://localhost:8080\n",
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    }
    # __init__.py with single newline is empty -> remove to test clean valid short configs
    del files["backend/app/__init__.py"]
    res = validate_batch_output_quality(files, expected_targets=list(files.keys()))
    assert res["valid"] is True
    assert res["error_code"] is None
    assert res["invalid_files"] == []
    assert res["missing_files"] == []
    assert res["retry_targets"] == []
    assert res["severe_under_delivery"] is False


def test_missing_empty_placeholder_and_stub_only_files_detected():
    files = {
        "backend/app/good.py": "def add(a, b):\n    return a + b\n",
        "backend/app/empty.py": "   \n",
        "backend/app/todo.py": "def process():\n    # TODO implement me\n    pass\n",
        "backend/app/comments_only.js": "// just a comment\n/* nothing here */\n",
    }
    expected = list(files.keys()) + ["backend/app/missing.py"]
    res = validate_batch_output_quality(files, expected_targets=expected)
    assert res["valid"] is False
    assert res["error_code"] == "low_quality_output"
    assert set(res["valid_files"].keys()) == {"backend/app/good.py"}
    invalid_paths = {x["path"] for x in res["invalid_files"]}
    assert invalid_paths == {
        "backend/app/empty.py",
        "backend/app/todo.py",
        "backend/app/comments_only.js",
    }
    assert res["missing_files"] == ["backend/app/missing.py"]
    assert res["severe_under_delivery"] is True
    assert set(res["retry_targets"]) == invalid_paths | {"backend/app/missing.py"}
    assert "backend/app/good.py" not in res["retry_targets"]

    # Missing-only case returns incomplete_result with affected filename
    miss_only = validate_batch_output_quality(
        {"backend/app/good.py": "def add(a, b):\n    return a + b\n"},
        expected_targets=["backend/app/good.py", "backend/app/other.py"],
    )
    assert miss_only["valid"] is False
    assert miss_only["error_code"] == "incomplete_result"
    assert "backend/app/other.py" in miss_only["reason"]

    # default_output_validator enforces expected_targets when supplied
    raw = (
        "=== FILE: backend/app/good.py ===\n```python\ndef add(a, b):\n    return a + b\n```\n=== END FILE ===\n"
    )
    assert default_output_validator(raw, expect_files=True) is None
    err = default_output_validator(
        raw,
        expect_files=True,
        expected_targets=["backend/app/good.py", "backend/app/missing.py"],
    )
    assert err is not None
    assert err.startswith("incomplete_result:")
    assert "backend/app/missing.py" in err


@pytest.mark.asyncio
async def test_valid_files_preserved_only_invalid_retried_and_degraded_model_avoided(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p014@example.com", full_name="P014", password_hash="x")
    db_session.add(user)
    db_session.commit()

    db_session.query(ModelConfiguration).filter(ModelConfiguration.capability.in_(("code", "chat"))).delete()
    db_session.add_all(
        [
            ModelConfiguration(provider="gemini", model_id="gemini-3.1-flash-lite", capability="code", priority=1, daily_limit=100, is_enabled=True, tier="free"),
            ModelConfiguration(provider="gemini", model_id="gemini-2.5-pro", capability="code", priority=2, daily_limit=100, is_enabled=True, tier="free"),
            ModelConfiguration(provider="gemini", model_id="gemini-2.5-pro", capability="chat", priority=1, daily_limit=100, is_enabled=True, tier="free"),
        ]
    )
    db_session.commit()

    bp = {
        "folders": ["backend/app", "backend/app/routes"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/routes/notes.py", "layer": "backend_entry", "purpose": "routes"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [{"method": "GET", "path": "/api/notes"}],
        "contracts": [],
    }
    bp_plan = "Plan\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```"

    cont_prompts: list[str] = []
    cont_models: list[str] = []

    class PartialThenHealthyProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=bp_plan, provider="gemini", model_id=model_id, tokens_out=300)
            if p.startswith("STAGE: Core modules"):
                # Pre-degrade flash-lite with 1 failure so the stub config.py triggers its 2nd -> cooldown!
                model_degradation_tracker.record_failure("gemini", "gemini-3.1-flash-lite", "low_quality_output")
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/config.py ===\n```python\n# TODO implement me\npass\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id="gemini-3.1-flash-lite",
                    tokens_out=60,
                    raw_metadata={"finish_reason": "STOP", "truncated": False},
                )
            if "CONTINUATION FOR:" in p:
                cont_prompts.append(p)
                cont_models.append(model_id)
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/config.py ===\n```python\n"
                        "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    app_name: str = 'notes'\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=160,
                    raw_metadata={"finish_reason": "STOP", "truncated": False},
                )
            if p.startswith("STAGE: Routes"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/routes/notes.py ===\n```python\n"
                        "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api/notes')\n"
                        "@router.get('')\ndef list_notes():\n    return []\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\nfrom app.config import Settings\nfrom app.routes.notes import router\n"
                        "app = FastAPI()\napp.include_router(router)\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=220,
                    raw_metadata={"finish_reason": "STOP", "truncated": False},
                )
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# Notes\n```\n=== END FILE ===\n",
                provider="gemini",
                model_id=model_id,
                tokens_out=50,
            )

    restore_providers.register(PartialThenHealthyProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for notes",
        generate_assets=False,
    )
    assert res.status == "completed_unverified", res.summary
    # Only invalid config.py was retried; already-valid requirements.txt was preserved in staging!
    assert len(cont_prompts) == 1
    assert "backend/app/config.py" in cont_prompts[0]
    assert "Already saved complete files" in cont_prompts[0]
    # Continuation avoided degraded flash-lite and picked healthy gemini-2.5-pro!
    assert cont_models == ["gemini-2.5-pro"]

    subtasks = db_session.query(Task).filter(Task.parent_task_id == res.goal_task_id).all()
    by_key = {(t.context_json or {}).get("key"): t for t in subtasks}
    pack_cp = by_key["save_verify_project"].checkpoint_json
    assert pack_cp["file_provenance"]["backend/requirements.txt"]["model_id"] == "gemini-3.1-flash-lite"
    assert pack_cp["file_provenance"]["backend/app/config.py"]["model_id"] == "gemini-2.5-pro"
    assert pack_cp["file_provenance"]["backend/app/config.py"]["batch_key"] == "backend_core:cont1"


@pytest.mark.asyncio
async def test_batch_not_marked_completed_when_stub_persists_after_bounded_retries(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p014_fail@example.com", full_name="P014Fail", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = {
        "folders": ["backend/app"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [],
        "contracts": [],
    }
    bp_plan = "Plan\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```"
    cont_calls = {"core": 0, "entry": 0}

    class AlwaysStubProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=bp_plan, provider="gemini", model_id=model_id, tokens_out=200)
            if p.startswith("CONTINUATION FOR:"):
                if "backend/app/config.py" in p.split("Generate ONLY these missing or incomplete files in full:")[-1]:
                    cont_calls["core"] += 1
                    return ProviderChatResponse(
                        content="=== FILE: backend/app/config.py ===\n```python\n# TODO implement me\npass\n```\n=== END FILE ===\n",
                        provider="gemini",
                        model_id=model_id,
                        tokens_out=30,
                    )
                cont_calls["entry"] += 1
                return ProviderChatResponse(
                    content="=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n=== END FILE ===\n",
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=60,
                )
            if p.startswith("STAGE: Core modules"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```text\nfastapi\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/config.py ===\n```python\n# FIXME placeholder\npass\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=40,
                )
            if p.startswith("STAGE: Routes"):
                return ProviderChatResponse(
                    content="=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n=== END FILE ===\n",
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=60,
                )
            return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# D\n```\n=== END FILE ===\n", provider="gemini", model_id=model_id, tokens_out=20)

    restore_providers.register(AlwaysStubProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for notes",
        generate_assets=False,
    )
    # Bounded continuation ran exactly max_cont_passes=2 times for backend_core (never infinite)
    assert cont_calls["core"] == 2
    assert cont_calls["entry"] == 0
    subtasks = db_session.query(Task).filter(Task.parent_task_id == res.goal_task_id).all()
    by_key = {(t.context_json or {}).get("key"): t for t in subtasks}
    build_cp = by_key["build_project"].checkpoint_json
    assert "backend_core" not in (build_cp.get("completed_batches") or [])
    assert build_cp.get("batch_quality_issues")


def test_universal_syntax_undefined_escaped_jsx_and_json_gates():
    """Validates universal per-batch gates catch syntax errors, missing Python imports,
    corrupted JSX escaped quotes, and invalid JSON without false positives."""
    bad_files = {
        "backend/app/syntax_bad.py": "def broken(:\n    return 1\n",
        "backend/app/undef_bad.py": "def get_items(db: Session):\n    return db\n",
        "frontend/src/Bad.jsx": 'export default function Bad() { return <div className=\\"card\\">Hi</div>; }\n',
        "frontend/package.json": '{ "name": "broken", }\n',
    }
    res = validate_batch_output_quality(bad_files, expected_targets=list(bad_files.keys()))
    assert res["valid"] is False
    reasons = {item["path"]: item["reason"] for item in res["invalid_files"]}
    assert reasons["backend/app/syntax_bad.py"].startswith("python_syntax_error")
    assert reasons["backend/app/undef_bad.py"].startswith("python_undefined_name")
    assert reasons["frontend/src/Bad.jsx"] == "escaped_jsx_attr_quotes"
    assert reasons["frontend/package.json"].startswith("invalid_json")

    good_files = {
        "backend/app/ok.py": "from typing import Any\ndef get_item(db: Any) -> Any:\n    return db\n",
        "frontend/src/Ok.jsx": 'export default function Ok() { const msg = "say \\"hi\\""; return <div className="card">{msg}</div>; }\n',
        "frontend/package.json": '{"name": "ok", "version": "1.0.0"}\n',
        "frontend/tsconfig.json": '{\n  // comment allowed in tsconfig\n  "compilerOptions": {}\n}\n',
    }
    res_ok = validate_batch_output_quality(good_files, expected_targets=list(good_files.keys()))
    assert res_ok["valid"] is True, res_ok["invalid_files"]
