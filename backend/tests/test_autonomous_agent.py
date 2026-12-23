import pytest
from app.agent.autonomous import AutonomousAgentEngine
from app.agent.planner import task_planner
from app.agent.tools import (
    AgentToolRegistry,
    extract_code_blocks,
    requires_external_approval,
    verify_html_content,
)
from app.core.exceptions import ValidationError
from app.database.models import FileRecord, Task
from app.router.omni_router import OmniRouter
from tests.conftest import MockAIProvider, register_and_login


VALID_PORTFOLIO_HTML = """```html
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Alex Rivera — Product Designer Portfolio</title>
  <style>body{font-family:sans-serif;margin:0;padding:32px;background:#fff;color:#0f172a;}</style>
</head>
<body>
  <header><h1>Alex Rivera</h1><p>Product Designer crafting simple, accessible digital experiences.</p></header>
  <main><section><h2>Selected Work</h2><p>Case studies across web apps, mobile design systems, and AI workflows.</p></section></main>
</body>
</html>
```"""


def test_goal_planner_builds_portfolio_dag_and_approval_gate():
    steps = task_planner.build_goal_plan("Build a portfolio website", generate_assets=True)
    keys = [s.key for s in steps]
    assert keys == ["plan_spec", "generate_hero", "build_code", "save_artifacts", "verify_output"]
    # Wave 1 is parallel (no deps)
    assert steps[0].depends_on == []
    assert steps[1].depends_on == []
    # Build waits for spec & hero; save waits for build; verify waits for save
    assert "plan_spec" in steps[2].depends_on
    assert steps[3].depends_on == ["build_code"]
    assert steps[4].depends_on == ["save_artifacts"]

    assert requires_external_approval("Build a portfolio website and deploy to production") is True
    deploy_plan = task_planner.build_goal_plan("Build a portfolio website and deploy it publicly")
    assert deploy_plan[-1].requires_approval is True


def test_html_validator_and_tool_security():
    blocks = extract_code_blocks(VALID_PORTFOLIO_HTML)
    assert "html" in blocks
    report = verify_html_content(blocks["html"][0])
    assert report.passed is True

    bad = verify_html_content("<html><body>hi</body></html>")
    assert bad.passed is False  # Missing head & sufficient content

    tools = AgentToolRegistry()
    with pytest.raises(ValidationError):
        tools.write_file(None, user_id="u1", filename="evil.exe", content="MZ")


def test_autonomous_portfolio_goal_end_to_end_and_approval_gate(
    client, db_session, restore_providers
):
    mock_or = MockAIProvider("openrouter", configured=True, reply_text=VALID_PORTFOLIO_HTML)
    restore_providers.register(mock_or)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("pollinations", configured=True))

    headers, _ = register_and_login(client, "goal@example.com", "Goal User")

    # 1. List tools endpoint
    tools_resp = client.get("/api/v1/agent/tools", headers=headers)
    assert tools_resp.status_code == 200
    names = [t["name"] for t in tools_resp.json()["tools"]]
    assert "write_file" in names and "verify_html" in names and "generate_image" in names

    # 2. Dry run creates DAG without executing
    dry = client.post(
        "/api/v1/agent/goals",
        headers=headers,
        json={"goal": "Build a portfolio website", "dry_run": True},
    )
    assert dry.status_code == 200
    assert dry.json()["status"] == "pending"
    assert len(dry.json()["steps"]) == 5

    # 3. Real goal execution with approval-gated deploy step
    resp = client.post(
        "/api/v1/agent/goals",
        headers=headers,
        json={"goal": "Build a portfolio website and deploy publicly", "generate_assets": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "completed"
    assert body["verification"]["passed"] is True
    assert body["html_preview"] is not None
    # Files actually persisted on disk and downloadable
    file_names = [f["name"] for f in body["files"]]
    assert "index.html" in file_names
    assert "README.md" in file_names
    # Sensitive deploy step MUST remain unexecuted & awaiting approval
    assert len(body["requires_approval_steps"]) == 1
    gated_id = body["requires_approval_steps"][0]
    gated_task = db_session.query(Task).filter(Task.id == gated_id).first()
    assert gated_task.status == "pending" and gated_task.approved is False

    # Confirm index.html actually exists and downloads via auth
    html_file = next(f for f in body["files"] if f["name"] == "index.html")
    dl = client.get(html_file["url"], headers=headers)
    assert dl.status_code == 200
    assert "Alex Rivera" in dl.text

    # Confirm goal status retrieval works cleanly
    status_resp = client.get(f"/api/v1/agent/goals/{body['goal_task_id']}", headers=headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["verification"]["passed"] is True


def test_autonomous_goal_fails_honestly_when_verification_fails(
    client, restore_providers
):
    # Provider returns invalid non-HTML text -> save/verify MUST NOT claim success
    restore_providers.register(
        MockAIProvider("openrouter", configured=True, reply_text="Sorry, just plain text here.")
    )
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("pollinations", configured=False))

    headers, _ = register_and_login(client, "badgoal@example.com", "Bad Goal")
    resp = client.post(
        "/api/v1/agent/goals",
        headers=headers,
        json={"goal": "Build a portfolio website", "generate_assets": False},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert resp.json()["files"] == []
