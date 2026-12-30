import uuid

from fastapi.testclient import TestClient


def test_create_task_success(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST /api/v1/tasks creates a task in received state."""
    payload = {
        "source": "telegram",
        "external_user_id": "tg-100",
        "input_text": "Design a workout plan for 3 days a week",
        "idempotency_key": "idem-create-1",
    }
    resp = client.post("/api/v1/tasks", headers=auth_headers, json=payload)
    assert resp.status_code == 201
    data = resp.json()
    assert data["source"] == "telegram"
    assert data["external_user_id"] == "tg-100"
    assert data["input_text"] == payload["input_text"]
    assert data["status"] == "received"
    assert data["plan"] is None
    assert data["review"] is None
    assert data["error"] is None
    assert "id" in data
    assert "created_at" in data
    assert "updated_at" in data


def test_create_task_oversized_input_returns_422(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST /api/v1/tasks rejects input_text exceeding MAX_INPUT_LENGTH (10000)."""
    payload = {
        "source": "telegram",
        "external_user_id": "tg-101",
        "input_text": "x" * 10001,
    }
    resp = client.post("/api/v1/tasks", headers=auth_headers, json=payload)
    assert resp.status_code == 422


def test_create_task_duplicate_idempotency_key_returns_existing(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """Repeated POST with the same idempotency_key returns the original task."""
    payload = {
        "source": "telegram",
        "external_user_id": "tg-102",
        "input_text": "First request",
        "idempotency_key": "idem-dup-42",
    }
    first = client.post("/api/v1/tasks", headers=auth_headers, json=payload)
    assert first.status_code == 201
    first_data = first.json()

    second_payload = {
        "source": "telegram",
        "external_user_id": "tg-102",
        "input_text": "Retried request",
        "idempotency_key": "idem-dup-42",
    }
    second = client.post("/api/v1/tasks", headers=auth_headers, json=second_payload)
    assert second.status_code in (200, 201)
    second_data = second.json()
    assert second_data["id"] == first_data["id"]
    assert second_data["input_text"] == "First request"

    listed = client.get(
        "/api/v1/tasks?external_user_id=tg-102", headers=auth_headers
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 1


def test_get_task_and_404_on_missing(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """GET /api/v1/tasks/{task_id} returns task or 404 when missing."""
    created = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "tg-103",
            "input_text": "Fetch me",
        },
    ).json()

    found = client.get(f"/api/v1/tasks/{created['id']}", headers=auth_headers)
    assert found.status_code == 200
    assert found.json()["id"] == created["id"]

    missing_id = str(uuid.uuid4())
    missing = client.get(f"/api/v1/tasks/{missing_id}", headers=auth_headers)
    assert missing.status_code == 404


def test_list_tasks_filtering_and_limit(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """GET /api/v1/tasks filters by external_user_id, status, and respects limit."""
    t1 = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "user-a",
            "input_text": "Task A1",
        },
    ).json()
    t2 = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "user-a",
            "input_text": "Task A2",
        },
    ).json()
    t3 = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "user-b",
            "input_text": "Task B1",
        },
    ).json()

    # Move t2 to planning
    client.post(
        f"/api/v1/tasks/{t2['id']}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )

    user_a_resp = client.get(
        "/api/v1/tasks?external_user_id=user-a", headers=auth_headers
    )
    assert user_a_resp.status_code == 200
    user_a_ids = {t["id"] for t in user_a_resp.json()}
    assert user_a_ids == {t1["id"], t2["id"]}

    planning_resp = client.get(
        "/api/v1/tasks?external_user_id=user-a&status=planning",
        headers=auth_headers,
    )
    assert planning_resp.status_code == 200
    assert [t["id"] for t in planning_resp.json()] == [t2["id"]]

    limited_resp = client.get("/api/v1/tasks?limit=2", headers=auth_headers)
    assert limited_resp.status_code == 200
    assert len(limited_resp.json()) == 2
    assert t3["id"] not in {t["id"] for t in planning_resp.json()}
