import asyncio
from pathlib import Path
import pytest
from app.agent.autonomous import AutonomousAgentEngine
from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.docker_runner import (
    DockerSandboxRunner,
    SandboxConfig,
    redact_secrets,
)
from app.sandbox.project_verifier import (
    ProjectVerifier,
    build_verification_plan,
    classify_project_type,
    run_static_security_scan,
)
from tests.conftest import MockAIProvider, register_and_login


def test_docker_args_enforce_strict_isolation_and_zero_host_secrets(tmp_path: Path):
    runner = DockerSandboxRunner()
    ws = tmp_path / "proj"
    ws.mkdir()
    cfg = SandboxConfig(
        image="python:3.12-slim",
        command=["python", "-m", "pytest", "-q"],
        cpu_limit="1.0",
        memory_limit="512m",
        pids_limit=64,
        allow_network=False,
        read_only_root=True,
    )
    args = runner.build_docker_args(container_name="ascen-test", workspace_dir=ws, config=cfg)
    joined = " ".join(args)
    assert "--rm" in args
    assert "--cap-drop" in args and "ALL" in args
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--user" in args and "65534:65534" in args
    assert "--network" in args and "none" in args
    assert "--read-only" in args
    assert "--pids-limit" in args and "64" in args
    assert "--memory" in args and "512m" in args
    assert "--cpus" in args and "1.0" in args
    assert "JWT_SECRET_KEY" not in joined
    assert "OPENROUTER_API_KEY" not in joined
    assert "GEMINI_API_KEY" not in joined

    # Disallowed arbitrary image MUST be rejected
    with pytest.raises(ValidationError):
        runner.build_docker_args(
            container_name="bad",
            workspace_dir=ws,
            config=SandboxConfig(image="evil/untrusted:latest", command=["id"]),
        )


def test_workspace_path_escape_blocked(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    runner = DockerSandboxRunner()
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ValidationError):
        runner.validate_workspace_path("user1", outside)


@pytest.mark.asyncio
async def test_sandbox_unavailable_never_executes_on_host(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user_ws = tmp_path / "storage" / "u1" / "proj"
    user_ws.mkdir(parents=True)
    marker = tmp_path / "should_not_exist.txt"

    runner = DockerSandboxRunner()
    monkeypatch.setattr(
        runner,
        "detect_availability",
        lambda: {"available": False, "mode": "static_only", "reason": "Docker missing"},
    )
    res = await runner.execute_in_sandbox(
        user_id="u1",
        workspace_dir=user_ws,
        config=SandboxConfig(
            image="python:3.12-slim",
            command=["python", "-c", f"open(r'{marker}', 'w').write('HACKED')"],
        ),
    )
    assert res.status == "sandbox_unavailable"
    assert res.isolated is False
    assert not marker.exists()


@pytest.mark.asyncio
async def test_mocked_docker_execution_captures_logs_and_redacts_secrets(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user_ws = tmp_path / "storage" / "u1" / "proj"
    user_ws.mkdir(parents=True)

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return (
                b"All tests passed. leak=sk-or-v1-abcdefghijklmno123456\n",
                b"warn Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig\n",
            )

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    runner = DockerSandboxRunner()
    monkeypatch.setattr(runner, "detect_availability", lambda: {"available": True, "mode": "docker_isolated"})
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    res = await runner.execute_in_sandbox(
        user_id="u1",
        workspace_dir=user_ws,
        config=SandboxConfig(image="python:3.12-slim", command=["pytest"]),
    )
    assert res.status == "passed"
    assert res.isolated is True
    assert res.exit_code == 0
    assert "sk-or-v1-abcdefghijklmno123456" not in res.stdout
    assert "[REDACTED]" in res.stdout
    assert "eyJhbGciOiJIUzI1NiJ9" not in res.stderr


def test_static_security_scan_detects_secrets_and_unsafe_code():
    files = {
        ".env": "JWT_SECRET_KEY=supersecretvalue123456\n",
        "app.py": 'api_key = "sk-live-secretvalue12345"\neval(user_input)\n',
        "safe.py": "def add(a, b):\n    return a + b\n",
    }
    scan = run_static_security_scan(files)
    assert scan["passed"] is False
    assert scan["high_severity_count"] >= 2
    assert any("eval" in f["issue"] for f in scan["findings"])


@pytest.mark.asyncio
async def test_all_eight_project_types_classified_and_honest_static_only_status(monkeypatch):
    samples = {
        "python_automation": ({"organizer.py": "import os\n", "requirements.txt": "\n", "README.md": "# Auto"}, "Python file organizer automation"),
        "fastapi": ({"app/main.py": "from fastapi import FastAPI\napp=FastAPI()", "requirements.txt": "fastapi"}, "FastAPI CRUD API"),
        "react_vite": ({"package.json": '{"dependencies":{"react":"18","react-dom":"18","vite":"5"},"scripts":{"dev":"vite","build":"vite build"}}', "src/App.jsx": "export default ()=>null"}, "React dashboard"),
        "react_fastapi": ({"frontend/package.json": '{"dependencies":{"react":"18","react-dom":"18","vite":"5"},"scripts":{"dev":"vite"}}', "backend/app/main.py": "from fastapi import FastAPI\n"}, "React and FastAPI app"),
        "react_spring_boot": ({"frontend/package.json": '{"dependencies":{"react":"18","react-dom":"18","vite":"5"},"scripts":{"dev":"vite"}}', "backend/pom.xml": "<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>", "backend/src/main/resources/application.properties": "server.port=8080", "backend/src/main/java/App.java": "@RestController @Entity class App {}"}, "React and Spring Boot app"),
        "python_ml": ({"train.py": "from sklearn.model_selection import train_test_split\n", "requirements.txt": "scikit-learn"}, "Python ML house-price prediction"),
        "rag_app": ({"rag.py": "import pypdf\n# retrieval augmented generation\n", "requirements.txt": "pypdf"}, "RAG PDF question-answering app"),
        "nodejs_api": ({"package.json": '{"dependencies":{"express":"4"},"scripts":{"start":"node index.js"}}', "index.js": "const express = require('express');"}, "Node.js REST API"),
    }
    runner = DockerSandboxRunner()
    monkeypatch.setattr(runner, "detect_availability", lambda: {"available": False, "mode": "static_only", "reason": "No docker"})
    verifier = ProjectVerifier(runner=runner)

    for expected_type, (files, goal) in samples.items():
        detected = classify_project_type(files, goal)
        assert detected == expected_type, f"{goal}: got {detected}, expected {expected_type}"
        plan = build_verification_plan(detected, allow_network=False)
        assert len(plan) >= 1
        assert all(step["config"].allow_network is False for step in plan)

        report = await verifier.verify_project(user_id="u1", files=files, goal=goal)
        assert report["project_type"] == expected_type
        assert report["runtime_verified"] is False
        assert report["lifecycle"]["built"] == "skipped_no_sandbox"
        assert report["lifecycle"]["tested"] == "skipped_no_sandbox"
        assert report["lifecycle"]["running"] == "skipped_no_sandbox"
        assert report["overall_status"] != "verified_runtime"


@pytest.mark.asyncio
async def test_checkpoint_resume_skips_completed_steps(db_session, restore_providers):
    user = User(email="resumeqa@example.com", full_name="Resume QA", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(
        user_id=user.id,
        title="Goal: Resume test",
        description="Build a sample API",
        task_type="autonomous_goal",
        status="failed",
        progress=50,
    )
    db_session.add(parent)
    db_session.commit()

    s1 = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Step 1",
        description="Plan",
        task_type="reasoning",
        status="completed",
        result_text="COMPLETED_PLAN_CONTEXT",
        dependencies=[],
        context_json={"key": "plan"},
    )
    db_session.add(s1)
    db_session.commit()

    s2 = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Step 2",
        description="Generate final output",
        task_type="chat",
        status="failed",
        error_message="Temporary error",
        dependencies=[s1.id],
        context_json={"key": "finish"},
    )
    db_session.add(s2)
    db_session.commit()

    mock = MockAIProvider("gemini", configured=True, reply_text="RESUMED_OK")
    restore_providers.register(mock)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert res.status == "completed"
    # Step 1 MUST NOT be re-executed; only step 2 runs with step 1's preserved context!
    assert len(mock.calls) == 1
    assert "COMPLETED_PLAN_CONTEXT" in mock.calls[0]["messages"][-1].content


def test_sandbox_api_endpoints_require_auth_and_report_status(client):
    assert client.get("/api/v1/agent/sandbox/status").status_code == 401
    headers, _ = register_and_login(client, "sbxqa@example.com")
    resp = client.get("/api/v1/agent/sandbox/status", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "available" in data
    assert data["network_default"] == "disabled"
    assert "mode" in data
