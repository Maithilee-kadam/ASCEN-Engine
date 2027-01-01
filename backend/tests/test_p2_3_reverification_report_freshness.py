"""P2-3 regression tests: Re-Verification Report Freshness (Audit Finding M5)."""

from __future__ import annotations

import hashlib
import io
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.autonomous import AutonomousAgentEngine, _build_parent_checkpoint
from app.agent.project_builder import save_project_bundle
from app.core.config import get_settings
from app.database.models import FileRecord, Task, User
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import (
    VERIFICATION_FAILED,
    VERIFICATION_FULLY_VERIFIED,
    VERIFICATION_NEEDS_REVIEW,
    VERIFICATION_UNCOMPILED,
    render_verification_report_markdown,
)
from app.security.file_validation import resolve_user_storage_path


def _fake_report(
    overall: str,
    v_status: str,
    *,
    passed: bool,
    label: str = "Demo report",
    generated_at: str | None = None,
) -> dict:
    rep = {
        "project_name": "demo",
        "overall_status": overall,
        "verification_status": v_status,
        "passed": passed,
        "label": label,
        "total_files": 1,
        "profile": {
            "architecture": "backend",
            "languages": ["python"],
            "frontend_frameworks": [],
            "backend_frameworks": ["fastapi"],
        },
        "stages": {
            "generated": "PASSED",
            "static": "PASSED" if passed else "FAILED",
            "dependencies": "NOT APPLICABLE",
            "build": "PASSED" if v_status == VERIFICATION_FULLY_VERIFIED else "NOT EXECUTED",
            "tests": "PASSED" if v_status == VERIFICATION_FULLY_VERIFIED else "NOT EXECUTED",
            "runtime": "NOT APPLICABLE",
        },
        "checks": [
            {
                "name": "syntax_check",
                "status": "PASSED" if passed else "FAILED",
                "passed": passed,
                "required": True,
                "detail": "ok" if passed else "syntax error",
            }
        ],
        "failed_checks": []
        if passed
        else [
            {
                "name": "syntax_check",
                "status": "FAILED",
                "passed": False,
                "required": True,
                "detail": "syntax error",
            }
        ],
        "completion_blockers": [] if passed else ["syntax_check failed"],
        "not_executed_reasons": [],
    }
    if generated_at:
        rep["report_generated_at"] = generated_at
    return rep


def _read_zip_contents(zip_bytes: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        return {name: zf.read(name) for name in zf.namelist()}


@pytest.mark.asyncio
async def test_m5_reverification_records_metadata_and_preserves_original_zip(
    db_session, restore_providers, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p23_m5_meta@example.com", full_name="M5", password_hash="x")
    db_session.add(user)
    db_session.commit()

    orig_report = _fake_report(
        "PARTIALLY VERIFIED",
        VERIFICATION_UNCOMPILED,
        passed=True,
        label="Initial uncompiled report",
        generated_at="2026-12-01T10:00:00+00:00",
    )
    orig_report["reverified"] = False
    orig_md = render_verification_report_markdown(orig_report)
    assert "**Report Generated At:** 2026-12-01T10:00:00+00:00" in orig_md
    assert "**Re-verified:** yes" not in orig_md

    zip_rec, bundle_art = save_project_bundle(
        db_session,
        user_id=user.id,
        project_slug="demo-m5",
        files={
            "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            "VERIFICATION_REPORT.md": orig_md,
        },
        verification=orig_report,
    )
    zip_path = resolve_user_storage_path(user.id, zip_rec.stored_name)
    original_zip_bytes = zip_path.read_bytes()
    original_zip_sha = hashlib.sha256(original_zip_bytes).hexdigest()
    original_zip_entries = _read_zip_contents(original_zip_bytes)

    parent = Task(
        user_id=user.id,
        title="Goal: Demo M5",
        description="Create a FastAPI API",
        task_type="reasoning",
        status="completed_unverified",
        progress=100,
        result_data={
            "file_ids": [zip_rec.id],
            "verification": orig_report,
            "verification_status": VERIFICATION_UNCOMPILED,
            "completion_status": "completed_unverified",
            "fully_verified": False,
            "artifacts": [bundle_art],
        },
        checkpoint_json={
            "file_ids": [zip_rec.id],
            "verification": orig_report,
        },
    )
    db_session.add(parent)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))

    # --- 1st re-verification: upgrade to FULLY_VERIFIED ---
    full_rep = _fake_report(
        "FULLY VERIFIED",
        VERIFICATION_FULLY_VERIFIED,
        passed=True,
        label="Docker full verification passed",
    )
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=full_rep)):
        out1 = await engine.verify_goal_bundle(db_session, user_id=user.id, goal_task_id=parent.id)

    db_session.refresh(parent)
    res1 = parent.result_data
    cp1 = parent.checkpoint_json

    assert out1["reverified"] is True
    assert out1["reverified_at"]
    assert out1["report_generated_at"] == out1["reverified_at"]
    assert out1["verification_status"] == VERIFICATION_FULLY_VERIFIED
    assert out1["completion_status"] == "completed"
    assert out1["status"] == "completed"
    assert out1["fully_verified"] is True
    assert VERIFICATION_FULLY_VERIFIED in out1["verification_summary"]

    # Consistent in parent.result_data and checkpoint_json
    assert res1["reverified"] is True
    assert res1["reverified_at"] == out1["reverified_at"]
    assert res1["report_generated_at"] == out1["reverified_at"]
    assert res1["verification_status"] == VERIFICATION_FULLY_VERIFIED
    assert res1["completion_status"] == "completed"
    assert res1["verification_summary"] == out1["verification_summary"]
    assert cp1["reverified"] is True
    assert cp1["reverified_at"] == out1["reverified_at"]
    assert cp1["verification_status"] == VERIFICATION_FULLY_VERIFIED
    assert cp1["completion_status"] == "completed"
    assert cp1["verification_summary"] == out1["verification_summary"]

    # Original report preserved for historical reference
    assert res1["original_verification"]["label"] == "Initial uncompiled report"
    assert res1["original_verification"]["verification_status"] == VERIFICATION_UNCOMPILED
    assert res1["original_verification"]["report_generated_at"] == "2026-12-01T10:00:00+00:00"
    assert cp1["original_verification"]["verification_status"] == VERIFICATION_UNCOMPILED

    # Original ZIP bytes and source files (including original VERIFICATION_REPORT.md) are unchanged
    assert hashlib.sha256(zip_path.read_bytes()).hexdigest() == original_zip_sha
    assert _read_zip_contents(zip_path.read_bytes()) == original_zip_entries

    # Refreshed report artifact has distinct identity and does NOT replace artifacts[0]
    assert res1["artifacts"][0]["type"] == "project_bundle"
    assert res1["artifacts"][0]["file_id"] == zip_rec.id
    assert res1["artifacts"][0]["reverified"] is True
    assert res1["artifacts"][0]["verification_status"] == VERIFICATION_FULLY_VERIFIED

    rep_arts1 = [a for a in res1["artifacts"] if a.get("type") == "verification_report"]
    assert len(rep_arts1) == 1
    rep_art1 = rep_arts1[0]
    assert rep_art1["file_id"] != zip_rec.id
    assert rep_art1["source_zip_file_id"] == zip_rec.id
    assert rep_art1["mime_type"] == "text/markdown"
    assert rep_art1["filename"] == "demo-m5_REVERIFICATION_REPORT.md"
    assert rep_art1["download_url"].startswith("/api/v1/files/")
    assert res1["latest_verification_report_file_id"] == rep_art1["file_id"]

    rep_rec1 = db_session.query(FileRecord).filter(FileRecord.id == rep_art1["file_id"]).first()
    assert rep_rec1 is not None
    rep_text1 = resolve_user_storage_path(user.id, rep_rec1.stored_name).read_text(encoding="utf-8")
    assert "**Re-verified:** yes" in rep_text1
    assert f"**Re-verified At:** {out1['reverified_at']}" in rep_text1
    assert f"**Verification Status:** {VERIFICATION_FULLY_VERIFIED}" in rep_text1

    # --- 2nd re-verification: FAILED downgrades status and updates SAME report artifact ---
    fail_rep = _fake_report(
        "FAILED",
        VERIFICATION_FAILED,
        passed=False,
        label="Second run failed syntax",
    )
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=fail_rep)):
        out2 = await engine.verify_goal_bundle(db_session, user_id=user.id, goal_task_id=parent.id)

    db_session.refresh(parent)
    res2 = parent.result_data
    cp2 = parent.checkpoint_json

    assert out2["status"] == "failed"
    assert parent.status == "failed"
    assert res2["verification_status"] == VERIFICATION_FAILED
    assert res2["completion_status"] == "failed"
    assert res2["fully_verified"] is False
    assert cp2["verification_status"] == VERIFICATION_FAILED
    assert cp2["completion_status"] == "failed"
    assert res2["reverified_at"] >= out1["reverified_at"]

    # Original report STILL preserved and NOT overwritten by 1st re-verification
    assert res2["original_verification"]["verification_status"] == VERIFICATION_UNCOMPILED
    assert res2["original_verification"]["report_generated_at"] == "2026-12-01T10:00:00+00:00"

    # Original ZIP bytes STILL completely untouched
    assert hashlib.sha256(zip_path.read_bytes()).hexdigest() == original_zip_sha
    assert _read_zip_contents(zip_path.read_bytes()) == original_zip_entries

    # NO duplicate report FileRecord rows or duplicate artifacts on repeated re-verification
    rep_arts2 = [a for a in res2["artifacts"] if a.get("type") == "verification_report"]
    assert len(rep_arts2) == 1
    assert rep_arts2[0]["file_id"] == rep_art1["file_id"]
    assert rep_arts2[0]["verification_status"] == VERIFICATION_FAILED
    assert rep_arts2[0]["status"] == "failed"
    all_md_records = (
        db_session.query(FileRecord)
        .filter(FileRecord.user_id == user.id, FileRecord.mime_type == "text/markdown")
        .all()
    )
    assert len(all_md_records) == 1
    rep_text2 = resolve_user_storage_path(user.id, all_md_records[0].stored_name).read_text(encoding="utf-8")
    assert f"**Verification Status:** {VERIFICATION_FAILED}" in rep_text2
    assert "Second run failed syntax" in rep_text2

    # --- 3rd re-verification: NEEDS_REVIEW updates deterministically ---
    nr_rep = _fake_report(
        "FAILED",
        VERIFICATION_NEEDS_REVIEW,
        passed=False,
        label="Third run needs review",
    )
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=nr_rep)):
        out3 = await engine.verify_goal_bundle(db_session, user_id=user.id, goal_task_id=parent.id)

    db_session.refresh(parent)
    assert out3["status"] == "needs_review"
    assert parent.status == "needs_review"
    assert parent.result_data["verification_status"] == VERIFICATION_NEEDS_REVIEW
    assert parent.result_data["completion_status"] == "needs_review"
    assert len([a for a in parent.result_data["artifacts"] if a.get("type") == "verification_report"]) == 1
    assert hashlib.sha256(zip_path.read_bytes()).hexdigest() == original_zip_sha


def test_m5_build_parent_checkpoint_preserves_reverification_fields():
    prev = {
        "file_ids": ["zip-1", "rep-1"],
        "reverified": True,
        "reverified_at": "2026-12-30T12:00:00+00:00",
        "report_generated_at": "2026-12-30T12:00:00+00:00",
        "verification_status": VERIFICATION_FULLY_VERIFIED,
        "completion_status": "completed",
        "verification_summary": "Re-verified OK",
        "original_verification": {"verification_status": VERIFICATION_UNCOMPILED},
        "latest_verification_report_file_id": "rep-1",
        "latest_verification_report_url": "/api/v1/files/rep-1/download",
    }
    merged = _build_parent_checkpoint(prev, file_ids=["zip-1", "rep-1"])
    for key in (
        "reverified",
        "reverified_at",
        "report_generated_at",
        "verification_status",
        "completion_status",
        "verification_summary",
        "original_verification",
        "latest_verification_report_file_id",
        "latest_verification_report_url",
    ):
        assert merged[key] == prev[key]
