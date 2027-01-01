"""Live Docker integration test for Phase 3 Universal Project Preview.

Runs against the real local Docker daemon (requires `node:20-alpine` locally).
"""

import io
import json
import zipfile

import pytest

from app.sandbox.docker_runner import docker_runner


def test_live_docker_node_app_preview_lifecycle(client):
    avail = docker_runner.detect_availability()
    if not avail.get("available"):
        pytest.skip(f"Docker daemon unavailable: {avail.get('reason')}")
    local_imgs = docker_runner.list_local_images() or set()
    if "node:20-alpine" not in local_imgs:
        pytest.skip("node:20-alpine image not present locally")

    # Register User A and User B
    reg_a = client.post("/api/v1/auth/register", json={
        "email": "live_p3_a@example.com",
        "password": "StrongPassword123!",
        "full_name": "Live A",
    })
    assert reg_a.status_code in (200, 201), reg_a.text
    headers_a = {"Authorization": f"Bearer {reg_a.json()['access_token']}"}

    reg_b = client.post("/api/v1/auth/register", json={
        "email": "live_p3_b@example.com",
        "password": "StrongPassword123!",
        "full_name": "Live B",
    })
    assert reg_b.status_code in (200, 201), reg_b.text
    headers_b = {"Authorization": f"Bearer {reg_b.json()['access_token']}"}

    # Upload a Node/Vite-style web app serving HTML + relative CSS + relative JS
    server_js = (
        "const http = require('http');\n"
        "const server = http.createServer((req, res) => {\n"
        "  if (req.url === '/assets/app.css') {\n"
        "    res.writeHead(200, {'Content-Type': 'text/css'});\n"
        "    return res.end('body { color: #111; }');\n"
        "  }\n"
        "  if (req.url === '/assets/app.js') {\n"
        "    res.writeHead(200, {'Content-Type': 'application/javascript'});\n"
        "    return res.end('window.__APP_LOADED__ = true;');\n"
        "  }\n"
        "  res.writeHead(200, {'Content-Type': 'text/html'});\n"
        "  res.end('<!doctype html><html><head><link rel=\"stylesheet\" href=\"assets/app.css\"></head>"
        "<body><h1>Live Vite-Style Preview</h1><script src=\"assets/app.js\"></script></body></html>');\n"
        "});\n"
        "server.listen(5173, '0.0.0.0');\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("package.json", json.dumps({
            "name": "live-preview-app",
            "scripts": {"dev": "node server.js"},
            "dependencies": {"react": "^18.2.0", "vite": "^5.4.0"},
        }))
        zf.writestr("server.js", server_js)
    buf.seek(0)

    up = client.post(
        "/api/v1/workspaces/upload-zip",
        files={"file": ("live-app.zip", buf.getvalue(), "application/zip")},
        headers=headers_a,
    )
    assert up.status_code == 201, up.text
    ws_id = up.json()["id"]

    svc_id = None
    try:
        # 1. Step 1: Request approval
        s1 = client.post(
            f"/api/v1/workspaces/{ws_id}/services/start",
            json={
                "service_name": "web",
                "runtime": "node",
                "command": "node server.js",
                "container_port": 5173,
                "allow_inter_service_network": True,
                "allow_outbound_network": True,
                "allow_loopback_preview": True,
                "approved": False,
            },
            headers=headers_a,
        )
        assert s1.status_code == 200, s1.text
        svc_id = s1.json()["id"]

        # 2. Step 2: Approve & start real isolated container
        s2 = client.post(
            f"/api/v1/workspaces/{ws_id}/services/start",
            json={
                "service_name": "web",
                "runtime": "node",
                "command": "node server.js",
                "container_port": 5173,
                "allow_inter_service_network": True,
                "allow_outbound_network": True,
                "allow_loopback_preview": True,
                "approved": True,
                "approval_service_id": svc_id,
                "command_hash": s1.json()["command_hash"],
            },
            headers=headers_a,
        )
        assert s2.status_code == 200, s2.text
        assert s2.json()["status"] == "running", f"Start failed: {s2.json().get('error_message')}"
        assert s2.json()["health_status"] == "healthy", s2.json()

        # 3. Verify preview health
        ver = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc_id}/verify", headers=headers_a)
        assert ver.status_code == 200, ver.text
        vdata = ver.json()
        assert vdata["verified"] is True, f"Verify failed: {vdata}"
        assert vdata["http_status"] == 200
        assert vdata["preview_url"] == f"/api/v1/workspaces/{ws_id}/preview/{svc_id}/"

        # 4. Issue short-lived HttpOnly preview session cookie & load HTML + relative CSS + JS without Bearer header
        sess = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc_id}/session", headers=headers_a)
        assert sess.status_code == 200, sess.text
        cookie_val = sess.cookies["ascen_preview_session"]

        html_r = client.get(vdata["preview_url"], cookies={"ascen_preview_session": cookie_val})
        assert html_r.status_code == 200
        assert b"Live Vite-Style Preview" in html_r.content

        css_r = client.get(f"{vdata['preview_url']}assets/app.css", cookies={"ascen_preview_session": cookie_val})
        assert css_r.status_code == 200
        assert b"color: #111" in css_r.content

        js_r = client.get(f"{vdata['preview_url']}assets/app.js", cookies={"ascen_preview_session": cookie_val})
        assert js_r.status_code == 200
        assert b"__APP_LOADED__" in js_r.content

        # 5. Unauthorized access (User B and unauthenticated client without cookie)
        assert client.get(vdata["preview_url"], headers=headers_b).status_code == 404
        client.cookies.clear()
        assert client.get(vdata["preview_url"]).status_code == 401

        # 6. Restart service & re-verify
        rst = client.post(f"/api/v1/workspaces/{ws_id}/services/{svc_id}/restart", headers=headers_a)
        assert rst.status_code == 200, rst.text
        assert rst.json()["status"] == "running", f"Restart failed: {rst.json().get('error_message')}"
        ver2 = client.post(f"/api/v1/workspaces/{ws_id}/previews/{svc_id}/verify", headers=headers_a)
        assert ver2.status_code == 200 and ver2.json()["verified"] is True

        # 7. Stop service -> preview invalidated immediately
        stp = client.post(f"/api/v1/workspaces/{ws_id}/services/{svc_id}/stop", headers=headers_a)
        assert stp.status_code == 200
        assert stp.json()["status"] == "stopped"
        assert client.get(vdata["preview_url"], cookies={"ascen_preview_session": cookie_val}).status_code == 401
        assert client.get(vdata["preview_url"], headers=headers_a).status_code == 400
    finally:
        # 8. Cleanup container and workspace-scoped network
        clean = client.post(f"/api/v1/workspaces/{ws_id}/services/cleanup", headers=headers_a)
        assert clean.status_code == 200
