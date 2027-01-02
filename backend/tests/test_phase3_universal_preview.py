"""Phase 3: Universal Project Preview security, routing, health, and chat tests.

Note: Container processes and upstream HTTP targets are mocked/loopback-simulated
where Docker daemon is unavailable; live Docker daemon tests are clearly distinguished.
"""

import asyncio
import io
import json
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import CodeWorkspace, User, WorkspaceServiceInstance
from app.sandbox.preview_manager import preview_manager, validate_proxy_path
from app.sandbox.service_manager import service_manager
from app.services.workspace_service import workspace_service


def _register_and_upload(client, email: str, files_dict: dict[str, str]):
    reg = client.post("/api/v1/auth/register", json={
        "email": email,
        "password": "StrongPassword123!",
        "full_name": email.split("@")[0],
    })
    assert reg.status_code in (200, 201), reg.text
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for k, v in files_dict.items():
            zf.writestr(k, v)
    buf.seek(0)
    up = client.post(
        "/api/v1/workspaces/upload-zip",
        files={"file": ("proj.zip", buf.getvalue(), "application/zip")},
        headers=headers,
    )
    assert up.status_code == 201, up.text
    return headers, up.json()["id"]


def _seed_running_service(
    db_session,
    *,
    ws_id: str,
    user_id: str,
    service_name: str = "web",
    subdir: str = ".",
    runtime: str = "node",
    status: str = "running",
    allow_loopback_preview: bool = True,
    host_port: int | None = 45123,
    container_port: int | None = 5173,
) -> WorkspaceServiceInstance:
    row = WorkspaceServiceInstance(
        workspace_id=ws_id,
        user_id=user_id,
        service_name=service_name,
        subdir=subdir,
        runtime=runtime,
        image="node:20-alpine",
        command="npm run dev",
        command_hash="h" * 64,
        container_name=f"ascen-svc-{service_name}",
        network_enabled=True,
        allow_inter_service_network=True,
        allow_outbound_network=allow_loopback_preview,
        allow_loopback_preview=allow_loopback_preview,
        container_port=container_port,
        host_port=host_port,
        status=status,
        health_status="starting" if status == "running" else "stopped",
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row


def test_path_traversal_and_ssrf_validation():
    assert validate_proxy_path("") == "/"
    assert validate_proxy_path("assets/app.js") == "/assets/app.js"
    assert validate_proxy_path("@vite/client") == "/@vite/client"
    assert validate_proxy_path("@react-refresh") == "/@react-refresh"
    for bad in ("../etc/passwd", "%2e%2e/secret", "a\\b", "http://169.254.169.254/latest", "//evil.com/x", "user@127.0.0.1/"):
        with pytest.raises(ValidationError):
            validate_proxy_path(bad)


def test_preview_rewrites_root_relative_html_and_vite_js_imports(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3rewrite@example.com", {"index.html": "<h1>Vite</h1>"})
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    svc = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="web", host_port=45333)
    prefix = f"/api/v1/workspaces/{ws_id}/preview/{svc.id}"

    html_resp = MagicMock(
        status_code=200,
        headers={"content-type": "text/html"},
        content=(
            b'<html><head>'
            b'<script type="module">import { injectIntoGlobalHook } from "/@react-refresh";</script>'
            b'<script type="module" src="/@vite/client"></script>'
            b'</head><body><script type="module" src="/src/main.jsx"></script></body></html>'
        ),
    )
    js_resp = MagicMock(
        status_code=200,
        headers={"content-type": "application/javascript"},
        content=b'import { createHotContext } from "/@vite/client";\nimport App from "/src/App.jsx";\n',
    )
    vite_client_resp = MagicMock(
        status_code=200,
        headers={"content-type": "application/javascript"},
        content=b'function setupWebSocket(protocol, hostAndPath, onCloseWithoutOpen) { return new WebSocket(protocol + "://" + hostAndPath, "vite-hmr"); }',
    )
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.request = AsyncMock(side_effect=[html_resp, js_resp, vite_client_resp])

    with patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        r_html = client.get(f"{prefix}/", headers=headers)
        assert r_html.status_code == 200
        assert f'src="{prefix}/@vite/client"'.encode() in r_html.content
        assert f'src="{prefix}/src/main.jsx"'.encode() in r_html.content
        assert f'from "{prefix}/@react-refresh"'.encode() in r_html.content
        assert f'<base href="{prefix}/">'.encode() in r_html.content

        r_js = client.get(f"{prefix}/src/main.jsx", headers=headers)
        assert r_js.status_code == 200
        assert f'from "{prefix}/@vite/client"'.encode() in r_js.content
        assert f'from "{prefix}/src/App.jsx"'.encode() in r_js.content

        r_vc = client.get(f"{prefix}/@vite/client", headers=headers)
        assert r_vc.status_code == 200
        assert b"addEventListener() {}" in r_vc.content


def test_valid_preview_routing_and_health_verification(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3valid@example.com", {
        "package.json": json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}),
        "src/main.jsx": "console.log(1);",
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    svc = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="web", host_port=45999)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {
        "content-type": "text/html",
        "set-cookie": "session=secret_should_strip",
        "location": "http://169.254.169.254/steal",
    }
    mock_resp.content = b"<html><body>Hello Preview</body></html>"

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_client.request = AsyncMock(return_value=mock_resp)

    with patch.object(service_manager, "check_health", new=AsyncMock(return_value={"status": "running", "health_status": "healthy"})), \
         patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        ver = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc.id}/verify", headers=headers)
        assert ver.status_code == 200, ver.text
        vdata = ver.json()
        assert vdata["verified"] is True
        assert vdata["preview_url"] == f"/api/v1/workspaces/{ws_id}/preview/{svc.id}/"
        assert vdata["host_port"] == 45999
        assert vdata["direct_url"] == "http://127.0.0.1:45999/"
        assert vdata["health_status"] == "healthy"

        # Proxy request routes strictly to 127.0.0.1:45999 and strips sensitive headers/redirects
        prox = client.get(f"/api/v1/workspaces/{ws_id}/preview/{svc.id}/index.html", headers=headers)
        assert prox.status_code == 200
        assert b"Hello Preview" in prox.content
        assert "set-cookie" not in prox.headers
        assert "location" not in prox.headers
        called_url = mock_client.request.call_args.kwargs["url"]
        assert called_url == "http://127.0.0.1:45999/index.html"


def test_unauthorized_workspace_and_invalid_service_rejected(client, db_session):
    headers_a, ws_a = _register_and_upload(client, "p3a@example.com", {"index.html": "<h1>A</h1>"})
    headers_b, _ = _register_and_upload(client, "p3b@example.com", {"index.html": "<h1>B</h1>"})
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_a).first()
    svc = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="static", runtime="static", host_port=45888)

    # User B cannot access User A's previews or proxy
    assert client.get(f"/api/v1/workspaces/{ws_a}/previews", headers=headers_b).status_code == 404
    assert client.post(f"/api/v1/workspaces/{ws_a}/previews/{svc.id}/verify", headers=headers_b).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws_a}/preview/{svc.id}/", headers=headers_b).status_code == 404

    # Invalid service ID
    assert client.post(f"/api/v1/workspaces/{ws_a}/previews/bad$id/verify", headers=headers_a).status_code == 400
    assert client.post(f"/api/v1/workspaces/{ws_a}/previews/nonexistent-id/verify", headers=headers_a).status_code == 404


def test_unregistered_port_stopped_service_and_failed_health_check(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3err@example.com", {"index.html": "<h1>Hi</h1>"})
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()

    # Internal-only service (no loopback preview)
    internal = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="db",
        allow_loopback_preview=False, host_port=None, container_port=5432,
    )
    ver_int = client.post(f"/api/v1/workspaces/{ws_id}/previews/{internal.id}/verify", headers=headers)
    assert ver_int.status_code == 200
    assert ver_int.json()["verified"] is False
    assert ver_int.json()["preview_url"] is None
    assert client.get(f"/api/v1/workspaces/{ws_id}/preview/{internal.id}/", headers=headers).status_code == 400

    # Stopped service
    stopped = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="stopped-app",
        status="stopped", host_port=45777, container_port=3000,
    )
    ver_stop = client.post(f"/api/v1/workspaces/{ws_id}/previews/{stopped.id}/verify", headers=headers)
    assert ver_stop.status_code == 200
    assert ver_stop.json()["verified"] is False
    assert ver_stop.json()["preview_url"] is None
    assert client.get(f"/api/v1/workspaces/{ws_id}/preview/{stopped.id}/", headers=headers).status_code == 400

    # Running service failing HTTP health check (502 from app)
    failing = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="crash-app",
        status="running", host_port=45666, container_port=3000,
    )
    bad_resp = MagicMock()
    bad_resp.status_code = 502
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=bad_resp)

    with patch.object(service_manager, "check_health", new=AsyncMock(return_value={"status": "running", "health_status": "healthy"})), \
         patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        ver_fail = client.post(f"/api/v1/workspaces/{ws_id}/previews/{failing.id}/verify", headers=headers)
    assert ver_fail.status_code == 200
    assert ver_fail.json()["verified"] is False
    assert ver_fail.json()["preview_url"] is None
    assert ver_fail.json()["health_status"] == "unhealthy"


def test_monorepo_multiple_previews_and_db_excluded(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3mono@example.com", {
        "frontend/package.json": json.dumps({"dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}),
        "backend/requirements.txt": "fastapi\n",
        "backend/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    fe = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="frontend", subdir="frontend", runtime="node", host_port=45101, container_port=5173)
    be = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="backend", subdir="backend", runtime="python", host_port=45102, container_port=8000)
    db_svc = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="postgres", subdir=".", runtime="python", allow_loopback_preview=False, host_port=None, container_port=5432)

    ok_resp = MagicMock(status_code=200)
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=ok_resp)

    with patch.object(service_manager, "check_health", new=AsyncMock(return_value={"status": "running", "health_status": "healthy"})), \
         patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        res = client.get(f"/api/v1/workspaces/{ws_id}/previews", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()
    assert len(data["previews"]) == 2
    assert all(p["verified"] is True and p["preview_url"] for p in data["previews"])
    assert "postgres" in data["non_previewable_services"]

    # Stopping a service invalidates its preview immediately
    with patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)):
        stop_r = client.post(f"/api/v1/workspaces/{ws_id}/services/{fe.id}/stop", headers=headers)
    assert stop_r.status_code == 200
    assert client.get(f"/api/v1/workspaces/{ws_id}/preview/{fe.id}/", headers=headers).status_code == 400

    # Cleanup removes remaining previewable services
    with patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)), \
         patch.object(service_manager, "_remove_network_if_unused", new=AsyncMock(return_value=True)):
        clean_r = client.post(f"/api/v1/workspaces/{ws_id}/services/cleanup", headers=headers)
    assert clean_r.status_code == 200
    assert client.get(f"/api/v1/workspaces/{ws_id}/preview/{be.id}/", headers=headers).status_code == 400


def test_chat_run_this_project_integration(client, db_session):
    from app.api.workspace import _handle_run_project_chat_intent
    from app.tasks.manager import task_manager

    headers, ws_id = _register_and_upload(client, "p3chat@example.com", {
        "requirements.txt": "fastapi\n",
        "main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    task_obj = task_manager.create_task(
        db_session, user_id=ws.user_id, title="Run project", description="Run this project", task_type="code"
    )
    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": False, "mode": "static_only", "reason": "Docker off"})):
        asyncio.run(_handle_run_project_chat_intent(
            db_session, ws=ws, user_id=ws.user_id, task_obj=task_obj, chat_id=ws.active_chat_id
        ))

    detail = client.get(f"/api/v1/workspaces/{ws_id}", headers=headers).json()
    hist = detail["conversation_history"]
    asst = [m for m in hist if m["role"] == "assistant"][-1]
    assert "Project Analysis" in asst["content"]
    assert "previews" in asst
    assert asst["previews"] == []  # Never fabricates an unverified preview URL when Docker is off


def test_run_this_project_spring_react_monorepo_stages_services_not_readme(client, db_session):
    from app.api.workspace import _handle_run_project_chat_intent
    from app.tasks.manager import task_manager

    headers, ws_id = _register_and_upload(client, "p3monorun@example.com", {
        "README.md": "Run ./mvnw spring-boot:run and npm run dev",
        "backend/pom.xml": "<project><parent><artifactId>spring-boot-starter-parent</artifactId><version>3.2.0</version></parent></project>",
        "backend/src/main/java/App.java": "@SpringBootApplication public class App {}",
        "frontend/package.json": json.dumps({
            "scripts": {"dev": "vite", "build": "vite build"},
            "dependencies": {"react": "^18.2.0", "vite": "^5.4.0"},
        }),
        "frontend/vite.config.js": "export default { server: { port: 3000 } };",
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    task_obj = task_manager.create_task(
        db_session, user_id=ws.user_id, title="Run project", description="Run this project", task_type="code"
    )
    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": True, "mode": "docker_isolated"})), \
         patch.object(docker_runner_mod := __import__("app.sandbox.docker_runner", fromlist=["docker_runner"]).docker_runner, "list_local_images_async", new=AsyncMock(return_value=set())), \
         patch("app.api.workspace.task_event_bus.broadcast", new=AsyncMock()) as bcast_mock:
        asyncio.run(_handle_run_project_chat_intent(
            db_session, ws=ws, user_id=ws.user_id, task_obj=task_obj, chat_id=ws.active_chat_id
        ))

    detail = client.get(f"/api/v1/workspaces/{ws_id}", headers=headers).json()
    asst = [m for m in detail["conversation_history"] if m["role"] == "assistant"][-1]
    assert "./mvnw" not in asst["content"]
    assert "Pending Container Approvals" in asst["content"]
    assert [p["service_name"] for p in asst["previews"]] == ["backend", "frontend"]
    assert all(p["status"] == "awaiting_approval" and p["command_hash"] and not p["verified"] and p["preview_url"] is None for p in asst["previews"])
    assert any(c.args[1] == "agent_completed" and c.args[2]["task_id"] == task_obj.id for c in bcast_mock.await_args_list)


def test_run_this_project_failure_emits_agent_error_and_marks_task_failed(client, db_session):
    from app.api.workspace import _run_workspace_agent_bg
    from app.tasks.manager import task_manager

    _, ws_id = _register_and_upload(client, "p3failbg@example.com", {"index.html": "<h1>Hi</h1>"})
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    task_obj = task_manager.create_task(
        db_session, user_id=ws.user_id, title="Run project", description="Run this project", task_type="code"
    )
    with patch("app.api.workspace.SessionLocal", return_value=db_session), \
         patch.object(db_session, "close"), \
         patch("app.api.workspace._handle_run_project_chat_intent", new=AsyncMock(side_effect=RuntimeError("boom"))), \
         patch("app.api.workspace.task_event_bus.broadcast", new=AsyncMock()) as bcast_mock:
        asyncio.run(_run_workspace_agent_bg(
            workspace_id=ws.id,
            user_id=ws.user_id,
            task_id=task_obj.id,
            instruction="Run this project",
            active_file=None,
            attached_paths=[],
            chat_id=ws.active_chat_id,
        ))

    db_session.refresh(task_obj)
    assert task_obj.status == "failed"
    assert any(c.args[1] == "agent_error" and c.args[2]["task_id"] == task_obj.id for c in bcast_mock.await_args_list)


def test_preview_session_cookie_auth_scoping_and_revocation(client, db_session):
    headers_a, ws_a = _register_and_upload(client, "p3sess_a@example.com", {"index.html": "<h1>OK</h1>"})
    headers_b, ws_b = _register_and_upload(client, "p3sess_b@example.com", {"index.html": "<h1>B</h1>"})
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_a).first()
    svc_a = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="web-a", host_port=45222)
    svc_b = _seed_running_service(db_session, ws_id=ws.id, user_id=ws.user_id, service_name="web-b", host_port=45223)

    # Unauthenticated request without cookie or Bearer fails 401
    assert client.get(f"/api/v1/workspaces/{ws_a}/preview/{svc_a.id}/").status_code == 401

    # Issue short-lived HttpOnly cookie scoped to svc_a
    sess_res = client.post(f"/api/v1/workspaces/{ws_a}/previews/{svc_a.id}/session", headers=headers_a)
    assert sess_res.status_code == 200, sess_res.text
    assert "ascen_preview_session" in sess_res.cookies
    cookie_val = sess_res.cookies["ascen_preview_session"]

    mock_resp = MagicMock(status_code=200, headers={"content-type": "text/html"}, content=b"<html>CSS/JS OK</html>")
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.request = AsyncMock(return_value=mock_resp)

    with patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        # Browser tab request with cookie ONLY (no Authorization header) succeeds
        r_ok = client.get(
            f"/api/v1/workspaces/{ws_a}/preview/{svc_a.id}/",
            cookies={"ascen_preview_session": cookie_val},
        )
        assert r_ok.status_code == 200
        assert b"CSS/JS OK" in r_ok.content

        # Trailing slash redirect when omitting trailing slash
        r_redir = client.get(
            f"/api/v1/workspaces/{ws_a}/preview/{svc_a.id}",
            cookies={"ascen_preview_session": cookie_val},
            follow_redirects=False,
        )
        assert r_redir.status_code == 307
        assert r_redir.headers["location"].endswith(f"/preview/{svc_a.id}/")

    # Cookie scoped to svc_a cannot access svc_b or ws_b
    assert client.get(
        f"/api/v1/workspaces/{ws_a}/preview/{svc_b.id}/",
        cookies={"ascen_preview_session": cookie_val},
    ).status_code == 401
    assert client.get(
        f"/api/v1/workspaces/{ws_b}/preview/{svc_a.id}/",
        cookies={"ascen_preview_session": cookie_val},
    ).status_code == 401

    # Stopping svc_a revokes the preview session
    with patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)):
        assert client.post(f"/api/v1/workspaces/{ws_a}/services/{svc_a.id}/stop", headers=headers_a).status_code == 200
    assert client.get(
        f"/api/v1/workspaces/{ws_a}/preview/{svc_a.id}/",
        cookies={"ascen_preview_session": cookie_val},
    ).status_code == 401


def test_unified_live_port_preview_serves_service_and_pty_fallback(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3live@example.com", {"index.html": "<h1>Unified</h1>"})
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()

    # 1. No running service and no PTY port -> 404
    assert client.post(f"/api/v1/workspaces/{ws_id}/live/5173/session", headers=headers).status_code == 404

    # 2. Active PTY terminal session forwarding 5173 -> host 65451
    fake_pty_sessions = [
        {"session_id": "pty-1", "allow_network": True, "ports": {"5173": 65451}}
    ]
    pty_html = MagicMock(
        status_code=200,
        headers={"content-type": "text/html"},
        content=b'<html><head><script type="module">import { x } from "/@react-refresh";</script></head><body>PTY</body></html>',
    )
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.request = AsyncMock(return_value=pty_html)

    with (
        patch("app.services.pty_terminal_manager.pty_terminal_manager.list_sessions", return_value=fake_pty_sessions),
        patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client),
    ):
        r_sess = client.post(f"/api/v1/workspaces/{ws_id}/live/5173/session", headers=headers)
        assert r_sess.status_code == 200
        assert r_sess.json()["preview_url"] == f"/api/v1/workspaces/{ws_id}/live/5173/"
        cookie_val = r_sess.cookies.get("ascen_preview_session")
        assert cookie_val

        r_pty = client.get(
            f"/api/v1/workspaces/{ws_id}/live/5173/",
            cookies={"ascen_preview_session": cookie_val},
        )
        assert r_pty.status_code == 200
        assert f'from "/api/v1/workspaces/{ws_id}/live/5173/@react-refresh"'.encode() in r_pty.content
        called_url = mock_client.request.call_args.kwargs["url"]
        assert called_url == "http://127.0.0.1:65451/"

        # Cross-workspace cookie scope is rejected
        assert client.get(
            f"/api/v1/workspaces/other-workspace-id/live/5173/",
            cookies={"ascen_preview_session": cookie_val},
        ).status_code == 401

        # Peer port (e.g. backend 8000) within the SAME workspace is allowed when live
        assert client.get(
            f"/api/v1/workspaces/{ws_id}/live/8000/",
            cookies={"ascen_preview_session": cookie_val},
        ).status_code == 401  # no service listening on 8000 yet

    # 3. Managed service on 5173 takes priority over PTY session, and peer backend 8000 works with same cookie
    _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="frontend", host_port=52299, container_port=5173
    )
    _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="backend", host_port=53304, container_port=8000
    )
    mock_client.request = AsyncMock(return_value=pty_html)
    with (
        patch("app.services.pty_terminal_manager.pty_terminal_manager.list_sessions", return_value=fake_pty_sessions),
        patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client),
    ):
        r_svc = client.get(
            f"/api/v1/workspaces/{ws_id}/live/5173/",
            cookies={"ascen_preview_session": cookie_val},
        )
        assert r_svc.status_code == 200
        assert mock_client.request.call_args.kwargs["url"] == "http://127.0.0.1:52299/"

        r_peer = client.get(
            f"/api/v1/workspaces/{ws_id}/live/8000/",
            cookies={"ascen_preview_session": cookie_val},
        )
        assert r_peer.status_code == 200
        assert mock_client.request.call_args.kwargs["url"] == "http://127.0.0.1:53304/"


def test_verify_preview_health_flags_fatal_vite_export_error_despite_http_200(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3viteerr@example.com", {
        "frontend/package.json": json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}),
        "frontend/src/main.jsx": "import App from './App';",
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    svc = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="frontend", subdir="frontend",
        runtime="node", host_port=45444, container_port=3000,
    )

    ok_resp = MagicMock(status_code=200)
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=ok_resp)

    vite_logs = (
        "VITE v5.4.21 ready in 580 ms\n"
        "\x1b[31m✘ [ERROR] No matching export in \"src/components/gluestack/index.jsx\" "
        "for import \"ProgressFilledTrack\"\x1b[0m\n"
    )
    with patch.object(service_manager, "check_health", new=AsyncMock(return_value={"status": "running", "health_status": "healthy"})), \
         patch.object(service_manager, "get_logs", new=AsyncMock(return_value={"id": svc.id, "status": "running", "logs": vite_logs})), \
         patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        ver = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc.id}/verify", headers=headers)

    assert ver.status_code == 200, ver.text
    vdata = ver.json()
    assert vdata["verified"] is False
    assert vdata["preview_url"] is None
    assert vdata["health_status"] == "unhealthy"
    assert "ProgressFilledTrack" in (vdata["error_message"] or "")
    assert "\x1b[" not in (vdata["error_message"] or "")


def test_ensure_preview_router_basename_matches_singular_and_plural_preview():
    import re
    from app.sandbox.universal_verifier import ensure_preview_router_basename

    updated, changed = ensure_preview_router_basename({
        "frontend/src/main.jsx": "export const r = <BrowserRouter><App /></BrowserRouter>;\n"
    })
    assert changed == ["frontend/src/main.jsx"]
    m = re.search(r"match\((/.+/)\)", updated["frontend/src/main.jsx"])
    assert m, updated["frontend/src/main.jsx"]
    py_pat = m.group(1).strip("/").replace("\\/", "/")
    assert re.match(py_pat, "/api/v1/workspaces/ws123/live/3000/")
    assert re.match(py_pat, "/api/v1/workspaces/ws123/preview/svc123/")
    assert re.match(py_pat, "/api/v1/workspaces/ws123/previews/svc123/")


def test_verify_preview_health_catches_static_export_error_even_with_clean_logs(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3staticerr@example.com", {
        "frontend/package.json": json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}),
        "frontend/src/components/ui.jsx": "export function Progress() { return <div />; }\n",
        "frontend/src/pages/Dash.jsx": (
            "import { Progress, ProgressFilledTrack } from '../components/ui';\n"
            "export default function Dash() { return <Progress><ProgressFilledTrack /></Progress>; }\n"
        ),
        "frontend/src/main.jsx": "import Dash from './pages/Dash';\nexport const x = <Dash />;\n",
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    svc = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="frontend", subdir="frontend",
        runtime="node", host_port=45445, container_port=5173,
    )
    ok_resp = MagicMock(status_code=200)
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=ok_resp)

    with patch.object(service_manager, "check_health", new=AsyncMock(return_value={"status": "running", "health_status": "healthy"})), \
         patch.object(service_manager, "get_logs", new=AsyncMock(return_value={"id": svc.id, "status": "running", "logs": "VITE v5.4.21 ready in 500 ms\n"})), \
         patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        ver = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc.id}/verify", headers=headers)

    assert ver.status_code == 200, ver.text
    vdata = ver.json()
    assert vdata["verified"] is False
    assert vdata["health_status"] == "unhealthy"
    assert vdata["preview_url"] is None
    assert "ProgressFilledTrack" in (vdata["error_message"] or "")


def test_verify_preview_health_auto_unwraps_aliased_nested_router(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3autorouter@example.com", {
        "frontend/package.json": json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0", "react-router-dom": "^6.20.0", "vite": "^5.0.0"}}),
        "frontend/src/main.jsx": (
            "import React from 'react';\n"
            "import { BrowserRouter } from 'react-router-dom';\n"
            "import App from './App';\n"
            "export const root = <BrowserRouter><App /></BrowserRouter>;\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import { BrowserRouter as Router, Routes, Route } from 'react-router-dom';\n"
            "export default function App() { return (<Router><Routes><Route path='/' element={<div>OK</div>} /></Routes></Router>); }\n"
        ),
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    svc = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="frontend", subdir="frontend",
        runtime="node", host_port=45446, container_port=5173,
    )
    ok_resp = MagicMock(status_code=200)
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=ok_resp)

    with patch.object(service_manager, "check_health", new=AsyncMock(return_value={"status": "running", "health_status": "healthy"})), \
         patch.object(service_manager, "get_logs", new=AsyncMock(return_value={"id": svc.id, "status": "running", "logs": ""})), \
         patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        ver = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc.id}/verify", headers=headers)

    assert ver.status_code == 200, ver.text
    vdata = ver.json()
    assert vdata["verified"] is True, vdata
    assert vdata["health_status"] == "healthy"

    # Confirm App.jsx was persisted without nested Router and main.jsx got preview basename
    updated_files = workspace_service.read_all_files(ws)
    app_key = "frontend/src/App.jsx" if "frontend/src/App.jsx" in updated_files else "src/App.jsx"
    main_key = "frontend/src/main.jsx" if "frontend/src/main.jsx" in updated_files else "src/main.jsx"
    assert "BrowserRouter as Router" not in updated_files[app_key]
    assert "<Router>" not in updated_files[app_key]
    assert "basename=" in updated_files[main_key]


def test_preview_proxy_forwards_app_auth_only_for_cookie_sessions(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3authfwd@example.com", {"index.html": "<h1>Auth</h1>"})
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    svc = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="frontend", subdir="frontend",
        runtime="node", host_port=45455, container_port=5173,
    )
    sess_res = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc.id}/session", headers=headers)
    assert sess_res.status_code == 200
    cookie_val = sess_res.cookies["ascen_preview_session"]

    captured_headers: list[dict] = []

    async def _fake_request(**kwargs):
        captured_headers.append({k.lower(): v for k, v in (kwargs.get("headers") or {}).items()})
        return MagicMock(status_code=200, headers={"content-type": "application/json"}, content=b"{}")

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.request = AsyncMock(side_effect=_fake_request)

    with patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        # 1. Cookie session: app's own Bearer JWT is forwarded to container
        r1 = client.get(
            f"/api/v1/workspaces/{ws_id}/preview/{svc.id}/api/cart",
            cookies={"ascen_preview_session": cookie_val},
            headers={"Authorization": "Bearer app-user-jwt-123"},
        )
        assert r1.status_code == 200
        assert captured_headers[0].get("authorization") == "Bearer app-user-jwt-123"

        # 2. Ascen Bearer JWT without preview cookie: Ascen's JWT is NEVER forwarded
        client.cookies.clear()
        r2 = client.get(
            f"/api/v1/workspaces/{ws_id}/preview/{svc.id}/api/cart",
            headers=headers,
        )
        assert r2.status_code == 200
        assert "authorization" not in captured_headers[1]


def test_verify_preview_health_flags_vite_proxy_econnrefused_when_backend_running(client, db_session):
    headers, ws_id = _register_and_upload(client, "p3proxyerr@example.com", {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"^18.3.1"}}',
        "frontend/src/main.jsx": "export const ok = true;\n",
    })
    ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.id == ws_id).first()
    _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="backend", subdir="backend",
        runtime="python", host_port=45460, container_port=8000,
    )
    fe_svc = _seed_running_service(
        db_session, ws_id=ws.id, user_id=ws.user_id, service_name="frontend", subdir="frontend",
        runtime="node", host_port=45461, container_port=3000,
    )
    ok_resp = MagicMock(status_code=200)
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=ok_resp)

    vite_logs = "12:20:05 PM [vite] http proxy error: /api/auth/login\nAggregateError [ECONNREFUSED]:\n"
    with patch.object(service_manager, "check_health", new=AsyncMock(return_value={"status": "running", "health_status": "healthy"})), \
         patch.object(service_manager, "get_logs", new=AsyncMock(return_value={"id": fe_svc.id, "status": "running", "logs": vite_logs})), \
         patch("app.sandbox.preview_manager.httpx.AsyncClient", return_value=mock_client):
        ver = client.post(f"/api/v1/workspaces/{ws_id}/previews/{fe_svc.id}/verify", headers=headers)

    assert ver.status_code == 200, ver.text
    vdata = ver.json()
    assert vdata["verified"] is False
    assert vdata["health_status"] == "unhealthy"
    assert "VITE_API_PROXY_TARGET" in (vdata.get("error_message") or "")
