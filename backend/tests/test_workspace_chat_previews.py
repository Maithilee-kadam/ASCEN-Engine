from unittest.mock import AsyncMock, patch

import pytest

from app.agent.coding_loop import CodingAgentLoop, _RUN_INTENT_RE
from app.agent.workspace_tools import WORKSPACE_TOOL_DEFINITIONS, WorkspaceOverlay, WorkspaceToolExecutor
from app.database.models import User
from app.integrations.base import ProviderChatResponse
from app.sandbox.preview_manager import preview_manager
from app.services.workspace_service import workspace_service


def test_run_intent_regex_matches_run_and_preview_requests():
    for prompt in (
        "now run this program",
        "run this project",
        "start the server",
        "show me a live preview",
        "give me a clickable link to see the output",
        "launch the app",
    ):
        assert _RUN_INTENT_RE.search(prompt), f"Should match: {prompt}"

    for prompt in (
        "fix the typo in App.jsx",
        "explain how CorsConfig.java works",
        "add a unit test for login",
    ):
        assert not _RUN_INTENT_RE.search(prompt), f"Should not match: {prompt}"


def test_prepare_previews_tool_registered():
    names = {t.name for t in WORKSPACE_TOOL_DEFINITIONS}
    assert "prepare_previews" in names


@pytest.mark.asyncio
async def test_prepare_workspace_previews_creates_approval_cards_matching_inline_card(db_session):
    user = User(email="prevcard@example.com", full_name="Preview User", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    ws = workspace_service.ingest_folder_entries(
        db_session,
        user_id=user.id,
        name="school-demo",
        entries=[
            (
                "frontend/package.json",
                b'{"name":"frontend","scripts":{"dev":"vite --host 0.0.0.0 --port 5173"},"dependencies":{"react":"18.3.0","vite":"6.0.0"}}',
            ),
            ("frontend/index.html", b"<html><body>Hello</body></html>"),
            (
                "backend/pom.xml",
                b"<project><modelVersion>4.0.0</modelVersion><groupId>com.school</groupId><artifactId>sys</artifactId><version>1.0</version></project>",
            ),
        ],
    )

    with (
        patch("app.sandbox.docker_runner.docker_runner.detect_availability_async", new=AsyncMock(return_value={"available": True})),
        patch("app.sandbox.docker_runner.docker_runner.list_local_images_async", new=AsyncMock(return_value=set())),
    ):
        res = await preview_manager.prepare_workspace_previews(db_session, ws, user.id)

    assert res["docker_available"] is True
    assert len(res["previews"]) >= 1
    for card in res["previews"]:
        assert card["workspace_id"] == ws.id
        assert card["service_id"]
        assert card["status"] == "awaiting_approval"
        assert card["command_hash"]
        assert card["command"]
        assert card["runtime"]
        assert card["allow_loopback_preview"] is True
        assert card["allow_outbound_network"] is True
        assert card["verified"] is False


@pytest.mark.asyncio
async def test_coding_loop_attaches_preview_cards_and_replaces_manual_instructions(db_session):
    user = User(email="loopprev@example.com", full_name="Loop Preview", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    ws = workspace_service.ingest_folder_entries(
        db_session,
        user_id=user.id,
        name="demo-web",
        entries=[
            (
                "package.json",
                b'{"name":"demo-web","scripts":{"dev":"vite --host 0.0.0.0 --port 5173"},"dependencies":{"react":"18.3.0","vite":"6.0.0"}}',
            ),
            ("index.html", b"<html><body>Demo</body></html>"),
        ],
    )

    fake_resp = ProviderChatResponse(
        content="To run this project, open a terminal and run: npm run dev",
        provider="fake",
        model_id="fake-model",
        tokens_in=10,
        tokens_out=10,
        latency_ms=5,
        tool_calls=[],
    )

    loop = CodingAgentLoop()
    with (
        patch.object(loop.router, "route_with_tools", new=AsyncMock(return_value=fake_resp)),
        patch("app.sandbox.docker_runner.docker_runner.detect_availability_async", new=AsyncMock(return_value={"available": True})),
        patch("app.sandbox.docker_runner.docker_runner.list_local_images_async", new=AsyncMock(return_value=set())),
    ):
        out = await loop.run(
            db_session,
            ws=ws,
            user_id=user.id,
            instruction="now run this program",
        )

    assert len(out["previews"]) >= 1
    assert "npm run dev" not in out["message"]
    assert "Approve & Run" in out["message"]
    db_session.refresh(ws)
    assistant_msgs = [m for m in (ws.conversation_history_json or []) if m.get("role") == "assistant"]
    assert assistant_msgs
    assert len(assistant_msgs[-1].get("previews") or []) == len(out["previews"])


@pytest.mark.asyncio
async def test_pure_run_request_bypasses_llm_even_when_budget_exhausted(db_session):
    from app.agent.coding_loop import _is_pure_run_request
    from app.core.exceptions import BudgetExceededError

    assert _is_pure_run_request("now run this program") is True
    assert _is_pure_run_request("show me a live preview") is True
    assert _is_pure_run_request("fix the bug and run this project") is False
    assert _is_pure_run_request("explain how to start the server") is False

    user = User(email="zerotok@example.com", full_name="Zero Token", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    ws = workspace_service.ingest_folder_entries(
        db_session,
        user_id=user.id,
        name="zero-token-demo",
        entries=[
            (
                "package.json",
                b'{"name":"zero-token-demo","scripts":{"dev":"vite --host 0.0.0.0 --port 5173"},"dependencies":{"react":"18.3.0","vite":"6.0.0"}}',
            ),
            ("index.html", b"<html><body>Zero Token Demo</body></html>"),
        ],
    )

    loop = CodingAgentLoop()
    llm_mock = AsyncMock(
        side_effect=BudgetExceededError(
            "Daily token limit reached",
            budget_type="daily_tokens",
            limit=500000,
            used=497423,
        )
    )
    with (
        patch.object(loop.router, "route_with_tools", new=llm_mock),
        patch("app.sandbox.docker_runner.docker_runner.detect_availability_async", new=AsyncMock(return_value={"available": True})),
        patch("app.sandbox.docker_runner.docker_runner.list_local_images_async", new=AsyncMock(return_value=set())),
    ):
        out = await loop.run(
            db_session,
            ws=ws,
            user_id=user.id,
            instruction="now run this program",
        )

    assert llm_mock.await_count == 0
    assert out["turns_used"] == 0
    assert len(out["previews"]) >= 1
    assert "Approve & Run" in out["message"]


def test_normalize_preview_command_binds_vite_and_next_to_all_interfaces():
    from app.sandbox.preview_manager import _normalize_preview_command

    assert (
        _normalize_preview_command(
            "npm run dev",
            port=3000,
            frameworks=["react"],
            pkg_json_text='{"scripts":{"dev":"vite"},"devDependencies":{"vite":"^5.4.0"}}',
        )
        == "npm run dev -- --host 0.0.0.0 --port 3000"
    )
    assert (
        _normalize_preview_command(
            "npm install && npm run dev",
            port=5173,
            frameworks=["vite"],
            pkg_json_text='{"scripts":{"dev":"vite"}}',
        )
        == "npm install && npm run dev -- --host 0.0.0.0 --port 5173"
    )
    assert (
        _normalize_preview_command(
            "npm run dev -- --host 0.0.0.0 --port 3000",
            port=3000,
            frameworks=["vite"],
        )
        == "npm run dev -- --host 0.0.0.0 --port 3000"
    )
    assert (
        _normalize_preview_command(
            "npm run dev",
            port=3000,
            frameworks=["nextjs"],
            pkg_json_text='{"scripts":{"dev":"next dev"}}',
        )
        == "npm run dev -- -H 0.0.0.0 -p 3000"
    )
    assert (
        _normalize_preview_command(
            "mvn spring-boot:run",
            port=8080,
            frameworks=["spring-boot"],
        )
        == "mvn spring-boot:run"
    )


def test_readiness_timeout_extended_for_spring_boot_and_compiled_builds():
    from app.sandbox.service_manager import _readiness_timeout_for_command

    assert _readiness_timeout_for_command("mvn spring-boot:run") == 120.0
    assert _readiness_timeout_for_command("./mvnw spring-boot:run") == 120.0
    assert _readiness_timeout_for_command("./gradlew bootRun") == 120.0
    assert _readiness_timeout_for_command("cargo run") == 120.0
    assert _readiness_timeout_for_command("npm install && npm run dev") == 90.0
    assert _readiness_timeout_for_command("python -m http.server 8000") == 45.0


def test_run_project_chat_intent_matches_the_my_and_app_variants():
    from app.api.workspace import _RUN_PROJECT_RE

    for phrase in (
        "run this project",
        "run the project",
        "start my project",
        "launch the app",
        "preview this application",
        "now run the server",
    ):
        assert _RUN_PROJECT_RE.match(phrase), f"Should match: {phrase!r}"

    for phrase in (
        "explain the project structure",
        "fix the login bug",
        "add tests for the app",
    ):
        assert not _RUN_PROJECT_RE.match(phrase), f"Should not match: {phrase!r}"


@pytest.mark.asyncio
async def test_prepare_workspace_previews_prepends_install_commands_for_fullstack_repo(db_session):
    user = User(email="prepinst@example.com", full_name="Prep Inst", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    ws = workspace_service.ingest_folder_entries(
        db_session,
        user_id=user.id,
        name="fastapi-react-install",
        entries=[
            ("backend/requirements.txt", b"fastapi\nuvicorn\n"),
            ("backend/app/main.py", b"from fastapi import FastAPI\napp = FastAPI()\n"),
            (
                "frontend/package.json",
                b'{"name":"fe","scripts":{"dev":"vite"},"dependencies":{"react":"18.3.0","vite":"6.0.0"}}',
            ),
            ("frontend/index.html", b"<html><body>FE</body></html>"),
        ],
    )

    with (
        patch("app.sandbox.docker_runner.docker_runner.detect_availability_async", new=AsyncMock(return_value={"available": True})),
        patch("app.sandbox.docker_runner.docker_runner.list_local_images_async", new=AsyncMock(return_value=set())),
    ):
        res = await preview_manager.prepare_workspace_previews(db_session, ws, user.id)

    by_name = {c["service_name"]: c for c in res["previews"]}
    assert "backend" in by_name and "frontend" in by_name
    assert "pip install" in by_name["backend"]["command"]
    assert "uvicorn app.main:app" in by_name["backend"]["command"]
    assert "npm" in by_name["frontend"]["command"] and "install" in by_name["frontend"]["command"]
    assert "--host 0.0.0.0" in by_name["frontend"]["command"]
