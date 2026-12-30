"""Live end-to-end execution test using a real smolvm microVM."""

from __future__ import annotations

from pathlib import Path
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api.sandboxes import get_sandbox_manager
from app.main import app
from app.providers.smolvm_provider import SmolVMProvider
from app.schemas.execution import ExecutionStatus
from app.services import execution_service
from app.services.sandbox_manager import SandboxManager


def test_phase2_e2e_live_smolvm_python_project(
    client: TestClient,
    auth_headers: dict[str, str],
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boot a real smolvm microVM, create app.py + test_app.py, run unittest, and persist artifacts/events."""
    provider = SmolVMProvider()
    if provider._resolve_binary() is None:
        pytest.skip("smolvm binary not present on host")

    profiles = provider.discover()
    if not profiles:
        pytest.skip("No smolvm machines discovered on host")

    # Prefer Bves if available, otherwise use the first discovered smolvm machine
    target_profile = next((p for p in profiles if p.resource_id == "Bves"), profiles[0])
    resource_id = target_profile.resource_id
    work_dir = f"/tmp/ucol_e2e_{uuid.uuid4().hex[:8]}"

    monkeypatch.setattr(execution_service, "ARTIFACTS_BASE_DIR", tmp_path / "artifacts")
    live_manager = SandboxManager(providers={"smolvm": provider})
    app.dependency_overrides[get_sandbox_manager] = lambda: live_manager

    try:
        task_resp = client.post(
            "/api/v1/tasks",
            headers=auth_headers,
            json={
                "source": "telegram",
                "external_user_id": "tg-e2e-live",
                "input_text": "Create app.py and test_app.py and run unittest",
                "idempotency_key": f"e2e-task-{uuid.uuid4().hex[:8]}",
            },
        )
        assert task_resp.status_code == 201
        task_id = task_resp.json()["id"]

        create_app_cmd = (
            "cat <<'EOF' > app.py\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
            "\n"
            "def greet(name: str) -> str:\n"
            "    return f'Hello, {name}!'\n"
            "EOF"
        )
        create_test_cmd = (
            "cat <<'EOF' > test_app.py\n"
            "import unittest\n"
            "from app import add, greet\n"
            "\n"
            "class TestApp(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "\n"
            "    def test_greet(self):\n"
            "        self.assertEqual(greet('UCOL'), 'Hello, UCOL!')\n"
            "\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
            "EOF"
        )
        run_tests_cmd = "python3 -m unittest -v test_app.py"

        exec_resp = client.post(
            "/api/v1/executions",
            headers=auth_headers,
            json={
                "schema_version": "2.0",
                "task_id": task_id,
                "subtask_id": "e2e-step-1",
                "idempotency_key": f"e2e-exec-{uuid.uuid4().hex[:8]}",
                "objective": "Create a small Python project and run unit tests inside smolvm",
                "instructions": "Create app.py and test_app.py, then run python3 -m unittest",
                "worker_type": "shell",
                "working_dir": work_dir,
                "required_tools": ["python3"],
                "preferred_provider": "smolvm",
                "resource_requirements": {
                    "os": "linux",
                    "cpu_cores": 1,
                    "ram_mb": 512,
                    "disk_mb": 1024,
                    "network_policy": "restricted",
                    "isolation_level": "microvm",
                    "timeout_sec": 120,
                },
                "metadata": {
                    "commands": [create_app_cmd, create_test_cmd, run_tests_cmd],
                },
            },
        )
        assert exec_resp.status_code == 201, exec_resp.text
        session = exec_resp.json()
        session_id = session["session_id"]

        assert session["provider"] == "smolvm"
        assert session["status"] == ExecutionStatus.SUCCEEDED.value
        assert session["result"] is not None
        assert session["result"]["exit_code"] == 0
        assert len(session["result"]["command_results"]) == 3
        assert session["result"]["command_results"][-1]["exit_code"] == 0

        # Verify logs contain real unittest output
        logs_resp = client.get(f"/api/v1/executions/{session_id}/logs", headers=auth_headers)
        assert logs_resp.status_code == 200
        logs_data = logs_resp.json()
        combined_output = f"{logs_data['stdout']}\n{logs_data['stderr']}"
        assert "Ran 2 tests" in combined_output
        assert "OK" in combined_output

        # Verify real artifacts were collected and persisted
        arts_resp = client.get(f"/api/v1/executions/{session_id}/artifacts", headers=auth_headers)
        assert arts_resp.status_code == 200
        arts = arts_resp.json()
        art_paths = {a["path"] for a in arts}
        assert "app.py" in art_paths
        assert "test_app.py" in art_paths
        for art in arts:
            assert art["size_bytes"] > 0
            assert len(art["sha256"]) == 64

        # Verify execution lifecycle events persisted in DB
        events_resp = client.get(f"/api/v1/executions/{session_id}/events", headers=auth_headers)
        assert events_resp.status_code == 200
        event_types = [e["event_type"] for e in events_resp.json()]
        for expected in (
            "sandbox.requested",
            "sandbox.allocated",
            "sandbox.ready",
            "worker.started",
            "worker.command_completed",
            "artifact.created",
            "sandbox.released",
        ):
            assert expected in event_types
    finally:
        app.dependency_overrides.pop(get_sandbox_manager, None)
        try:
            provider.execute(resource_id, f"rm -rf {work_dir}", timeout_sec=15)
        except Exception:
            pass
        provider.terminate(resource_id)
