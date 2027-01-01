"""P0-1.2: Per-batch and per-file model provenance regression tests.

Covers:
1. Successful batch provenance with all 9 required fields.
2. Multiple batches using different models.
3. Individual file provenance linking each file to batch_key, provider, model_id.
4. Continuation preserving previous batch & file provenance.
5. Resume preserving provenance from checkpoints.
6. Repair preserving original provenance on untouched files and updating repaired files.
7. Missing/blank provider & model_id handled safely ('unknown').
8. Bounded provenance & zero secrets/prompt/response bodies leaked.
"""

import json

import pytest

from app.agent.autonomous import (
    AutonomousAgentEngine,
    _make_batch_provenance_record,
    _upsert_batch_provenance,
)
from app.agent.task_failover import SafeFileStaging
from app.database.models import ModelConfiguration, Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


_EXPECTED_PROV_KEYS = {
    "batch_key",
    "provider",
    "model_id",
    "tokens_out",
    "output_chars",
    "finish_reason",
    "truncated",
    "files_received",
    "files_expected",
}

_BP = {
    "folders": ["backend/app", "backend/app/services", "backend/app/routes"],
    "required_files": [
        {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
        {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "config"},
        {"path": "backend/app/services/note_service.py", "layer": "backend_services", "purpose": "svc"},
        {"path": "backend/app/routes/notes.py", "layer": "backend_entry", "purpose": "routes"},
        {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
    ],
    "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": []},
    "entry_points": {"backend": "backend/app/main.py"},
    "api_endpoints": [{"method": "GET", "path": "/api/notes"}],
    "contracts": [],
}


def _bp_plan() -> str:
    return "Plan\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(_BP) + "\n```"


def test_provenance_record_handles_missing_metadata_and_is_bounded():
    rec = _make_batch_provenance_record(
        batch_key="backend_core",
        provider=None,
        model_id="   ",
        tokens_out=None,
        output_chars=120,
        finish_reason="STOP",
        truncated=False,
        files_received=2,
        files_expected=2,
    )
    assert set(rec.keys()) == _EXPECTED_PROV_KEYS
    assert rec["provider"] == "unknown"
    assert rec["model_id"] == "unknown"
    assert rec["tokens_out"] == 0

    # Upsert deduplicates by batch_key and enforces max_entries bound
    items = []
    for i in range(80):
        items = _upsert_batch_provenance(
            items,
            _make_batch_provenance_record(
                batch_key=f"batch_{i}",
                provider="gemini",
                model_id="gemini-2.5-pro",
                tokens_out=100,
                output_chars=400,
                finish_reason="STOP",
                truncated=False,
                files_received=1,
                files_expected=1,
            ),
            max_entries=10,
        )
    assert len(items) == 10
    assert items[0]["batch_key"] == "batch_70"
    assert items[-1]["batch_key"] == "batch_79"

    items = _upsert_batch_provenance(items, {**items[-1], "tokens_out": 999}, max_entries=10)
    assert len(items) == 10
    assert items[-1]["tokens_out"] == 999


def test_safe_file_staging_provenance_does_not_overwrite_unrelated_files():
    staging = SafeFileStaging()
    staging.stage_and_merge(
        task_id="t1",
        candidate_files={"a.py": "print('a')", "b.py": "print('b')"},
        source_batch="backend_core",
        source_provider="openrouter",
        source_model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
    )
    # Later repair updates ONLY b.py using a different model
    staging.stage_and_merge(
        task_id="t1:repair:1",
        candidate_files={"b.py": "print('b_fixed')"},
        allow_overwrite_other_task=True,
        source_batch="repair:1",
        source_provider="gemini",
        source_model_id="gemini-2.5-pro",
    )
    prov = staging.export_provenance()
    assert prov["a.py"]["batch_key"] == "backend_core"
    assert prov["a.py"]["provider"] == "openrouter"
    assert prov["a.py"]["model_id"] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert prov["b.py"]["batch_key"] == "repair:1"
    assert prov["b.py"]["provider"] == "gemini"
    assert prov["b.py"]["model_id"] == "gemini-2.5-pro"

    # Restoring older provenance must never overwrite newer entries
    staging.restore_provenance(
        {"b.py": {"batch_key": "old", "provider": "old", "model_id": "old", "version": 1}}
    )
    assert staging.export_provenance()["b.py"]["model_id"] == "gemini-2.5-pro"


@pytest.mark.asyncio
async def test_multi_batch_continuation_and_repair_preserve_per_batch_and_file_provenance(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="prov1@example.com", full_name="Prov", password_hash="x")
    db_session.add(user)
    db_session.commit()

    class MultiModelProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=_bp_plan(), provider="gemini", model_id="gemini-2.5-pro", tokens_out=400)
            if p.startswith("STAGE: Core modules") or p.startswith("STAGE: Backend core"):
                # Truncates after emitting requirements.txt so continuation runs!
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings):"
                    ),
                    provider="openrouter",
                    model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
                    tokens_out=1200,
                    raw_metadata={"finish_reason": "length", "truncated": True},
                )
            if "CONTINUATION FOR:" in p:
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id="gemini-2.5-pro",
                    tokens_out=250,
                    raw_metadata={"finish_reason": "STOP", "truncated": False},
                )
            if p.startswith("STAGE: Services") or p.startswith("STAGE: Backend services"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/services/note_service.py ===\n```python\n"
                        "class NoteService:\n    def list_all(self): return []\n```\n=== END FILE ===\n"
                    ),
                    provider="cohere",
                    model_id="command-a-03-2025",
                    tokens_out=180,
                    raw_metadata={"finish_reason": "COMPLETE", "truncated": False},
                )
            if p.startswith("STAGE: Routes") or p.startswith("STAGE: Backend routes"):
                # Intentionally omit FastAPI() in main.py so repair triggers once!
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/routes/notes.py ===\n```python\n"
                        "from fastapi import APIRouter\nfrom app.services.note_service import NoteService\n"
                        "router = APIRouter(prefix='/api/notes')\n@router.get('')\ndef list_n(): return NoteService().list_all()\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from app.routes.notes import router\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider="openrouter",
                    model_id="openrouter/free",
                    tokens_out=310,
                    raw_metadata={"finish_reason": "stop", "truncated": False},
                )
            if "repair attempt" in p.lower():
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\nfrom app.config import Settings\nfrom app.routes.notes import router\n"
                        "app = FastAPI()\napp.include_router(router)\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id="gemini-2.5-pro",
                    tokens_out=220,
                    raw_metadata={"finish_reason": "STOP", "truncated": False},
                )
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# Notes\n```\n=== END FILE ===\n",
                provider="gemini",
                model_id="gemini-3.1-flash-lite",
                tokens_out=50,
            )

    restore_providers.register(MultiModelProvider("gemini", configured=True))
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

    subtasks = db_session.query(Task).filter(Task.parent_task_id == res.goal_task_id).all()
    by_key = {(t.context_json or {}).get("key"): t for t in subtasks}
    pack_cp = by_key["save_verify_project"].checkpoint_json
    batch_map = {r["batch_key"]: r for r in pack_cp["batch_provenance"]}
    file_prov = pack_cp["file_provenance"]

    # Every batch provenance entry has all 9 required fields and no prompt/secret leakage
    for rec in pack_cp["batch_provenance"]:
        assert set(rec.keys()) == _EXPECTED_PROV_KEYS
        raw_txt = json.dumps(rec).lower()
        assert "api_key" not in raw_txt
        assert "secret" not in raw_txt
        assert "stage:" not in raw_txt

    # Initial truncated batch, continuation, services, routes, and repair are all preserved
    assert batch_map["backend_core"]["provider"] == "openrouter"
    assert batch_map["backend_core"]["truncated"] is True
    assert batch_map["backend_core:cont1"]["provider"] == "gemini"
    assert batch_map["backend_core:cont1"]["model_id"] == "gemini-2.5-pro"
    assert batch_map["backend_services"]["provider"] == "cohere"
    assert batch_map["backend_services"]["model_id"] == "command-a-03-2025"
    assert batch_map["backend_entry"]["provider"] == "openrouter"
    assert batch_map["backend_entry"]["model_id"] == "openrouter/free"
    assert batch_map["repair:1"]["provider"] == "gemini"
    assert batch_map["repair:1"]["model_id"] == "gemini-2.5-pro"

    # File-level provenance links untouched files to original models and repaired file to repair model
    assert file_prov["backend/requirements.txt"]["provider"] == "openrouter"
    assert file_prov["backend/requirements.txt"]["batch_key"] == "backend_core"
    assert file_prov["backend/app/config.py"]["model_id"] == "gemini-2.5-pro"
    assert file_prov["backend/app/config.py"]["batch_key"] == "backend_core:cont1"
    assert file_prov["backend/app/services/note_service.py"]["provider"] == "cohere"
    assert file_prov["backend/app/routes/notes.py"]["model_id"] == "openrouter/free"
    assert file_prov["backend/app/main.py"]["batch_key"] == "repair:1"
    assert file_prov["backend/app/main.py"]["model_id"] == "gemini-2.5-pro"


@pytest.mark.asyncio
async def test_resume_preserves_provenance_from_previous_checkpoints(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="prov_res@example.com", full_name="ProvRes", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(
        user_id=user.id,
        title="Goal: Create a FastAPI API for notes",
        description="Create a FastAPI API for notes",
        task_type="reasoning",
        status="failed",
        checkpoint_json={
            "blueprint": _BP,
            "batch_provenance": [
                _make_batch_provenance_record(
                    batch_key="backend_core",
                    provider="openrouter",
                    model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
                    tokens_out=500,
                    output_chars=1800,
                    finish_reason="STOP",
                    truncated=False,
                    files_received=2,
                    files_expected=2,
                )
            ],
            "file_provenance": {
                "backend/requirements.txt": {
                    "batch_key": "backend_core",
                    "provider": "openrouter",
                    "model_id": "nvidia/nemotron-3-ultra-550b-a55b:free",
                    "task_id": "sub-be",
                    "version": 1,
                }
            },
        },
    )
    db_session.add(parent)
    db_session.commit()

    sub_be = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Build backend",
        description="Build FastAPI backend",
        task_type="code",
        status="completed",
        context_json={"key": "build_backend"},
        result_text=(
            "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/services/note_service.py ===\n```python\nclass NoteService:\n    def list_all(self): return []\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/routes/notes.py ===\n```python\nfrom fastapi import APIRouter\nrouter = APIRouter(prefix='/api/notes')\n```\n=== END FILE ===\n"
            "=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\nfrom app.config import Settings\nfrom app.routes.notes import router\napp = FastAPI()\napp.include_router(router)\n```\n=== END FILE ===\n"
        ),
        checkpoint_json={
            "blueprint": _BP,
            "file_provenance": {
                "backend/app/services/note_service.py": {
                    "batch_key": "backend_services",
                    "provider": "cohere",
                    "model_id": "command-a-03-2025",
                    "task_id": "sub-be",
                    "version": 1,
                }
            },
        },
    )
    sub_pack = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Save and verify",
        description="Save and verify",
        task_type="tool",
        status="failed",
        dependencies=[],
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
    )
    db_session.add_all([sub_be, sub_pack])
    db_session.commit()
    sub_pack.dependencies = [sub_be.id]
    db_session.commit()

    restore_providers.register(MockAIProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "completed_unverified", res.summary

    db_session.refresh(sub_pack)
    cp = sub_pack.checkpoint_json
    assert any(r["batch_key"] == "backend_core" and r["provider"] == "openrouter" for r in cp["batch_provenance"])
    assert cp["file_provenance"]["backend/requirements.txt"]["provider"] == "openrouter"
    assert cp["file_provenance"]["backend/app/services/note_service.py"]["provider"] == "cohere"
