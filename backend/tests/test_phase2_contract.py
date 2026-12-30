"""Shared HTTP contract tests for Phase 2 /api/v1/sandboxes and /api/v1/executions endpoints."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api.sandboxes import get_sandbox_manager
from app.main import app
from app.models.execution import ExecutionSessionModel
from app.providers.base import CollectedArtifact, ExecutionOutput, SandboxProviderAdapter
from app.schemas.execution import CapabilityStatus, ExecutionStatus, SandboxProfile
from app.services import execution_service
from app.services.sandbox_manager import SandboxManager


@pytest.fixture()
def mock_sandbox_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[SandboxManager, None, None]:
    """Provide a deterministic SandboxManager and isolated artifact directory."""
    monkeypatch.setattr(execution_service, "ARTIFACTS_BASE_DIR", tmp_path / "artifacts")

    profile = SandboxProfile(
        profile_id="smolvm:contract-vm",
        provider="smolvm",
        resource_id="contract-vm",
        os="linux",
        arch="arm64",
        cpu_cores=2,
        ram_mb=2048,
        disk_mb=10240,
        network_policy="nat",
        isolation_level="microvm",
        capabilities={
            "provision": CapabilityStatus.VERIFIED,
            "exec": CapabilityStatus.VERIFIED,
            "snapshot": CapabilityStatus.VERIFIED,
            "ssh": CapabilityStatus.UNSUPPORTED,
        },
        health_status="healthy",
        availability="available",
        cost_hint="local_free",
    )
    adapter = MagicMock(spec=SandboxProviderAdapter)
    adapter.discover.return_value = [profile]
    adapter.capabilities.return_value = profile.capabilities
    adapter.health_check.return_value = {"status": "healthy"}
    adapter.allocate.return_value = {"sandbox_id": "smolvm:contract-vm", "state": "running"}
    adapter.terminate.return_value = True

    def fake_execute(_rid: str, cmd: str | list[str], **_kwargs) -> ExecutionOutput:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
        if cmd_str.startswith("mkdir -p"):
            return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)
        if "fail_me" in cmd_str:
            return ExecutionOutput(exit_code=1, stdout="", stderr="boom Bearer secret_tok_123", duration_sec=0.05)
        return ExecutionOutput(exit_code=0, stdout="1 passed in 0.01s\n", stderr="", duration_sec=0.05)

    adapter.execute.side_effect = fake_execute
    adapter.collect_artifacts.return_value = [
        CollectedArtifact.from_bytes("hello.py", b"def greet():\n    return 'hi'\n"),
    ]

    manager = SandboxManager(providers={"smolvm": adapter})
    app.dependency_overrides[get_sandbox_manager] = lambda: manager
    try:
        yield manager
    finally:
        app.dependency_overrides.pop(get_sandbox_manager, None)


def _create_phase1_task(client: TestClient, auth_headers: dict[str, str], idem: str = "task-1") -> str:
    resp = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "tg-contract",
            "input_text": "Run tests",
            "idempotency_key": idem,
        },
    )
    assert resp.status_code == 201
    return resp.json()["id"]


def test_phase2_endpoints_require_auth(client: TestClient) -> None:
    assert client.get("/api/v1/sandboxes").status_code == 401
    assert client.get("/api/v1/sandboxes/providers").status_code == 401
    assert client.get("/api/v1/executions").status_code == 401
    assert client.post("/api/v1/executions", json={}).status_code == 401


def test_sandboxes_and_providers_contract(
    client: TestClient,
    auth_headers: dict[str, str],
    mock_sandbox_manager: SandboxManager,
) -> None:
    resp = client.get("/api/v1/sandboxes", headers=auth_headers)
    assert resp.status_code == 200
    profiles = resp.json()
    assert len(profiles) == 1
    assert profiles[0]["schema_version"] == "2.0"
    assert profiles[0]["profile_id"] == "smolvm:contract-vm"

    filtered = client.get("/api/v1/sandboxes?provider=docker&refresh=false", headers=auth_headers)
    assert filtered.status_code == 200
    assert filtered.json() == []

    prov_resp = client.get("/api/v1/sandboxes/providers", headers=auth_headers)
    assert prov_resp.status_code == 200
    reports = prov_resp.json()
    assert len(reports) == 1
    assert reports[0]["provider"] == "smolvm"
    assert reports[0]["capabilities"]["exec"] == "verified"


def test_executions_submit_idempotency_get_list_events_logs_artifacts(
    client: TestClient,
    auth_headers: dict[str, str],
    mock_sandbox_manager: SandboxManager,
) -> None:
    task_id = _create_phase1_task(client, auth_headers, idem="contract-t1")
    payload = {
        "schema_version": "2.0",
        "task_id": task_id,
        "subtask_id": "step-1",
        "idempotency_key": "exec-contract-1",
        "objective": "Create hello.py and run tests",
        "instructions": "echo ok",
        "worker_type": "shell",
        "working_dir": "/workspace",
        "metadata": {"command": "echo ok"},
    }

    create_resp = client.post("/api/v1/executions", headers=auth_headers, json=payload)
    assert create_resp.status_code == 201
    session = create_resp.json()
    session_id = session["session_id"]
    assert session["schema_version"] == "2.0"
    assert session["status"] == "succeeded"
    assert session["result"]["exit_code"] == 0

    # Idempotent replay returns 200 with same session_id
    replay_resp = client.post("/api/v1/executions", headers=auth_headers, json=payload)
    assert replay_resp.status_code == 200
    assert replay_resp.json()["session_id"] == session_id

    # GET /api/v1/executions/{session_id}
    get_resp = client.get(f"/api/v1/executions/{session_id}", headers=auth_headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["session_id"] == session_id

    # GET /api/v1/executions?task_id=...
    list_resp = client.get(f"/api/v1/executions?task_id={task_id}&limit=10", headers=auth_headers)
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    # POST/GET /api/v1/executions/{session_id}/events (idempotent + chronological)
    evt_payload = {
        "event_type": "worker.progress",
        "message": "Custom checkpoint",
        "data": {"step": 1},
        "idempotency_key": "evt-custom-1",
    }
    evt_create = client.post(f"/api/v1/executions/{session_id}/events", headers=auth_headers, json=evt_payload)
    assert evt_create.status_code == 201
    evt_id = evt_create.json()["id"]

    evt_replay = client.post(f"/api/v1/executions/{session_id}/events", headers=auth_headers, json=evt_payload)
    assert evt_replay.status_code == 200
    assert evt_replay.json()["id"] == evt_id

    events_resp = client.get(f"/api/v1/executions/{session_id}/events?limit=50", headers=auth_headers)
    assert events_resp.status_code == 200
    events = events_resp.json()
    event_types = [e["event_type"] for e in events]
    assert "sandbox.requested" in event_types
    assert "sandbox.allocated" in event_types
    assert "sandbox.ready" in event_types
    assert "worker.started" in event_types
    assert "worker.command_completed" in event_types
    assert "artifact.created" in event_types
    assert "sandbox.released" in event_types
    timestamps = [e["created_at"] for e in events]
    assert timestamps == sorted(timestamps)

    # GET /api/v1/executions/{session_id}/logs
    logs_resp = client.get(f"/api/v1/executions/{session_id}/logs", headers=auth_headers)
    assert logs_resp.status_code == 200
    logs_data = logs_resp.json()
    assert logs_data["session_id"] == session_id
    assert "1 passed" in logs_data["stdout"]
    assert isinstance(logs_data["truncated"], bool)

    # GET /api/v1/executions/{session_id}/artifacts & /{artifact_id}
    arts_resp = client.get(f"/api/v1/executions/{session_id}/artifacts", headers=auth_headers)
    assert arts_resp.status_code == 200
    arts = arts_resp.json()
    assert len(arts) == 1
    assert arts[0]["path"] == "hello.py"
    art_id = arts[0]["artifact_id"]

    art_detail = client.get(f"/api/v1/executions/{session_id}/artifacts/{art_id}", headers=auth_headers)
    assert art_detail.status_code == 200
    assert "def greet" in art_detail.json()["content"]


def test_execution_403_and_cancel_and_recover_contract(
    client: TestClient,
    auth_headers: dict[str, str],
    db_session: Session,
    mock_sandbox_manager: SandboxManager,
) -> None:
    task_id = _create_phase1_task(client, auth_headers, idem="contract-t2")

    # 403 on unapproved destructive task
    forbidden_resp = client.post(
        "/api/v1/executions",
        headers=auth_headers,
        json={
            "schema_version": "2.0",
            "task_id": task_id,
            "subtask_id": "step-del",
            "idempotency_key": "exec-forbidden-1",
            "objective": "Delete files",
            "instructions": "rm -rf /workspace/old",
            "worker_type": "shell",
            "tool_permissions": [{"tool_name": "rm", "operation_class": "destructive"}],
        },
    )
    assert forbidden_resp.status_code == 403
    assert forbidden_resp.json()["error"]["code"] == "permission_denied"

    # Seed an active session to test idempotent /cancel
    active_sess = ExecutionSessionModel(
        session_id="sess-active-cancel",
        task_id=task_id,
        subtask_id="step-c",
        idempotency_key="idem-cancel-1",
        sandbox_id="smolvm:contract-vm",
        provider="smolvm",
        worker_type="shell",
        status=ExecutionStatus.RUNNING.value,
        objective="Running job",
        instructions="sleep 60",
        working_dir="/workspace",
    )
    db_session.add(active_sess)
    db_session.commit()

    cancel_resp = client.post("/api/v1/executions/sess-active-cancel/cancel", headers=auth_headers)
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    # Idempotent repeat cancel returns 200
    cancel_again = client.post("/api/v1/executions/sess-active-cancel/cancel", headers=auth_headers)
    assert cancel_again.status_code == 200
    assert cancel_again.json()["status"] == "cancelled"

    # Recover on cancelled session -> cannot_retry
    rec_cancelled = client.post("/api/v1/executions/sess-active-cancel/recover", headers=auth_headers)
    assert rec_cancelled.status_code == 200
    assert rec_cancelled.json()["eligibility"] == "cannot_retry"
    assert rec_cancelled.json()["resumed"] is False

    # Submit a failing task (with secret in stderr) then recover -> safe_to_retry
    fail_resp = client.post(
        "/api/v1/executions",
        headers=auth_headers,
        json={
            "schema_version": "2.0",
            "task_id": task_id,
            "subtask_id": "step-fail",
            "idempotency_key": "exec-fail-1",
            "objective": "Run failing command",
            "instructions": "fail_me",
            "worker_type": "shell",
            "metadata": {"command": "fail_me"},
        },
    )
    assert fail_resp.status_code == 201
    fail_sess = fail_resp.json()
    assert fail_sess["status"] == "failed"
    assert "secret_tok_123" not in fail_sess["result"]["stderr_tail"]

    # Mutate metadata command to succeed on retry
    row = db_session.get(ExecutionSessionModel, fail_sess["session_id"])
    assert row is not None
    row.metadata_json = {"command": "echo recovered"}
    db_session.commit()

    rec_resp = client.post(f"/api/v1/executions/{fail_sess['session_id']}/recover", headers=auth_headers)
    assert rec_resp.status_code == 200
    rec_data = rec_resp.json()
    assert rec_data["eligibility"] == "safe_to_retry"
    assert rec_data["resumed"] is True
    assert rec_data["new_session_id"] is not None
