"""Stage 5.3: Full-Lifecycle Concurrency Protection and Safe Repair Staging tests.

Covers:
1. Concurrent execution rejection for same lifecycle ID (`LifecycleConcurrencyError`).
2. Independent lifecycles execute separately without blocking each other.
3. Guard reliably released after success, exception, and cancellation.
4. Concurrent resume_goal() calls rejected for the same goal task.
5. SafeFileStaging rejects protected secret files (`.env`, `.key`, `.pem`, `id_rsa`,
   `credentials.json`, `secrets.json`, `ascen_engine.db`), absolute paths, traversal,
   duplicate normalized paths, and symlink escapes.
6. Atomic batch rejection prevents partial modifications and rollback restores exact snapshot.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.project_lifecycle import (
    LifecycleConcurrencyError,
    ProjectLifecycleOrchestrator,
)
from app.agent.task_failover import SafeFileStaging
from app.database.models import Task, User
from app.router.omni_router import OmniRouter
from tests.conftest import MockAIProvider


def test_concurrency_guard_blocks_same_allows_independent_and_releases_on_error() -> None:
    lc_a1 = ProjectLifecycleOrchestrator(lifecycle_id="lc_same", goal="a")
    lc_a2 = ProjectLifecycleOrchestrator(lifecycle_id="lc_same", goal="a")
    lc_b = ProjectLifecycleOrchestrator(lifecycle_id="lc_other", goal="b")

    lc_a1.acquire_execution_guard()
    # Independent task executes cleanly while lc_a1 holds its guard
    lc_b.acquire_execution_guard()
    lc_b.release_execution_guard()

    # Duplicate execution on same lifecycle ID rejected immediately
    with pytest.raises(LifecycleConcurrencyError):
        lc_a2.acquire_execution_guard()

    # Released reliably after cancellation / exception
    try:
        lc_a1.cancel("cancelled")
        raise RuntimeError("boom")
    except RuntimeError:
        pass
    finally:
        lc_a1.release_execution_guard()

    # Now lc_a2 can acquire cleanly
    lc_a2.acquire_execution_guard()
    lc_a2.release_execution_guard()


@pytest.mark.asyncio
async def test_resume_goal_rejects_concurrent_execution_for_same_task(
    db_session, restore_providers
) -> None:
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    user = User(email="s53@example.com", full_name="S53", password_hash="x")
    db_session.add(user)
    db_session.commit()
    parent = Task(
        user_id=user.id,
        title="p",
        description="desc",
        task_type="autonomous_goal",
        status="running",
        checkpoint_json={},
    )
    db_session.add(parent)
    db_session.commit()
    sub = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="s",
        description="s",
        task_type="code",
        status="failed",
        context_json={"key": "build_project"},
        checkpoint_json={},
    )
    db_session.add(sub)
    db_session.commit()

    # Hold the guard as if another run_goal/resume_goal is currently executing this task
    holder = ProjectLifecycleOrchestrator(lifecycle_id=f"lc_{parent.id}", goal="desc")
    holder.acquire_execution_guard()
    try:
        engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
        with pytest.raises(LifecycleConcurrencyError):
            await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    finally:
        holder.release_execution_guard()


def test_safe_repair_staging_rejects_protected_secret_files_and_symlinks(tmp_path: Path) -> None:
    staging = SafeFileStaging()
    staging.stage_and_merge(task_id="base", candidate_files={"app/main.py": "orig\n"})
    orig_files = dict(staging.files)

    for bad_path in (
        ".env",
        ".env.production",
        "../outside.py",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "keys/private.pem",
        "certs/server.key",
        "ssh/id_rsa",
        "config/credentials.json",
        "config/secrets.json",
        "backend/data/ascen_engine.db",
    ):
        res = staging.apply_atomic_repair_batch(
            task_id="rep",
            candidate_files={"app/main.py": "mutated\n", bad_path: "bad\n"},
            workspace_root=tmp_path,
        )
        assert res["applied"] is False, f"expected rejection for {bad_path}"
        assert bad_path in res["rejected"]
        # Atomic guarantee: zero partial modification
        assert staging.files == orig_files

    # Duplicate normalized paths rejected atomically
    res_dup = staging.apply_atomic_repair_batch(
        task_id="rep",
        candidate_files={"app/main.py": "a\n", "app\\main.py": "b\n"},
        workspace_root=tmp_path,
    )
    assert res_dup["applied"] is False
    assert staging.files == orig_files

    # .env.example remains explicitly allowed
    res_tmpl = staging.apply_atomic_repair_batch(
        task_id="rep",
        candidate_files={".env.example": "PORT=8000\n"},
        workspace_root=tmp_path,
    )
    assert res_tmpl["applied"] is True
    staging.restore(res_tmpl["snapshot"])
    assert staging.files == orig_files

    # Symlink escape check when OS permits symlinks
    outside = tmp_path.parent / f"{tmp_path.name}_sym_target.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "escape.py"
    try:
        os.symlink(str(outside), str(link))
        res_sym = staging.apply_atomic_repair_batch(
            task_id="rep",
            candidate_files={"app/main.py": "mut\n", "escape.py": "pwnd\n"},
            workspace_root=tmp_path,
        )
        assert res_sym["applied"] is False
        assert "symlink" in res_sym["rejected"]["escape.py"]
        assert staging.files == orig_files
    except (OSError, NotImplementedError):
        pass
    finally:
        if link.is_symlink():
            link.unlink()
        if outside.exists():
            outside.unlink()
