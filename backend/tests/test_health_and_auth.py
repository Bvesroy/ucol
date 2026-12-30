import os
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

from app.database import Base

BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_alembic_migration_creates_schema(tmp_path: Path) -> None:
    """Running alembic upgrade head creates tasks and task_events tables."""
    db_path = tmp_path / "alembic_check.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_path}"
    env["INTERNAL_API_TOKEN"] = "alembic-test-token"

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"alembic failed: {result.stderr}\n{result.stdout}"
    assert db_path.exists()

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert "tasks" in tables
        assert "task_events" in tables
        assert "alembic_version" in tables

        task_cols = {col["name"] for col in inspector.get_columns("tasks")}
        assert {
            "id",
            "source",
            "external_user_id",
            "input_text",
            "status",
            "plan",
            "review",
            "error",
            "idempotency_key",
            "created_at",
            "updated_at",
        }.issubset(task_cols)

        event_cols = {col["name"] for col in inspector.get_columns("task_events")}
        assert {
            "id",
            "task_id",
            "event_type",
            "message",
            "data",
            "created_at",
        }.issubset(event_cols)
    finally:
        engine.dispose()


def test_database_metadata_create_all(tmp_path: Path) -> None:
    """SQLAlchemy Base.metadata.create_all initializes both tables cleanly."""
    db_path = tmp_path / "init_check.db"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        Base.metadata.create_all(bind=engine)
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"tasks", "task_events"}.issubset(tables)
    finally:
        engine.dispose()


def test_health_endpoint_is_public(client: TestClient) -> None:
    """GET /health requires no auth and reports database connectivity."""
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == "connected"


def test_auth_missing_token_returns_401(client: TestClient) -> None:
    """Protected endpoints reject requests without an Authorization header."""
    get_resp = client.get("/api/v1/tasks")
    assert get_resp.status_code == 401

    post_resp = client.post(
        "/api/v1/tasks",
        json={
            "source": "telegram",
            "external_user_id": "user-1",
            "input_text": "Plan my day",
        },
    )
    assert post_resp.status_code == 401


def test_auth_wrong_token_returns_401(client: TestClient) -> None:
    """Protected endpoints reject requests with an invalid Bearer token."""
    headers = {"Authorization": "Bearer wrong-token-value"}
    resp = client.get("/api/v1/tasks", headers=headers)
    assert resp.status_code == 401


def test_auth_valid_token_succeeds(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """Protected endpoints accept a valid internal Bearer token."""
    list_resp = client.get("/api/v1/tasks", headers=auth_headers)
    assert list_resp.status_code == 200
    assert list_resp.json() == []

    create_resp = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "user-auth-1",
            "input_text": "Check auth works",
        },
    )
    assert create_resp.status_code == 201
    assert create_resp.json()["status"] == "received"
