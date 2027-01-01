"""P2-2: Deduplication & Reporting Reliability regression tests (M1, M3, M4, L1).

Covers:
1. M1: Canonical resolve_relative_js_module() handles all extensions, ./, ../, and /index.* resolution.
2. M3: _merge_preserved_checkpoint() preserves every existing key; failover records failure telemetry
       once per attempt and preserves cooldown behavior across failure categories.
3. M4: sanitize_batch_provenance() and sanitize_degradation_avoided() strip unsafe/secret keys,
       respect bounds, deduplicate, and preserve schemas.
4. L1: render_verification_report_markdown() renders ## Repair Summary for both repaired and
       unrepaired projects (and safe defaults) without leaking secrets, prompts, or response bodies.
"""

import pytest

from app.agent.project_builder import resolve_relative_js_module
from app.agent.task_failover import (
    SafeFileStaging,
    TaskFailoverEngine,
    _merge_preserved_checkpoint,
    model_degradation_tracker,
    sanitize_batch_provenance,
    sanitize_degradation_avoided,
)
from app.core.exceptions import ProviderRateLimitError, ProviderTimeoutError
from app.database.models import ModelConfiguration, Task, UsageRecord, User
from app.router.omni_router import OmniRouter, get_active_cooldown
from app.sandbox.universal_verifier import (
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_UNCOMPILED,
    render_verification_report_markdown,
)
from tests.conftest import MockAIProvider


# --- M1: Canonical JS relative import resolver ---
@pytest.mark.parametrize(
    "source,spec,expected",
    [
        ("frontend/src/App.jsx", "./utils/math", "frontend/src/utils/math.js"),
        ("frontend/src/App.jsx", "./components/Card", "frontend/src/components/Card.jsx"),
        ("frontend/src/pages/Home.tsx", "../types/user", "frontend/src/types/user.ts"),
        ("frontend/src/pages/Home.tsx", "../components/Modal", "frontend/src/components/Modal.tsx"),
        ("frontend/src/App.jsx", "./lib/helper", "frontend/src/lib/helper.mjs"),
        ("frontend/src/main.jsx", "./styles/global.css", "frontend/src/styles/global.css"),
        ("frontend/src/App.jsx", "./config/app.json", "frontend/src/config/app.json"),
        ("frontend/src/pages/nested/View.jsx", "../../components/Nav", "frontend/src/components/Nav/index.jsx"),
        ("frontend/src/pages/Home.tsx", "../ui", "frontend/src/ui/index.tsx"),
        ("frontend/src/App.jsx", "./missing/file", None),
    ],
)
def test_m1_canonical_js_relative_module_resolver(source, spec, expected):
    all_files = {
        "frontend/src/utils/math.js",
        "frontend/src/components/Card.jsx",
        "frontend/src/types/user.ts",
        "frontend/src/components/Modal.tsx",
        "frontend/src/lib/helper.mjs",
        "frontend/src/styles/global.css",
        "frontend/src/config/app.json",
        "frontend/src/components/Nav/index.jsx",
        "frontend/src/ui/index.tsx",
    }
    assert resolve_relative_js_module(source, spec, all_files) == expected

    # Configurable extensions subset excludes .mjs when omitted
    if spec == "./lib/helper":
        assert (
            resolve_relative_js_module(
                source, spec, all_files, extensions=(".js", ".jsx")
            )
            is None
        )


# --- M3: Checkpoint merge & single failure telemetry per attempt ---
def test_m3_merge_preserved_checkpoint_keeps_all_keys():
    target = {"attempt": 2, "task_id": "t1"}
    preserved = {
        "batch_provenance": [{"batch_key": "b1"}],
        "file_provenance": {"a.py": {"provider": "gemini"}},
        "batch_quality_issues": [{"reason": "stub"}],
        "completed_batches": ["b1"],
        "ignored_none": None,
    }
    merged = _merge_preserved_checkpoint(target, preserved)
    assert merged["attempt"] == 2
    assert merged["batch_provenance"] == [{"batch_key": "b1"}]
    assert merged["file_provenance"] == {"a.py": {"provider": "gemini"}}
    assert merged["batch_quality_issues"] == [{"reason": "stub"}]
    assert merged["completed_batches"] == ["b1"]
    assert "ignored_none" not in merged


@pytest.mark.asyncio
async def test_m3_failure_telemetry_recorded_once_and_preserves_cooldown(db_session, restore_providers):
    user = User(email="p22_m3@example.com", full_name="M3", password_hash="x")
    db_session.add(user)
    db_session.commit()
    db_session.query(ModelConfiguration).filter(ModelConfiguration.capability.in_(("code", "chat"))).delete()
    db_session.add_all([
        ModelConfiguration(provider="openrouter", model_id="m-rl", capability="code", priority=1, daily_limit=100, is_enabled=True, tier="free"),
        ModelConfiguration(provider="gemini", model_id="m-to", capability="code", priority=2, daily_limit=100, is_enabled=True, tier="free"),
    ])
    db_session.commit()

    rl_prov = MockAIProvider(
        "openrouter",
        configured=True,
        error=ProviderRateLimitError(internal_detail="429", is_daily_quota=False, reset_after_seconds=120.0),
    )
    to_prov = MockAIProvider(
        "gemini",
        configured=True,
        error=ProviderTimeoutError(internal_detail="timed out"),
    )
    restore_providers.register(rl_prov)
    restore_providers.register(to_prov)
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    task = Task(user_id=user.id, title="T", description="D", task_type="code", status="running", context_json={"key": "build"})
    db_session.add(task)
    db_session.commit()

    engine = TaskFailoverEngine(router=OmniRouter(registry=restore_providers))
    with pytest.raises(Exception):
        await engine.execute_step_with_failover(
            db=db_session,
            task_obj=task,
            parent_task=None,
            user_id=user.id,
            capability="code",
            system_prompt="sys",
            user_prompt="gen",
            original_request="gen",
            plan_steps=[],
            completed_subtasks=[],
            remaining_work=[],
            staging=SafeFileStaging(),
        )

    rows = db_session.query(UsageRecord).filter(UsageRecord.task_id == task.id, UsageRecord.success.is_(False)).all()
    assert len(rows) == 2  # Exactly one failure record per attempted model!
    assert {r.provider for r in rows} == {"openrouter", "gemini"}
    assert get_active_cooldown("openrouter", "m-rl") is not None
    assert model_degradation_tracker.get_status("gemini", "m-to")["recent_failure_count"] == 1


# --- M4: Provenance sanitization ---
def test_m4_provenance_sanitization_strips_secrets_and_bounds():
    raw_batch = [
        {
            "batch_key": f"batch_{i}",
            "provider": "gemini" if i % 2 else "",
            "model_id": "gemini-2.5-pro",
            "tokens_out": 100 if i % 2 else -5,
            "output_chars": 400,
            "finish_reason": "STOP",
            "truncated": False,
            "files_received": 1,
            "files_expected": 1,
            "api_key": "SECRET_KEY",
            "prompt": "SECRET_PROMPT",
            "response_body": "SECRET_BODY",
        }
        for i in range(50)
    ]
    clean = sanitize_batch_provenance(raw_batch, max_entries=10)
    assert len(clean) == 10
    expected_keys = {
        "batch_key", "provider", "model_id", "tokens_out", "output_chars",
        "finish_reason", "truncated", "files_received", "files_expected",
    }
    for rec in clean:
        assert set(rec.keys()) == expected_keys
        assert "SECRET" not in str(rec)
    assert any(r["provider"] == "unknown" for r in clean)
    assert all(r["tokens_out"] >= 0 for r in clean)

    raw_deg = [
        {"provider": "gemini", "model_id": "m1", "reason": "timeout", "remaining_seconds": 120.45, "api_key": "SECRET"},
        {"provider": "gemini", "model_id": "m1", "reason": "timeout", "remaining_seconds": 100.0},  # duplicate
        {"provider": "", "model_id": None, "reason": "", "remaining_seconds": -9},
    ]
    clean_deg = sanitize_degradation_avoided(raw_deg, max_entries=5)
    assert len(clean_deg) == 2
    assert set(clean_deg[0].keys()) == {"provider", "model_id", "reason", "remaining_seconds"}
    assert clean_deg[1]["provider"] == "unknown"
    assert clean_deg[1]["remaining_seconds"] == 0.0
    assert "SECRET" not in str(clean_deg)


# --- L1: VERIFICATION_REPORT.md includes ## Repair Summary ---
def test_l1_verification_report_renders_repair_summary_cleanly():
    base = {
        "project_name": "demo",
        "profile": {"architecture": "backend", "languages": ["python"], "frontend_frameworks": [], "backend_frameworks": ["fastapi"]},
        "total_files": 2,
        "overall_status": "PARTIALLY VERIFIED",
        "verification_status": VERIFICATION_UNCOMPILED,
        "label": "Static passed",
        "stages": {"generated": STATUS_PASSED, "static": STATUS_PASSED, "build": STATUS_NOT_EXECUTED},
        "checks": [{"name": "ok", "passed": True, "status": STATUS_PASSED, "required": True, "detail": "ok"}],
        "failed_checks": [],
        "completion_blockers": [],
    }
    # Repaired case
    md_rep = render_verification_report_markdown({
        **base,
        "repair_summary": {
            "repaired": True,
            "attempts": 2,
            "stop_reason": "repeated_failure_fingerprint",
            "quality_issue_count": 1,
            "prompt": "SECRET_PROMPT",
            "api_key": "SECRET_KEY",
        },
    })
    assert "## Repair Summary" in md_rep
    assert "**Repaired:** yes" in md_rep
    assert "**Repair Attempts:** 2" in md_rep
    assert "**Stop Reason:** repeated_failure_fingerprint" in md_rep
    assert "**Batch Quality Issues:** 1" in md_rep
    assert "SECRET_PROMPT" not in md_rep
    assert "SECRET_KEY" not in md_rep

    # Unrepaired case with safe defaults
    md_unrep = render_verification_report_markdown({**base, "repair_summary": {"repaired": False}})
    assert "## Repair Summary" in md_unrep
    assert "**Repaired:** no" in md_unrep
    assert "**Repair Attempts:** 0" in md_unrep
    assert "**Stop Reason:** none" in md_unrep
    assert "**Batch Quality Issues:** 0" in md_unrep
