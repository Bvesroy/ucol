"""Comprehensive end-to-end tests for the Phase 1 Personal AI Agent backend."""

from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.task import Task


def _create_task(
    client: TestClient,
    auth_headers: dict[str, str],
    *,
    external_user_id: str = "user-1",
    input_text: str = "Plan a trip to Tokyo",
    idempotency_key: str | None = None,
) -> dict:
    payload: dict[str, str] = {
        "source": "telegram",
        "external_user_id": external_user_id,
        "input_text": input_text,
    }
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    resp = client.post("/api/v1/tasks", headers=auth_headers, json=payload)
    assert resp.status_code == 201
    return resp.json()


# 1. Database initialization & persistence
def test_database_initialization_and_persistence(tmp_path: Path) -> None:
    """Tables are created and task records persist across independent sessions."""
    db_path = tmp_path / "persistence.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    try:
        Base.metadata.create_all(bind=engine)
        inspector = inspect(engine)
        assert {"tasks", "task_events"}.issubset(set(inspector.get_table_names()))

        SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        with SessionFactory() as session_write:
            task = Task(
                source="telegram",
                external_user_id="persist-user",
                input_text="Check persistence",
                status="received",
            )
            session_write.add(task)
            session_write.commit()
            task_id = task.id

        with SessionFactory() as session_read:
            loaded = session_read.get(Task, task_id)
            assert loaded is not None
            assert loaded.external_user_id == "persist-user"
            assert loaded.input_text == "Check persistence"
            assert loaded.status == "received"
    finally:
        engine.dispose()


# 2. Task creation (201) & duplicate idempotency_key handling (200, no duplicate row)
def test_task_creation_and_idempotency_key(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """Creating a task returns 201; repeating with same idempotency_key returns 200 without duplicating."""
    payload = {
        "source": "telegram",
        "external_user_id": "idem-user",
        "input_text": "Create weekly schedule",
        "idempotency_key": "idem-key-001",
    }
    first = client.post("/api/v1/tasks", headers=auth_headers, json=payload)
    assert first.status_code == 201
    first_body = first.json()
    assert first_body["status"] == "received"
    assert first_body["idempotency_key"] == "idem-key-001"

    duplicate = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={**payload, "input_text": "Different retry text"},
    )
    assert duplicate.status_code == 200
    dup_body = duplicate.json()
    assert dup_body["id"] == first_body["id"]
    assert dup_body["input_text"] == "Create weekly schedule"

    listed = client.get(
        "/api/v1/tasks?external_user_id=idem-user", headers=auth_headers
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 1


# 3. Task retrieval & 404 on unknown ID
def test_task_retrieval_and_404(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """GET /api/v1/tasks/{task_id} returns the task or 404 with error envelope."""
    created = _create_task(client, auth_headers, external_user_id="get-user")

    found = client.get(f"/api/v1/tasks/{created['id']}", headers=auth_headers)
    assert found.status_code == 200
    assert found.json()["id"] == created["id"]

    missing = client.get(
        "/api/v1/tasks/00000000-0000-0000-0000-000000000000",
        headers=auth_headers,
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "task_not_found"


# 4. Task filtering (external_user_id, status, limit)
def test_task_filtering_and_limit(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """GET /api/v1/tasks supports filtering by external_user_id, status, and limit."""
    t1 = _create_task(client, auth_headers, external_user_id="alice", input_text="A1")
    t2 = _create_task(client, auth_headers, external_user_id="alice", input_text="A2")
    _create_task(client, auth_headers, external_user_id="bob", input_text="B1")

    client.post(
        f"/api/v1/tasks/{t2['id']}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )

    alice_tasks = client.get(
        "/api/v1/tasks?external_user_id=alice", headers=auth_headers
    )
    assert alice_tasks.status_code == 200
    assert {t["id"] for t in alice_tasks.json()} == {t1["id"], t2["id"]}

    alice_planning = client.get(
        "/api/v1/tasks?external_user_id=alice&status=planning",
        headers=auth_headers,
    )
    assert alice_planning.status_code == 200
    assert [t["id"] for t in alice_planning.json()] == [t2["id"]]

    limited = client.get("/api/v1/tasks?limit=2", headers=auth_headers)
    assert limited.status_code == 200
    assert len(limited.json()) == 2


# 5. Valid state transitions & repeated identical transition handling
def test_valid_transitions_and_idempotent_repeats(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """received -> planning -> reviewing -> planned succeeds, and active -> failed works."""
    task = _create_task(client, auth_headers)
    tid = task["id"]

    # received -> planning (and repeat)
    r1 = client.post(
        f"/api/v1/tasks/{tid}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "planning"

    r1_repeat = client.post(
        f"/api/v1/tasks/{tid}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )
    assert r1_repeat.status_code == 200
    assert r1_repeat.json()["status"] == "planning"

    # planning -> reviewing (and repeat)
    r2 = client.post(
        f"/api/v1/tasks/{tid}/transition",
        headers=auth_headers,
        json={"to_status": "reviewing"},
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "reviewing"

    r2_repeat = client.post(
        f"/api/v1/tasks/{tid}/transition",
        headers=auth_headers,
        json={"to_status": "reviewing"},
    )
    assert r2_repeat.status_code == 200
    assert r2_repeat.json()["status"] == "reviewing"

    # reviewing -> planned via /plan
    r3 = client.post(
        f"/api/v1/tasks/{tid}/plan",
        headers=auth_headers,
        json={"plan": {"steps": ["step 1"]}, "review": {"approved": True}},
    )
    assert r3.status_code == 200
    assert r3.json()["status"] == "planned"

    # Active -> failed from received, planning, and reviewing
    for steps in ([], ["planning"], ["planning", "reviewing"]):
        t = _create_task(client, auth_headers)
        for s in steps:
            assert (
                client.post(
                    f"/api/v1/tasks/{t['id']}/transition",
                    headers=auth_headers,
                    json={"to_status": s},
                ).status_code
                == 200
            )
        f_resp = client.post(
            f"/api/v1/tasks/{t['id']}/transition",
            headers=auth_headers,
            json={"to_status": "failed", "message": "Aborted"},
        )
        assert f_resp.status_code == 200
        assert f_resp.json()["status"] == "failed"


# 6. Invalid state transitions rejected with 409
def test_invalid_state_transitions_rejected_409(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """Invalid transitions (received->planned, planned->failed, failed->planning, etc.) return 409."""
    # received -> planned
    t1 = _create_task(client, auth_headers)
    assert (
        client.post(
            f"/api/v1/tasks/{t1['id']}/transition",
            headers=auth_headers,
            json={"to_status": "planned"},
        ).status_code
        == 409
    )

    # planned -> failed & planned -> planning
    t2 = _create_task(client, auth_headers)
    client.post(
        f"/api/v1/tasks/{t2['id']}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )
    client.post(
        f"/api/v1/tasks/{t2['id']}/transition",
        headers=auth_headers,
        json={"to_status": "reviewing"},
    )
    client.post(
        f"/api/v1/tasks/{t2['id']}/plan",
        headers=auth_headers,
        json={"plan": {"steps": ["s1"]}, "review": {"approved": True}},
    )
    assert (
        client.post(
            f"/api/v1/tasks/{t2['id']}/transition",
            headers=auth_headers,
            json={"to_status": "failed"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/tasks/{t2['id']}/transition",
            headers=auth_headers,
            json={"to_status": "planning"},
        ).status_code
        == 409
    )

    # failed -> planning
    t3 = _create_task(client, auth_headers)
    client.post(
        f"/api/v1/tasks/{t3['id']}/fail",
        headers=auth_headers,
        json={"error_code": "ERR_INIT", "message": "Boom"},
    )
    assert (
        client.post(
            f"/api/v1/tasks/{t3['id']}/transition",
            headers=auth_headers,
            json={"to_status": "planning"},
        ).status_code
        == 409
    )


# 7. Plan and review persistence
def test_plan_and_review_persistence_only_in_reviewing(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST /plan only succeeds in reviewing, atomically saves plan+review, sets planned, appends event."""
    t = _create_task(client, auth_headers)
    tid = t["id"]
    body = {
        "plan": {"goal": "Ship v1", "steps": ["Design", "Build", "Verify"]},
        "review": {"approved": True, "risks": []},
    }

    # Rejected in received
    assert (
        client.post(f"/api/v1/tasks/{tid}/plan", headers=auth_headers, json=body).status_code
        == 409
    )

    # Rejected in planning
    client.post(
        f"/api/v1/tasks/{tid}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )
    assert (
        client.post(f"/api/v1/tasks/{tid}/plan", headers=auth_headers, json=body).status_code
        == 409
    )

    # Move to reviewing -> empty dicts rejected with 422
    client.post(
        f"/api/v1/tasks/{tid}/transition",
        headers=auth_headers,
        json={"to_status": "reviewing"},
    )
    assert (
        client.post(
            f"/api/v1/tasks/{tid}/plan",
            headers=auth_headers,
            json={"plan": {}, "review": {"ok": True}},
        ).status_code
        == 422
    )

    # Valid /plan in reviewing
    resp = client.post(f"/api/v1/tasks/{tid}/plan", headers=auth_headers, json=body)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "planned"
    assert data["plan"] == body["plan"]
    assert data["review"] == body["review"]

    events = client.get(f"/api/v1/tasks/{tid}/events", headers=auth_headers).json()
    assert any(ev["event_type"] == "plan_stored" for ev in events)


# 8. Event recording & chronological retrieval
def test_event_recording_and_chronological_retrieval(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST/GET /api/v1/tasks/{task_id}/events records events and returns them chronologically."""
    t = _create_task(client, auth_headers)
    tid = t["id"]

    ev1 = client.post(
        f"/api/v1/tasks/{tid}/events",
        headers=auth_headers,
        json={"event_type": "step_one", "message": "First event", "data": {"idx": 1}},
    )
    assert ev1.status_code == 201

    ev2 = client.post(
        f"/api/v1/tasks/{tid}/events",
        headers=auth_headers,
        json={"event_type": "step_two", "message": "Second event", "data": {"idx": 2}},
    )
    assert ev2.status_code == 201

    events_resp = client.get(f"/api/v1/tasks/{tid}/events", headers=auth_headers)
    assert events_resp.status_code == 200
    events = events_resp.json()
    types = [e["event_type"] for e in events]
    assert types == ["task_created", "step_one", "step_two"]
    timestamps = [e["created_at"] for e in events]
    assert timestamps == sorted(timestamps)

    missing_events = client.get(
        "/api/v1/tasks/00000000-0000-0000-0000-000000000000/events",
        headers=auth_headers,
    )
    assert missing_events.status_code == 404


# 9. Failure handling
def test_fail_task_endpoint(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST /api/v1/tasks/{task_id}/fail marks task failed, stores error, and appends task_failed."""
    t = _create_task(client, auth_headers)
    tid = t["id"]

    fail_payload = {"error_code": "LLM_UNAVAILABLE", "message": "Upstream timeout"}
    resp = client.post(
        f"/api/v1/tasks/{tid}/fail", headers=auth_headers, json=fail_payload
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["error"] == fail_payload

    # Idempotent repeat with identical error succeeds
    repeat = client.post(
        f"/api/v1/tasks/{tid}/fail", headers=auth_headers, json=fail_payload
    )
    assert repeat.status_code == 200

    # Different error on already-failed task returns 409
    conflict = client.post(
        f"/api/v1/tasks/{tid}/fail",
        headers=auth_headers,
        json={"error_code": "OTHER_ERR", "message": "Different"},
    )
    assert conflict.status_code == 409

    events = client.get(f"/api/v1/tasks/{tid}/events", headers=auth_headers).json()
    assert any(ev["event_type"] == "task_failed" for ev in events)


# 10. API authentication
def test_api_authentication_enforcement(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """Missing or invalid Bearer token returns 401; valid Bearer token succeeds."""
    assert client.get("/api/v1/tasks").status_code == 401
    assert (
        client.get(
            "/api/v1/tasks", headers={"Authorization": "Bearer invalid-token"}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/v1/tasks", headers={"Authorization": "Basic dXNlcjpwYXNz"}
        ).status_code
        == 401
    )
    assert client.get("/api/v1/tasks", headers=auth_headers).status_code == 200


# 11. Public health endpoint
def test_public_health_endpoint(client: TestClient) -> None:
    """GET /health requires no authentication and returns 200 with DB status."""
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "connected"}
