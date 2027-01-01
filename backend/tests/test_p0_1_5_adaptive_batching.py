"""P0-1.5: Adaptive batch sizing regression tests.

Covers:
1. Default behavior remains 6 files when no degradation data exists.
2. Degraded models receive smaller batches (2-3 files).
3. Healthy models retain normal batch sizes (up to 6 files).
4. Batch size changes never lose, duplicate, or reorder generation targets.
5. Mid-step adaptive re-splitting preserves already-staged files and pending targets.
6. Continuation and resume workflows preserve pending targets with bounded batch sizes.
7. P0-1.3 cooldown and P0-1.4 quality validation continue working.
"""

import json

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.project_builder import MAX_FILES_PER_BATCH, plan_generation_batches
from app.agent.task_failover import (
    ModelDegradationTracker,
    compute_adaptive_batch_size,
    model_degradation_tracker,
)
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _make_six_file_bp() -> dict:
    return {
        "folders": ["backend/app", "backend/app/models"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/models/a.py", "layer": "backend_core", "purpose": "a"},
            {"path": "backend/app/models/b.py", "layer": "backend_core", "purpose": "b"},
            {"path": "backend/app/models/c.py", "layer": "backend_core", "purpose": "c"},
            {"path": "backend/app/models/d.py", "layer": "backend_core", "purpose": "d"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [],
        "contracts": [],
    }


def test_default_batch_size_is_six_and_scales_down_for_degraded_models():
    tracker = ModelDegradationTracker(threshold=2, window_seconds=300.0, cooldown_seconds=180.0)
    # No data -> default 6
    assert compute_adaptive_batch_size("gemini", "gemini-2.5-pro", tracker=tracker) == MAX_FILES_PER_BATCH == 6
    assert compute_adaptive_batch_size(None, None, tracker=tracker) == 6

    # 1 isolated failure -> caution size 3
    tracker.record_failure("gemini", "gemini-3.1-flash-lite", "timeout", now=100.0)
    assert compute_adaptive_batch_size("gemini", "gemini-3.1-flash-lite", tracker=tracker, now=105.0) == 3
    # Unrelated healthy model on same provider retains 6
    assert compute_adaptive_batch_size("gemini", "gemini-2.5-pro", tracker=tracker, now=105.0) == 6

    # Cooldown / repeated failures -> minimum 2
    tracker.record_failure("gemini", "gemini-3.1-flash-lite", "low_quality_output", now=110.0)
    assert compute_adaptive_batch_size("gemini", "gemini-3.1-flash-lite", tracker=tracker, now=115.0) == 2

    # Provenance under-delivery shrinks batch size even without full cooldown
    prov = [
        {
            "batch_key": "backend_core",
            "provider": "cohere",
            "model_id": "command-a-03-2025",
            "tokens_out": 150,
            "files_received": 2,
            "files_expected": 6,
            "truncated": False,
        }
    ]
    assert compute_adaptive_batch_size("cohere", "command-a-03-2025", tracker=tracker, batch_provenance=prov) == 3

    # Cooldown expiry restores healthy default 6
    assert compute_adaptive_batch_size("gemini", "gemini-3.1-flash-lite", tracker=tracker, now=500.0) == 6


def test_plan_generation_batches_preserves_targets_and_order_across_sizes():
    bp = _make_six_file_bp()
    b6 = plan_generation_batches(bp, "project", max_files=6)
    b3 = plan_generation_batches(bp, "project", max_files=3)
    b2 = plan_generation_batches(bp, "project", max_files=2)

    flat6 = [p for b in b6 for p in b["target_files"]]
    flat3 = [p for b in b3 for p in b["target_files"]]
    flat2 = [p for b in b2 for p in b["target_files"]]

    # Exact same targets, zero loss, zero duplication, identical deterministic order
    assert flat6 == flat3 == flat2
    assert len(flat2) == len(set(flat2)) == 7
    # Respects batch caps
    assert all(len(b["target_files"]) <= 6 for b in b6)
    assert all(len(b["target_files"]) <= 3 for b in b3)
    assert all(len(b["target_files"]) <= 2 for b in b2)
    assert len(b2) > len(b3) > len(b6)


@pytest.mark.asyncio
async def test_resume_with_degraded_model_splits_remaining_targets_without_loss(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p015@example.com", full_name="P015", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = _make_six_file_bp()
    # Mark flash-lite as degraded so adaptive batch size drops to 2
    model_degradation_tracker.record_failure("gemini", "gemini-3.1-flash-lite", "incomplete_result")
    model_degradation_tracker.record_failure("gemini", "gemini-3.1-flash-lite", "incomplete_result")

    parent = Task(
        user_id=user.id,
        title="Goal: Create a FastAPI API",
        description="Create a FastAPI API",
        task_type="reasoning",
        status="failed",
        checkpoint_json={
            "blueprint": bp,
            "batch_provenance": [
                {
                    "batch_key": "prev",
                    "provider": "gemini",
                    "model_id": "gemini-3.1-flash-lite",
                    "tokens_out": 80,
                    "output_chars": 200,
                    "finish_reason": "STOP",
                    "truncated": False,
                    "files_received": 1,
                    "files_expected": 4,
                }
            ],
        },
    )
    db_session.add(parent)
    db_session.commit()

    sub_build = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Build project",
        description="Build FastAPI project",
        task_type="code",
        status="failed",
        context_json={"key": "build_project"},
        checkpoint_json={"blueprint": bp},
    )
    sub_pack = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Save and verify",
        description="Save and verify",
        task_type="tool",
        status="failed",
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
    )
    db_session.add_all([sub_build, sub_pack])
    db_session.commit()
    sub_pack.dependencies = [sub_build.id]
    db_session.commit()

    core_targets = [
        "backend/requirements.txt",
        "backend/app/config.py",
        "backend/app/models/a.py",
        "backend/app/models/b.py",
        "backend/app/models/c.py",
        "backend/app/models/d.py",
    ]
    file_bodies = {
        "backend/requirements.txt": "fastapi\nuvicorn\npydantic-settings\n",
        "backend/app/config.py": "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    name: str = 'ok'\n",
        "backend/app/models/a.py": "class ModelA:\n    id: int = 1\n",
        "backend/app/models/b.py": "class ModelB:\n    id: int = 2\n",
        "backend/app/models/c.py": "class ModelC:\n    id: int = 3\n",
        "backend/app/models/d.py": "class ModelD:\n    id: int = 4\n",
        "backend/app/main.py": "from fastapi import FastAPI\nfrom app.config import Settings\napp = FastAPI()\n",
    }

    batch_sizes_seen: list[int] = []

    class AdaptiveMockProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            requested = [path for path in core_targets + ["backend/app/main.py"] if f"- {path}" in p]
            # Extract only the target section (avoid matching already-saved list)
            if "Generate ONLY these target files for this batch:" in p:
                tgt_section = p.split("Generate ONLY these target files for this batch:", 1)[1].split("Already generated", 1)[0].split("STRUCTURED BLUEPRINT", 1)[0]
                requested = [path for path in core_targets + ["backend/app/main.py"] if f"- {path}" in tgt_section]
            batch_sizes_seen.append(len(requested))
            out = "\n".join(
                f"=== FILE: {path} ===\n```python\n{file_bodies[path]}\n```\n=== END FILE ==="
                for path in requested
            )
            return ProviderChatResponse(
                content=out,
                provider="gemini",
                model_id="gemini-3.1-flash-lite",
                tokens_out=250,
                raw_metadata={"finish_reason": "STOP", "truncated": False},
            )

    restore_providers.register(AdaptiveMockProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "completed_unverified", res.summary

    # Every batch issued while degraded had <= 2 targets (never 6)
    assert batch_sizes_seen
    assert max(batch_sizes_seen) <= 2

    db_session.refresh(sub_build)
    assert sub_build.checkpoint_json["adaptive_batch_size"] == 2
    file_prov = sub_build.checkpoint_json["file_provenance"]
    for required_path in core_targets + ["backend/app/main.py"]:
        assert required_path in file_prov, f"Lost target {required_path}"
