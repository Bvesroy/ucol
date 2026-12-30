import pytest
from fastapi.testclient import TestClient


def _create_task(client: TestClient, auth_headers: dict[str, str], text: str = "Test task") -> dict:
    resp = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "tg-state-user",
            "input_text": text,
        },
    )
    assert resp.status_code == 201
    return resp.json()


def test_valid_state_transitions_and_idempotent_repeat(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """received -> planning -> reviewing succeeds and repeated identical transitions are safe."""
    task = _create_task(client, auth_headers)
    task_id = task["id"]

    to_planning = client.post(
        f"/api/v1/tasks/{task_id}/transition",
        headers=auth_headers,
        json={"to_status": "planning", "message": "Planner started"},
    )
    assert to_planning.status_code == 200
    assert to_planning.json()["status"] == "planning"

    # Repeated identical transition should be safe (no 409/500)
    repeat_planning = client.post(
        f"/api/v1/tasks/{task_id}/transition",
        headers=auth_headers,
        json={"to_status": "planning", "message": "Idempotent retry"},
    )
    assert repeat_planning.status_code == 200
    assert repeat_planning.json()["status"] == "planning"

    to_reviewing = client.post(
        f"/api/v1/tasks/{task_id}/transition",
        headers=auth_headers,
        json={"to_status": "reviewing", "message": "Review started"},
    )
    assert to_reviewing.status_code == 200
    assert to_reviewing.json()["status"] == "reviewing"


@pytest.mark.parametrize(
    ("setup_steps", "invalid_target"),
    [
        ([], "planned"),
        ([], "reviewing"),
        (["planning"], "planned"),
        (["planning", "reviewing"], "planned"),
    ],
)
def test_invalid_transitions_and_direct_planned_rejected_with_409(
    client: TestClient,
    auth_headers: dict[str, str],
    setup_steps: list[str],
    invalid_target: str,
) -> None:
    """Invalid transitions and transitioning to planned without /plan return 409 Conflict."""
    task = _create_task(client, auth_headers)
    task_id = task["id"]

    for step in setup_steps:
        r = client.post(
            f"/api/v1/tasks/{task_id}/transition",
            headers=auth_headers,
            json={"to_status": step},
        )
        assert r.status_code == 200

    bad = client.post(
        f"/api/v1/tasks/{task_id}/transition",
        headers=auth_headers,
        json={"to_status": invalid_target},
    )
    assert bad.status_code == 409


def test_planned_to_planning_rejected_with_409(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """A planned task cannot transition back to planning."""
    task = _create_task(client, auth_headers)
    task_id = task["id"]

    assert (
        client.post(
            f"/api/v1/tasks/{task_id}/transition",
            headers=auth_headers,
            json={"to_status": "planning"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/tasks/{task_id}/transition",
            headers=auth_headers,
            json={"to_status": "reviewing"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/tasks/{task_id}/plan",
            headers=auth_headers,
            json={
                "plan": {"steps": ["step 1"]},
                "review": {"approved": True, "notes": "looks good"},
            },
        ).status_code
        == 200
    )

    back_to_planning = client.post(
        f"/api/v1/tasks/{task_id}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )
    assert back_to_planning.status_code == 409


def test_plan_endpoint_only_works_in_reviewing_and_persists_atomically(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST /api/v1/tasks/{id}/plan requires reviewing state, stores plan+review, sets planned, appends event."""
    task = _create_task(client, auth_headers)
    task_id = task["id"]

    plan_payload = {
        "plan": {"summary": "Build MVP", "steps": ["Init", "Test"]},
        "review": {"verdict": "approved", "score": 9},
    }

    # Rejected in received
    early = client.post(
        f"/api/v1/tasks/{task_id}/plan",
        headers=auth_headers,
        json=plan_payload,
    )
    assert early.status_code == 409

    # Move to planning -> still rejected
    client.post(
        f"/api/v1/tasks/{task_id}/transition",
        headers=auth_headers,
        json={"to_status": "planning"},
    )
    in_planning = client.post(
        f"/api/v1/tasks/{task_id}/plan",
        headers=auth_headers,
        json=plan_payload,
    )
    assert in_planning.status_code == 409

    # Move to reviewing -> accepted
    client.post(
        f"/api/v1/tasks/{task_id}/transition",
        headers=auth_headers,
        json={"to_status": "reviewing"},
    )
    stored = client.post(
        f"/api/v1/tasks/{task_id}/plan",
        headers=auth_headers,
        json=plan_payload,
    )
    assert stored.status_code == 200
    body = stored.json()
    assert body["status"] == "planned"
    assert body["plan"] == plan_payload["plan"]
    assert body["review"] == plan_payload["review"]

    events = client.get(
        f"/api/v1/tasks/{task_id}/events", headers=auth_headers
    ).json()
    assert any(e["event_type"] == "plan_stored" for e in events)


def test_event_recording_and_chronological_retrieval(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST /events appends events and GET /events returns them in chronological order."""
    task = _create_task(client, auth_headers)
    task_id = task["id"]

    e1 = client.post(
        f"/api/v1/tasks/{task_id}/events",
        headers=auth_headers,
        json={"event_type": "lookup_started", "message": "Searching docs", "data": {"n": 1}},
    )
    assert e1.status_code == 201
    assert e1.json()["event_type"] == "lookup_started"

    e2 = client.post(
        f"/api/v1/tasks/{task_id}/events",
        headers=auth_headers,
        json={"event_type": "lookup_finished", "message": "Found 3 docs", "data": {"n": 2}},
    )
    assert e2.status_code == 201

    events_resp = client.get(f"/api/v1/tasks/{task_id}/events", headers=auth_headers)
    assert events_resp.status_code == 200
    events = events_resp.json()
    assert len(events) >= 3  # task_created + 2 custom events
    event_types = [e["event_type"] for e in events]
    assert event_types[0] == "task_created"
    assert event_types.index("lookup_started") < event_types.index("lookup_finished")

    timestamps = [e["created_at"] for e in events]
    assert timestamps == sorted(timestamps)


def test_fail_task_stores_error_sets_failed_and_appends_event(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """POST /api/v1/tasks/{id}/fail stores error_code + message, sets status=failed, appends event."""
    task = _create_task(client, auth_headers)
    task_id = task["id"]

    fail_resp = client.post(
        f"/api/v1/tasks/{task_id}/fail",
        headers=auth_headers,
        json={"error_code": "PLANNER_TIMEOUT", "message": "Model timed out after 30s"},
    )
    assert fail_resp.status_code == 200
    body = fail_resp.json()
    assert body["status"] == "failed"
    assert body["error"] == {
        "error_code": "PLANNER_TIMEOUT",
        "message": "Model timed out after 30s",
    }

    events = client.get(
        f"/api/v1/tasks/{task_id}/events", headers=auth_headers
    ).json()
    assert any(e["event_type"] == "task_failed" for e in events)
