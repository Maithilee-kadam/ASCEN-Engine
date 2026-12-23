"""Regression tests for exact Git-style diff stats, optimistic concurrency,
and read-only Git status in the three-panel Code Workspace.
"""

import hashlib
import io
import zipfile

from app.database.models import CodeWorkspace, User
from app.services.workspace_service import (
    compute_diff_stats,
    compute_staged_diff_summary,
    workspace_service,
)


def test_compute_diff_stats_exact_counts():
    # Modified: only changed lines counted (unchanged lines excluded!)
    orig = "line1\nline2\nline3\nline4\n"
    upd = "line1\nline2_mod\nline3\nline4\nline5_new\n"
    st = compute_diff_stats(orig, upd, action="update")
    assert st["additions"] == 2
    assert st["deletions"] == 1
    assert st["is_binary"] is False
    assert st["is_large"] is False

    # Create
    cr = compute_diff_stats(None, "a\nb\nc\n", action="create")
    assert cr["additions"] == 3 and cr["deletions"] == 0

    # Delete
    dl = compute_diff_stats("x\ny\n", None, action="delete")
    assert dl["additions"] == 0 and dl["deletions"] == 2

    # Empty
    em = compute_diff_stats("", "", action="update")
    assert em["additions"] == 0 and em["deletions"] == 0

    # Binary (NUL byte)
    bn = compute_diff_stats("abc\x00def", "ghi\x00jkl", action="update")
    assert bn["is_binary"] is True and bn["additions"] == 0 and bn["deletions"] == 0

    # Large diff (>2000 lines)
    big = "\n".join(f"row {i}" for i in range(2100))
    lg = compute_diff_stats(None, big, action="create")
    assert lg["is_large"] is True and lg["additions"] == 2100


def test_staged_diff_summary_aggregation():
    staged = {
        "status": "pending",
        "edits": [
            {"path": "new.py", "action": "create", "original_content": None, "updated_content": "a=1\nb=2\n"},
            {"path": "mod.py", "action": "update", "original_content": "x=1\ny=2\n", "updated_content": "x=1\ny=3\nz=4\n"},
            {"path": "old.py", "action": "delete", "original_content": "gone\n", "updated_content": None},
            {"path": "ren.py", "old_path": "prev.py", "action": "rename", "original_content": "k=1\n", "updated_content": "k=1\n"},
        ],
    }
    summary = compute_staged_diff_summary(staged)
    assert summary["total_files"] == 4
    assert summary["added_files"] == 1
    assert summary["modified_files"] == 1
    assert summary["deleted_files"] == 1
    assert summary["renamed_files"] == 1
    assert summary["total_additions"] == 4  # 2 create + 2 update
    assert summary["total_deletions"] == 2  # 1 update + 1 delete
    assert len(summary["files"]) == 4


def test_optimistic_concurrency_and_git_status_api(client, db_session):
    reg_a = client.post(
        "/api/v1/auth/register",
        json={"email": "panel-owner@example.com", "full_name": "Panel Owner", "password": "StrongPassword123!"},
    )
    assert reg_a.status_code == 201
    hdr_a = {"Authorization": f"Bearer {reg_a.json()['access_token']}"}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("app.py", "x = 1\ny = 2\n")
    buf.seek(0)
    up = client.post(
        "/api/v1/workspaces/upload-zip",
        files={"file": ("proj.zip", buf.getvalue(), "application/zip")},
        headers=hdr_a,
    )
    assert up.status_code == 201
    ws_id = up.json()["id"]

    # Read-only git-status endpoint works for owner, denies others
    gs = client.get(f"/api/v1/workspaces/{ws_id}/git-status", headers=hdr_a)
    assert gs.status_code == 200
    assert gs.json()["available"] is False
    assert "separate" in gs.json()["note"].lower()
    assert client.get(f"/api/v1/workspaces/{ws_id}/git-status").status_code == 401

    reg_b = client.post(
        "/api/v1/auth/register",
        json={"email": "panel-other@example.com", "full_name": "Other", "password": "StrongPassword123!"},
    )
    assert reg_b.status_code == 201
    hdr_b = {"Authorization": f"Bearer {reg_b.json()['access_token']}"}
    assert client.get(f"/api/v1/workspaces/{ws_id}/git-status", headers=hdr_b).status_code == 404

    # Stage an edit with recorded base_hash; original file stays untouched!
    owner = db_session.query(User).filter(User.email == "panel-owner@example.com").first()
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id, CodeWorkspace.user_id == owner.id).first()
    orig_text = "x = 1\ny = 2\n"
    orig_hash = hashlib.sha256(orig_text.encode("utf-8")).hexdigest()[:32]
    ws.staged_changes_json = {
        "status": "pending",
        "change_id": "chg-panel-1",
        "summary": "Update y",
        "edits": [
            {
                "path": "app.py",
                "action": "update",
                "language": "python",
                "original_content": orig_text,
                "updated_content": "x = 1\ny = 99\nz = 3\n",
                "base_hash": orig_hash,
                "summary": "Bump y and add z",
            }
        ],
    }
    db_session.commit()

    # Detail response includes real server-computed diff_stats
    detail = client.get(f"/api/v1/workspaces/{ws_id}", headers=hdr_a).json()
    assert detail["diff_stats"]["total_files"] == 1
    assert detail["diff_stats"]["total_additions"] == 2
    assert detail["diff_stats"]["total_deletions"] == 1

    # Original file on disk is NOT auto-applied
    cur = client.get(f"/api/v1/workspaces/{ws_id}/file?path=app.py", headers=hdr_a).json()
    assert cur["content"] == orig_text

    # Simulate stale hash (external modification mismatch) -> rejected with 400!
    conflict = client.post(
        f"/api/v1/workspaces/{ws_id}/changes/apply-file",
        json={"path": "app.py", "expected_base_hash": "0" * 32, "run_verification": False},
        headers=hdr_a,
    )
    assert conflict.status_code == 400
    assert "conflict" in conflict.json()["message"].lower()

    # Apply with matching hash succeeds!
    ok = client.post(
        f"/api/v1/workspaces/{ws_id}/changes/apply-file",
        json={"path": "app.py", "expected_base_hash": orig_hash, "run_verification": False},
        headers=hdr_a,
    )
    assert ok.status_code == 200
    assert ok.json()["workspace"]["diff_stats"]["total_files"] == 0
    after = client.get(f"/api/v1/workspaces/{ws_id}/file?path=app.py", headers=hdr_a).json()
    assert "y = 99" in after["content"]
