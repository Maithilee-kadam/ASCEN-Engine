"""Generator Phase 8 tests: Automatic isolated temporary workspace mounting & cleanup."""

import asyncio
from pathlib import Path

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.task_failover import SafeFileStaging
from app.core.config import get_settings
from app.core.exceptions import TaskCancelledError
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import STATUS_FAILED, STATUS_NOT_EXECUTED, STATUS_PASSED, universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


def _make_parent_and_verify_tasks(db_session, user_id: str):
    parent = Task(
        user_id=user_id,
        title="Goal: FastAPI app",
        description="Create a FastAPI app",
        task_type="autonomous_goal",
        status="running",
    )
    db_session.add(parent)
    db_session.commit()
    sub = Task(
        user_id=user_id,
        parent_task_id=parent.id,
        title="Save, verify, and package project ZIP",
        description="Verify project",
        task_type="tool",
        status="running",
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
    )
    db_session.add(sub)
    db_session.commit()
    return parent, sub


@pytest.mark.asyncio
async def test_verify_repair_and_package_mounts_workspace_runs_docker_and_cleans_up(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    mock_runner = MockDockerRunner(available=True)
    monkeypatch.setattr(universal_verifier, "runner", mock_runner)

    seen_dirs: list[Path] = []
    seen_files_snapshot: list[dict[str, str]] = []
    seen_allow_network: list[bool] = []
    orig_verify = universal_verifier.verify

    async def spy_verify(**kwargs):
        ws = kwargs.get("workspace_dir")
        assert ws is not None and isinstance(ws, Path) and ws.exists()
        seen_dirs.append(ws)
        seen_allow_network.append(kwargs.get("allow_network"))
        snap = {
            p.relative_to(ws).as_posix(): p.read_text(encoding="utf-8")
            for p in ws.rglob("*")
            if p.is_file()
        }
        seen_files_snapshot.append(snap)
        return await orig_verify(**kwargs)

    monkeypatch.setattr(universal_verifier, "verify", spy_verify)

    user = User(email="gp8ok@example.com", full_name="GP8 OK", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent, sub = _make_parent_and_verify_tasks(db_session, user.id)

    staging = SafeFileStaging()
    staging.stage_and_merge(
        task_id="t1",
        candidate_files={
            "backend/requirements.txt": "fastapi\n",
            "backend/app/__init__.py": "# pkg\n",
            "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        },
    )

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    _summary, _meta, report, _zip_rec, _art, blockers = await engine._verify_repair_and_package(
        db_session,
        db_lock=asyncio.Lock(),
        user_id=user.id,
        task_obj=sub,
        parent_task=parent,
        cleaned_goal="Create a FastAPI app",
        stack={"slug": "gp8-api"},
        staging=staging,
        dep_context={},
        blueprint={},
        plan_snapshot=[],
        completed_keys=[],
    )

    assert blockers == []
    assert len(seen_dirs) == 1
    assert seen_allow_network == [False]  # Security invariant preserved
    assert seen_dirs[0].parent == (tmp_path / "storage" / user.id / "sandbox_tmp").resolve()
    assert set(seen_files_snapshot[0].keys()) == {
        "backend/requirements.txt",
        "backend/app/__init__.py",
        "backend/app/main.py",
    }
    # Docker stdlib build (compileall with PYTHONPYCACHEPREFIX=/tmp/pycache) ran & passed;
    # runtime is honestly gated as NOT EXECUTED because allow_network=False skipped dependencies!
    assert report["stages"]["build"] == STATUS_PASSED
    assert report["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert report["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert report["runtime_verified"] is False
    assert report["fully_verified"] is False
    assert report["overall_status"] == "BUILD VERIFIED"
    assert report["verification_status"] == "BUILD_VERIFIED"
    assert report["fully_verified"] is False
    assert len(mock_runner.commands) == 1
    assert "PYTHONPYCACHEPREFIX=/tmp/pycache" in " ".join(mock_runner.commands[0])
    # Temporary workspace directory MUST be cleaned up after success
    assert not seen_dirs[0].exists()


@pytest.mark.asyncio
async def test_initial_and_post_repair_reverification_both_mount_isolated_workspaces(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    mock_runner = MockDockerRunner(available=True)
    monkeypatch.setattr(universal_verifier, "runner", mock_runner)

    seen_dirs: list[Path] = []
    orig_verify = universal_verifier.verify

    async def spy_verify(**kwargs):
        ws = kwargs.get("workspace_dir")
        assert ws is not None and ws.exists()
        seen_dirs.append(ws)
        return await orig_verify(**kwargs)

    monkeypatch.setattr(universal_verifier, "verify", spy_verify)

    class FixMainProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/requirements.txt ===\n```txt\nfastapi\n```\n=== END FILE ===\n"
                    "=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(FixMainProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    user = User(email="gp8rep@example.com", full_name="GP8 Rep", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent, sub = _make_parent_and_verify_tasks(db_session, user.id)

    staging = SafeFileStaging()
    # Initially broken: missing requirements.txt and syntax error in main.py
    staging.stage_and_merge(
        task_id="t1",
        candidate_files={"backend/app/main.py": "from fastapi import FastAPI\ndef broken(:\n"},
    )

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    _s, _m, report, _z, _a, blockers = await engine._verify_repair_and_package(
        db_session,
        db_lock=asyncio.Lock(),
        user_id=user.id,
        task_obj=sub,
        parent_task=parent,
        cleaned_goal="Create a FastAPI app",
        stack={"slug": "gp8-rep"},
        staging=staging,
        dep_context={},
        blueprint={},
        plan_snapshot=[],
        completed_keys=[],
    )

    assert blockers == []
    assert len(seen_dirs) == 2
    assert seen_dirs[0] != seen_dirs[1]  # Isolated per verification run
    assert all(not d.exists() for d in seen_dirs)  # Both cleaned up
    assert report["stages"]["build"] == STATUS_PASSED
    assert report["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert report["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert report["runtime_verified"] is False
    assert report["fully_verified"] is False
    assert report["overall_status"] == "BUILD VERIFIED"
    assert report["verification_status"] == "BUILD_VERIFIED"


@pytest.mark.asyncio
async def test_temp_workspace_cleaned_up_on_exception_and_cancellation(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=True))
    engine = AutonomousAgentEngine()

    created_dirs: list[Path] = []

    async def boom_verify(**kwargs):
        created_dirs.append(kwargs["workspace_dir"])
        raise RuntimeError("boom during docker check")

    monkeypatch.setattr(universal_verifier, "verify", boom_verify)
    with pytest.raises(RuntimeError, match="boom"):
        await engine._verify_with_temp_workspace(
            user_id="u-exc",
            files={"app.py": "print(1)\n"},
            project_name="exc-proj",
        )
    assert len(created_dirs) == 1 and not created_dirs[0].exists()

    async def cancel_verify(**kwargs):
        created_dirs.append(kwargs["workspace_dir"])
        raise TaskCancelledError("cancelled")

    monkeypatch.setattr(universal_verifier, "verify", cancel_verify)
    with pytest.raises(TaskCancelledError):
        await engine._verify_with_temp_workspace(
            user_id="u-cancel",
            files={"app.py": "print(1)\n"},
            project_name="cancel-proj",
        )
    assert len(created_dirs) == 2 and not created_dirs[1].exists()


@pytest.mark.asyncio
async def test_docker_unavailable_preserves_partial_verification_and_blocks_incomplete(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))
    engine = AutonomousAgentEngine()

    seen_ws = []
    orig_verify = universal_verifier.verify

    async def spy_verify(**kwargs):
        seen_ws.append(kwargs.get("workspace_dir"))
        return await orig_verify(**kwargs)

    monkeypatch.setattr(universal_verifier, "verify", spy_verify)

    # Valid static project without Docker -> PARTIALLY VERIFIED, fully_verified=False
    ok_rep = await engine._verify_with_temp_workspace(
        user_id="u-nodocker",
        files={
            "backend/requirements.txt": "fastapi\n",
            "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        },
        project_name="no-docker-ok",
    )
    assert seen_ws[-1] is None
    assert ok_rep["overall_status"] == "PARTIALLY VERIFIED"
    assert ok_rep["runtime_verified"] is False
    assert ok_rep["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert ok_rep["not_executed_reasons"]
    # Ensure sandbox_tmp wasn't even created unnecessarily
    assert not (tmp_path / "storage" / "u-nodocker" / "sandbox_tmp").exists()

    # Incomplete project without Docker -> STILL FAILED (static checks not weakened)
    bad_rep = await engine._verify_with_temp_workspace(
        user_id="u-nodocker",
        files={"backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n"},
        project_name="no-docker-bad",
    )
    assert bad_rep["overall_status"] == "FAILED"
    assert bad_rep["stages"]["static"] == STATUS_FAILED
    assert "python_dependencies" in bad_rep["completeness_summary"]["missing_dependencies"]
