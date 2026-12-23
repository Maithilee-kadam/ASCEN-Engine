from tests.conftest import register_and_login


def test_health_endpoints(client):
    r1 = client.get("/health")
    assert r1.status_code == 200
    assert r1.json()["status"] == "ok"
    assert r1.json()["database"] == "connected"
    assert r1.json()["ai_configured"] is False

    r2 = client.get("/api/v1/health")
    assert r2.status_code == 200
    assert r2.json()["service"] == "ASCEN Engine"


def test_validation_error_is_safe(client):
    resp = client.post("/api/v1/auth/register", json={"email": "not-an-email"})
    assert resp.status_code == 422
    assert "error" in resp.json()
    assert "Traceback" not in resp.text


def test_projects_crud(client):
    headers, _ = register_and_login(client)

    create = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"name": "Website Redesign", "description": "Plan new landing page"},
    )
    assert create.status_code == 201
    proj_id = create.json()["id"]

    listing = client.get("/api/v1/projects", headers=headers)
    assert listing.status_code == 200
    assert any(p["id"] == proj_id for p in listing.json())

    updated = client.patch(
        f"/api/v1/projects/{proj_id}",
        headers=headers,
        json={"status": "completed"},
    )
    assert updated.status_code == 200
    assert updated.json()["status"] == "completed"

    deleted = client.delete(f"/api/v1/projects/{proj_id}", headers=headers)
    assert deleted.status_code == 204


def test_conversations_crud(client):
    headers, _ = register_and_login(client)

    created = client.post(
        "/api/v1/conversations",
        headers=headers,
        json={"title": "Planning Chat"},
    )
    assert created.status_code == 201
    conv_id = created.json()["id"]

    renamed = client.patch(
        f"/api/v1/conversations/{conv_id}",
        headers=headers,
        json={"title": "Updated Chat"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Updated Chat"

    detail = client.get(f"/api/v1/conversations/{conv_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["messages"] == []

    assert client.delete(f"/api/v1/conversations/{conv_id}", headers=headers).status_code == 204


def test_tasks_crud_and_status(client):
    headers, _ = register_and_login(client)

    created = client.post(
        "/api/v1/tasks",
        headers=headers,
        json={"title": "Write spec", "description": "Draft initial spec", "priority": 1},
    )
    assert created.status_code == 201
    task_id = created.json()["id"]
    assert created.json()["status"] == "pending"

    detail = client.get(f"/api/v1/tasks/{task_id}", headers=headers)
    assert detail.status_code == 200
    assert len(detail.json()["history"]) >= 1

    cancelled = client.post(f"/api/v1/tasks/{task_id}/cancel", headers=headers)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    assert client.delete(f"/api/v1/tasks/{task_id}", headers=headers).status_code == 204
