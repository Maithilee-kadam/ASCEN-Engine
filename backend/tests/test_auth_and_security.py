import io
from tests.conftest import register_and_login


def test_auth_lifecycle(client):
    headers, _ = register_and_login(client, "user1@example.com", "User One")

    # Duplicate register blocked
    dup = client.post(
        "/api/v1/auth/register",
        json={"email": "user1@example.com", "full_name": "Dup", "password": "SecurePassword123!"},
    )
    assert dup.status_code == 400

    # Wrong password rejected
    bad_login = client.post(
        "/api/v1/auth/login",
        json={"email": "user1@example.com", "password": "WrongPassword"},
    )
    assert bad_login.status_code == 401

    # Valid login works
    good_login = client.post(
        "/api/v1/auth/login",
        json={"email": "user1@example.com", "password": "SecurePassword123!"},
    )
    assert good_login.status_code == 200
    assert "access_token" in good_login.json()

    # Protected /me works
    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["email"] == "user1@example.com"
    assert "password_hash" not in me.json()


def test_unauthorized_and_invalid_tokens(client):
    for path in ["/api/v1/auth/me", "/api/v1/projects", "/api/v1/conversations", "/api/v1/tasks"]:
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer invalid.jwt.token"}).status_code == 401


def test_user_data_isolation(client):
    headers_a, _ = register_and_login(client, "alice@example.com", "Alice")
    headers_b, _ = register_and_login(client, "bob@example.com", "Bob")

    proj = client.post(
        "/api/v1/projects",
        headers=headers_a,
        json={"name": "Alice Secret Project"},
    ).json()

    # Bob cannot read or delete Alice's project
    assert client.get(f"/api/v1/projects/{proj['id']}", headers=headers_b).status_code == 404
    assert client.delete(f"/api/v1/projects/{proj['id']}", headers=headers_b).status_code == 404

    conv = client.post(
        "/api/v1/conversations",
        headers=headers_a,
        json={"title": "Alice Private Chat"},
    ).json()
    assert client.get(f"/api/v1/conversations/{conv['id']}", headers=headers_b).status_code == 404


def test_file_upload_security(client):
    headers, _ = register_and_login(client)

    # Dangerous extension rejected
    exe = client.post(
        "/api/v1/files/upload",
        headers=headers,
        files={"file": ("malware.exe", io.BytesIO(b"MZ1234"), "application/octet-stream")},
    )
    assert exe.status_code == 400

    # Fake PDF (bad magic bytes) rejected
    fake_pdf = client.post(
        "/api/v1/files/upload",
        headers=headers,
        files={"file": ("fake.pdf", io.BytesIO(b"not a real pdf"), "application/pdf")},
    )
    assert fake_pdf.status_code == 400

    # Valid text file succeeds and extracts preview
    valid = client.post(
        "/api/v1/files/upload",
        headers=headers,
        files={"file": ("notes.txt", io.BytesIO(b"Hello ASCEN Engine document!"), "text/plain")},
    )
    assert valid.status_code == 201
    assert "Hello ASCEN Engine" in (valid.json()["extracted_preview"] or "")


def test_no_model_or_key_exposure_in_settings_and_missing_creds(client):
    headers, _ = register_and_login(client)

    status_resp = client.get("/api/v1/settings/status", headers=headers)
    assert status_resp.status_code == 200
    body = status_resp.text.lower()
    for forbidden in ["openrouter", "gemini", "huggingface", "cohere", "llama", "deepseek", "api_key"]:
        assert forbidden not in body

    # Chat with no API keys returns honest configuration error (never fake AI text)
    conv = client.post("/api/v1/conversations", headers=headers, json={}).json()
    msg_resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Hello, explain quantum computing."},
    )
    assert msg_resp.status_code == 200
    assistant = msg_resp.json()["assistant_message"]
    assert assistant["status"] == "failed"
    assert assistant["content"] == ""
    assert "not configured" in (assistant["error_message"] or "").lower()


def test_jwt_refresh_rotation_expiry_logout_and_revocation(client, db_session):
    from datetime import timedelta
    from app.security.auth import create_access_token, create_refresh_token, store_refresh_session

    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "jwtflow@example.com", "full_name": "JWT Flow", "password": "SecurePassword123!"},
    )
    assert reg.status_code == 201
    tokens = reg.json()
    access = tokens["access_token"]
    refresh = tokens["refresh_token"]
    user_id = tokens["user"]["id"]
    assert access and refresh

    # 1. Valid access token works on protected endpoints
    h_ok = {"Authorization": f"Bearer {access}"}
    conv = client.post("/api/v1/conversations", json={"title": "Auth Conv"}, headers=h_ok)
    assert conv.status_code == 201
    conv_id = conv.json()["id"]
    assert client.get(f"/api/v1/conversations/{conv_id}/status", headers=h_ok).status_code == 200

    # 2. Refresh token rejected as Bearer access token, access token rejected on /refresh
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {refresh}"}).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": access}).status_code == 401

    # 3. Expired access token returns 401 session expired message
    expired_access = create_access_token(subject=user_id, expires_delta=timedelta(seconds=-10))
    r_exp = client.get("/api/v1/conversations", headers={"Authorization": f"Bearer {expired_access}"})
    assert r_exp.status_code == 401
    assert "expired" in r_exp.json()["message"].lower()

    # 4. Valid refresh token rotates — new tokens work, old refresh token cannot be reused
    r_ref = client.post("/api/v1/auth/refresh", json={"refresh_token": refresh})
    assert r_ref.status_code == 200
    new_access = r_ref.json()["access_token"]
    new_refresh = r_ref.json()["refresh_token"]
    assert new_access != access and new_refresh != refresh
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": refresh}).status_code == 401
    assert client.get("/api/v1/conversations", headers={"Authorization": f"Bearer {new_access}"}).status_code == 200

    # 5. Expired refresh token rejected cleanly
    exp_ref, exp_jti, exp_dt = create_refresh_token(subject=user_id, expires_delta=timedelta(seconds=-10))
    store_refresh_session(db_session, user_id, exp_jti, exp_dt)
    r_exp_ref = client.post("/api/v1/auth/refresh", json={"refresh_token": exp_ref})
    assert r_exp_ref.status_code == 401
    assert "expired" in r_exp_ref.json()["message"].lower()

    # 6. Logout revokes BOTH access and refresh tokens immediately
    r_out = client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {new_access}"},
        json={"refresh_token": new_refresh},
    )
    assert r_out.status_code == 200
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_access}"}).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": new_refresh}).status_code == 401

    # 7. Re-login issues fresh session; password change revokes all prior refresh tokens
    relogin = client.post(
        "/api/v1/auth/login",
        json={"email": "jwtflow@example.com", "password": "SecurePassword123!"},
    ).json()
    r_cp = client.post(
        "/api/v1/auth/change-password",
        headers={"Authorization": f"Bearer {relogin['access_token']}"},
        json={"current_password": "SecurePassword123!", "new_password": "BrandNewPassword456!"},
    )
    assert r_cp.status_code == 200
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": relogin["refresh_token"]}).status_code == 401


def test_websocket_auth_rejects_expired_and_accepts_refreshed(client):
    from datetime import timedelta
    from starlette.websockets import WebSocketDisconnect
    from app.security.auth import create_access_token

    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "wsauth@example.com", "full_name": "WS Auth", "password": "SecurePassword123!"},
    ).json()
    user_id = reg["user"]["id"]
    expired = create_access_token(subject=user_id, expires_delta=timedelta(seconds=-5))

    # Expired token closed with 4401
    try:
        with client.websocket_connect(f"/ws/tasks?token={expired}") as ws:
            ws.receive_text()
            raise AssertionError("Expired WS token should have been rejected")
    except WebSocketDisconnect as exc:
        assert exc.code == 4401

    # Refreshed token accepted
    ref = client.post("/api/v1/auth/refresh", json={"refresh_token": reg["refresh_token"]}).json()
    with client.websocket_connect(f"/ws/tasks?token={ref['access_token']}") as ws:
        ws.send_text("ping")


def test_secret_redaction_filter_masks_query_tokens_and_jwts():
    import logging
    from app.core.logging import SecretRedactionFilter

    f = SecretRedactionFilter()
    fake_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTYifQ.signaturepart_12345"
    rec = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "",
        0,
        'WebSocket /ws/tasks?token=%s [accepted] Authorization: Bearer %s',
        (fake_jwt, fake_jwt),
        None,
    )
    assert f.filter(rec) is True
    rendered = rec.getMessage()
    assert fake_jwt not in rendered
    assert "token=[REDACTED]" in rendered
    assert "Bearer [REDACTED]" in rendered
