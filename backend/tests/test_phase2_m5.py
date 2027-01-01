import asyncio
import io
import zipfile
from unittest.mock import AsyncMock, patch
import pytest
from app.api import workspace as ws_api
from app.core.config import get_settings
from app.database.models import Task
from tests.conftest import register_and_login


def _upload_ws(client, headers):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/app.py", "def add(a, b):\n    return a + b\n")
        zf.writestr("demo/requirements.txt", "fastapi\n")
    buf.seek(0)
    r = client.post(
        "/api/v1/workspaces/upload-zip",
        headers=headers,
        files={"file": ("demo.zip", buf, "application/zip")},
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_m5_agent_endpoints_auth_and_cross_user_isolation(client):
    ha, _ = register_and_login(client, "m5_a@example.com", "Alice M5")
    hb, _ = register_and_login(client, "m5_b@example.com", "Bob M5")
    ws = _upload_ws(client, ha)
    ws_id = ws["id"]

    # Unauthenticated -> 401
    assert client.post(f"/api/v1/workspaces/{ws_id}/agent/run", json={"instruction": "test"}).status_code == 401
    assert client.post(f"/api/v1/workspaces/{ws_id}/agent/fake/cancel").status_code == 401
    assert client.post(f"/api/v1/workspaces/{ws_id}/agent/fake/resume").status_code == 401
    assert client.get(f"/api/v1/workspaces/{ws_id}/agent/usage").status_code == 401

    # Bob cannot access Alice's workspace agent endpoints -> 404
    assert client.post(f"/api/v1/workspaces/{ws_id}/agent/run", headers=hb, json={"instruction": "steal"}).status_code == 404
    assert client.post(f"/api/v1/workspaces/{ws_id}/agent/fake/cancel", headers=hb).status_code == 404
    assert client.post(f"/api/v1/workspaces/{ws_id}/agent/fake/resume", headers=hb).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws_id}/agent/usage", headers=hb).status_code == 404


def test_m5_usage_endpoint_returns_real_limits_and_totals(client):
    headers, _ = register_and_login(client, "m5_usage@example.com", "Usage M5")
    ws = _upload_ws(client, headers)
    ws_id = ws["id"]

    resp = client.get(f"/api/v1/workspaces/{ws_id}/agent/usage", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["workspace_id"] == ws_id
    assert data["daily_tokens_used"] == 0
    cfg = get_settings()
    assert data["limits"]["max_task_tokens"] == cfg.AGENT_MAX_TASK_TOKENS
    assert data["limits"]["max_turns_per_task"] == cfg.AGENT_MAX_TURNS_PER_TASK
    assert data["limits"]["max_user_daily_tokens"] == cfg.AGENT_MAX_USER_DAILY_TOKENS
    assert data["limits"]["max_repair_attempts"] == cfg.AGENT_MAX_REPAIR_ATTEMPTS
    assert data["limits"]["max_tool_output_chars"] == cfg.AGENT_MAX_TOOL_OUTPUT_CHARS


def test_m5_run_conflict_cancel_and_resume_lifecycle(client, monkeypatch):
    headers, _ = register_and_login(client, "m5_life@example.com", "Life M5")
    ws = _upload_ws(client, headers)
    ws_id = ws["id"]

    # Prevent background worker from hitting real network/external SQLite file
    async def noop_bg(**_kwargs):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(ws_api, "_run_workspace_agent_bg", noop_bg)
    ws_api._ACTIVE_WORKSPACE_RUNS.clear()
    try:
        # 1. Non-blocking run returns 202 with task_id
        r1 = client.post(
            f"/api/v1/workspaces/{ws_id}/agent/run",
            headers=headers,
            json={"instruction": "Add multiply function"},
        )
        assert r1.status_code == 202
        task_id = r1.json()["task_id"]
        assert task_id

        # 2. Second concurrent run on same workspace -> 409 Conflict
        r_dup = client.post(
            f"/api/v1/workspaces/{ws_id}/agent/run",
            headers=headers,
            json={"instruction": "Concurrent conflicting edit"},
        )
        assert r_dup.status_code == 409

        # 3. Cancel marks task cancelled while active slot stays locked until bg finally runs
        rc = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/cancel", headers=headers)
        assert rc.status_code == 200
        assert rc.json()["status"] == "cancelled"
        assert ws_api._ACTIVE_WORKSPACE_RUNS.get(ws_id) == task_id

        # Immediate resume while previous task is still unwinding returns 409
        assert client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume", headers=headers).status_code == 409

        # Once background task's finally block releases the slot, resume returns 202
        ws_api._ACTIVE_WORKSPACE_RUNS.pop(ws_id, None)
        rr = client.post(f"/api/v1/workspaces/{ws_id}/agent/{task_id}/resume", headers=headers)
        assert rr.status_code == 202
        assert rr.json()["task_id"] == task_id
    finally:
        ws_api._ACTIVE_WORKSPACE_RUNS.clear()
