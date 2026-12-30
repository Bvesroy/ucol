"""HTTP contract and auth tests for Phase 3 /api/v1/repositories and /api/v1/workspaces."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock
import uuid

from fastapi.testclient import TestClient
import pytest

from app.api.repositories import get_workspace_service
from app.api.sandboxes import get_sandbox_manager
from app.main import app
from app.providers.base import CollectedArtifact, ExecutionOutput, SandboxProviderAdapter
from app.schemas.execution import CapabilityStatus, ExecutionStatus, SandboxProfile
from app.services import execution_service
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceService


@pytest.fixture()
def phase3_contract_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[SandboxManager, MagicMock, dict[str, bool]], None, None]:
    """Provide a deterministic SandboxManager and isolated WorkspaceService for HTTP contract tests."""
    monkeypatch.setattr(execution_service, "ARTIFACTS_BASE_DIR", tmp_path / "artifacts")
    ws_base = tmp_path / "workspaces"
    state = {"dirty": False, "empty_commit": False, "pushed": False, "branch": "feat/contract-1"}

    profile = SandboxProfile(
        profile_id="smolvm:p3-contract",
        provider="smolvm",
        resource_id="p3-contract",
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
        },
        health_status="healthy",
        availability="available",
        cost_hint="local_free",
    )
    adapter = MagicMock(spec=SandboxProviderAdapter)
    adapter.discover.return_value = [profile]
    adapter.capabilities.return_value = profile.capabilities
    adapter.health_check.return_value = {"status": "healthy"}
    adapter.allocate.return_value = {"sandbox_id": "smolvm:p3-contract", "state": "running"}
    adapter.terminate.return_value = True
    adapter.collect_artifacts.return_value = [
        CollectedArtifact.from_bytes("result.txt", b"ok\n"),
    ]

    def fake_execute(_rid: str, cmd: str | list[str], **_kwargs) -> ExecutionOutput:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
        if "remote get-url origin" in cmd_str:
            return ExecutionOutput(
                exit_code=0,
                stdout="https://github.com/Bvesroy/ucol.git\n",
                stderr="",
                duration_sec=0.01,
            )
        if "ls-remote" in cmd_str:
            out = (
                "deadbeef1234567890\trefs/heads/feat/contract-1\n"
                if state["pushed"]
                else ""
            )
            return ExecutionOutput(exit_code=0, stdout=out, stderr="", duration_sec=0.01)
        if " push " in f" {cmd_str} ":
            state["pushed"] = True
            return ExecutionOutput(exit_code=0, stdout="ok\n", stderr="", duration_sec=0.01)
        if "checkout -B " in cmd_str:
            state["branch"] = cmd_str.split("checkout -B ", 1)[1].strip().strip("'\"")
            return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)
        if "checkout " in cmd_str and " -b " in cmd_str:
            state["branch"] = cmd_str.split(" -b ", 1)[1].strip().strip("'\"")
            return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)
        if "rev-parse --abbrev-ref HEAD" in cmd_str:
            return ExecutionOutput(exit_code=0, stdout=f"{state['branch']}\n", stderr="", duration_sec=0.01)
        if "rev-parse HEAD" in cmd_str:
            return ExecutionOutput(exit_code=0, stdout="deadbeef1234567890\n", stderr="", duration_sec=0.01)
        if "status --porcelain" in cmd_str:
            out = " M app.py\n" if state["dirty"] else ""
            return ExecutionOutput(exit_code=0, stdout=out, stderr="", duration_sec=0.01)
        if "diff --cached --name-only" in cmd_str:
            out = "" if state["empty_commit"] else "app.py\n"
            return ExecutionOutput(exit_code=0, stdout=out, stderr="", duration_sec=0.01)
        if " commit " in f" {cmd_str} ":
            state["dirty"] = False
            return ExecutionOutput(exit_code=0, stdout="[feat/contract-1 deadbeef] commit\n", stderr="", duration_sec=0.01)
        if " diff " in cmd_str:
            return ExecutionOutput(
                exit_code=0,
                stdout="diff --git a/app.py b/app.py\n+print('hello')\n",
                stderr="",
                duration_sec=0.01,
            )
        return ExecutionOutput(exit_code=0, stdout="ok\n", stderr="", duration_sec=0.01)

    adapter.execute.side_effect = fake_execute

    manager = SandboxManager(providers={"smolvm": adapter})
    service = WorkspaceService(sandbox_manager=manager, workspace_base_dir=str(ws_base))

    app.dependency_overrides[get_sandbox_manager] = lambda: manager
    app.dependency_overrides[get_workspace_service] = lambda: service
    try:
        yield manager, adapter, state
    finally:
        app.dependency_overrides.pop(get_sandbox_manager, None)
        app.dependency_overrides.pop(get_workspace_service, None)


def _create_task(client: TestClient, auth_headers: dict[str, str], idem: str | None = None) -> str:
    resp = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "tg-p3-contract",
            "input_text": "Run phase 3 contract test",
            "idempotency_key": idem or f"p3-task-{uuid.uuid4().hex[:8]}",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_phase3_endpoints_require_auth(client: TestClient) -> None:
    assert client.get("/api/v1/repositories").status_code == 401
    assert client.post("/api/v1/repositories", json={}).status_code == 401
    assert client.get("/api/v1/workspaces").status_code == 401
    assert client.post("/api/v1/workspaces", json={}).status_code == 401
    assert client.get("/api/v1/workspaces/ws-1").status_code == 401
    assert client.post("/api/v1/workspaces/ws-1/checkout", json={}).status_code == 401
    assert client.get("/api/v1/workspaces/ws-1/status").status_code == 401
    assert client.get("/api/v1/workspaces/ws-1/diff").status_code == 401
    assert client.post("/api/v1/workspaces/ws-1/commit", json={}).status_code == 401
    assert client.post("/api/v1/workspaces/ws-1/publish", json={}).status_code == 401
    assert client.post("/api/v1/workspaces/ws-1/approvals", json={}).status_code == 401
    assert client.get("/api/v1/workspaces/ws-1/approvals").status_code == 401
    assert client.get("/api/v1/approvals/apr-1").status_code == 401
    assert client.post("/api/v1/approvals/apr-1/confirm", json={}).status_code == 401
    assert client.post("/api/v1/approvals/apr-1/revoke", json={}).status_code == 401
    assert client.post("/api/v1/workspaces/ws-1/cleanup").status_code == 401
    assert client.get("/api/v1/workspaces/ws-1/events").status_code == 401


def test_phase3_repository_and_workspace_idempotency_and_lifecycle(
    client: TestClient,
    auth_headers: dict[str, str],
    phase3_contract_env: tuple[SandboxManager, MagicMock, dict[str, bool]],
) -> None:
    _, _, state = phase3_contract_env
    task_id = _create_task(client, auth_headers)

    repo_payload = {
        "schema_version": "3.0",
        "repo_id": "ucol",
        "name": "Bvesroy/ucol",
        "remote_url": "https://github.com/Bvesroy/ucol.git",
        "default_branch": "main",
        "allowed_branches": ["feat/*", "fix/*", "agent/*"],
    }
    r1 = client.post("/api/v1/repositories", headers=auth_headers, json=repo_payload)
    assert r1.status_code == 201, r1.text
    assert r1.json()["repo_id"] == "ucol"
    assert r1.json()["host"] == "github.com"

    # Re-register returns 200
    r2 = client.post("/api/v1/repositories", headers=auth_headers, json=repo_payload)
    assert r2.status_code == 200, r2.text

    list_repos = client.get("/api/v1/repositories", headers=auth_headers)
    assert list_repos.status_code == 200
    assert len(list_repos.json()) == 1

    # Create workspace: 201 new, 200 idempotent replay
    ws_payload = {
        "schema_version": "3.0",
        "task_id": task_id,
        "repo_id": "ucol",
        "base_ref": "main",
        "working_branch": "feat/contract-1",
        "sandbox_id": "smolvm:p3-contract",
        "actor": "agent-2",
        "idempotency_key": "ws-contract-idem-1",
    }
    w1 = client.post("/api/v1/workspaces", headers=auth_headers, json=ws_payload)
    assert w1.status_code == 201, w1.text
    ws_id = w1.json()["workspace_id"]
    assert w1.json()["status"] == "ready"
    assert w1.json()["base_commit"] == "deadbeef1234567890"

    w2 = client.post("/api/v1/workspaces", headers=auth_headers, json=ws_payload)
    assert w2.status_code == 200
    assert w2.json()["workspace_id"] == ws_id

    # Get & List workspaces
    assert client.get(f"/api/v1/workspaces/{ws_id}", headers=auth_headers).status_code == 200
    listed = client.get(f"/api/v1/workspaces?task_id={task_id}&repo_id=ucol", headers=auth_headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 1

    # Checkout + idempotent replay
    co_payload = {
        "ref": "feat/contract-1",
        "create_branch": False,
        "actor": "agent-2",
        "idempotency_key": "co-idem-1",
    }
    assert client.post(f"/api/v1/workspaces/{ws_id}/checkout", headers=auth_headers, json=co_payload).status_code == 200
    assert client.post(f"/api/v1/workspaces/{ws_id}/checkout", headers=auth_headers, json=co_payload).status_code == 200

    # Status & Diff
    state["dirty"] = True
    st = client.get(f"/api/v1/workspaces/{ws_id}/status", headers=auth_headers)
    assert st.status_code == 200
    assert st.json()["dirty"] is True
    assert st.json()["changed_files"][0]["path"] == "app.py"

    df = client.get(f"/api/v1/workspaces/{ws_id}/diff", headers=auth_headers)
    assert df.status_code == 200
    assert "diff --git" in df.json()["diff"]

    # Commit + idempotent replay
    cm_payload = {
        "message": "feat: contract commit",
        "files": ["app.py"],
        "actor": "agent-2",
        "idempotency_key": "cm-idem-1",
    }
    cm1 = client.post(f"/api/v1/workspaces/{ws_id}/commit", headers=auth_headers, json=cm_payload)
    assert cm1.status_code == 200, cm1.text
    assert cm1.json()["status"] == "committed"
    cm2 = client.post(f"/api/v1/workspaces/{ws_id}/commit", headers=auth_headers, json=cm_payload)
    assert cm2.status_code == 200

    # Missing approval_id -> 422; unknown approval_id -> 403
    no_apr_id = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "approval_flags": {"external_publish_approved": True},
            "approval_token": "tg-ok",
            "idempotency_key": "pub-missing-id",
        },
    )
    assert no_apr_id.status_code == 422

    # Request approval (201 new, 200 idempotent replay) + list + get
    apr_req_payload = {
        "actor": "agent-2",
        "commit_sha": cm1.json()["commit_sha"],
        "ttl_sec": 900,
        "idempotency_key": "apr-contract-1",
    }
    apr1 = client.post(
        f"/api/v1/workspaces/{ws_id}/approvals",
        headers=auth_headers,
        json=apr_req_payload,
    )
    assert apr1.status_code == 201, apr1.text
    approval_id = apr1.json()["approval_id"]
    assert apr1.json()["status"] == "requested"

    apr2 = client.post(
        f"/api/v1/workspaces/{ws_id}/approvals",
        headers=auth_headers,
        json=apr_req_payload,
    )
    assert apr2.status_code == 200
    assert apr2.json()["approval_id"] == approval_id

    listed_aprs = client.get(f"/api/v1/workspaces/{ws_id}/approvals", headers=auth_headers)
    assert listed_aprs.status_code == 200
    assert len(listed_aprs.json()) == 1

    # Unconfirmed approval -> 403
    unapproved_pub = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "approval_id": approval_id,
            "idempotency_key": "pub-denied",
        },
    )
    assert unapproved_pub.status_code == 403
    assert unapproved_pub.json()["error"]["code"] == "approval_requested"

    # Confirm approval -> 200, then GET /approvals/{id} -> 200
    conf = client.post(
        f"/api/v1/approvals/{approval_id}/confirm",
        headers=auth_headers,
        json={
            "approver_id": "admin-1",
            "approver_role": "admin",
            "approval_source": "telegram",
            "confirmation_ref": "tg-ok",
            "decision": "approved",
            "commit_sha": cm1.json()["commit_sha"],
        },
    )
    assert conf.status_code == 200, conf.text
    assert conf.json()["status"] == "approved"

    got_apr = client.get(f"/api/v1/approvals/{approval_id}", headers=auth_headers)
    assert got_apr.status_code == 200
    assert got_apr.json()["status"] == "approved"

    # Approved publish -> 200 + idempotent replay
    pub_payload = {
        "actor": "agent-2",
        "approval_id": approval_id,
        "expected_commit_sha": cm1.json()["commit_sha"],
        "idempotency_key": "pub-ok-1",
    }
    p1 = client.post(f"/api/v1/workspaces/{ws_id}/publish", headers=auth_headers, json=pub_payload)
    assert p1.status_code == 200, p1.text
    assert p1.json()["status"] == "published"
    assert p1.json()["remote_ref"] == "refs/heads/feat/contract-1"
    p2 = client.post(f"/api/v1/workspaces/{ws_id}/publish", headers=auth_headers, json=pub_payload)
    assert p2.status_code == 200

    # Cleanup -> 200, then subsequent status/commit -> 409 conflict
    cl = client.post(f"/api/v1/workspaces/{ws_id}/cleanup", headers=auth_headers)
    assert cl.status_code == 200
    assert cl.json()["status"] == "cleaned"

    assert client.get(f"/api/v1/workspaces/{ws_id}/status", headers=auth_headers).status_code == 409
    assert (
        client.post(
            f"/api/v1/workspaces/{ws_id}/commit",
            headers=auth_headers,
            json={
                "message": "after clean",
                "files": ["app.py"],
                "actor": "agent-2",
                "idempotency_key": "cm-after-clean",
            },
        ).status_code
        == 409
    )

    # Audit events
    ev = client.get(f"/api/v1/workspaces/{ws_id}/events", headers=auth_headers)
    assert ev.status_code == 200
    ops = [item["operation"] for item in ev.json()]
    assert ops == [
        "create",
        "checkout",
        "commit",
        "approval_requested",
        "approval_approved",
        "publish",
        "cleanup",
    ]


def test_phase3_policy_403_not_found_404_and_conflict_409(
    client: TestClient,
    auth_headers: dict[str, str],
    phase3_contract_env: tuple[SandboxManager, MagicMock, dict[str, bool]],
) -> None:
    _, _, state = phase3_contract_env
    task_id = _create_task(client, auth_headers)

    # 403 on unapproved host / unsafe scheme
    bad_repo = client.post(
        "/api/v1/repositories",
        headers=auth_headers,
        json={
            "repo_id": "evil",
            "name": "evil/repo",
            "remote_url": "https://evil.com/evil/repo.git",
        },
    )
    assert bad_repo.status_code == 403
    assert "error" in bad_repo.json()

    # Register valid repo
    assert (
        client.post(
            "/api/v1/repositories",
            headers=auth_headers,
            json={
                "repo_id": "ucol",
                "name": "Bvesroy/ucol",
                "remote_url": "https://github.com/Bvesroy/ucol.git",
            },
        ).status_code
        == 201
    )

    # 403 on protected working_branch "main"
    bad_branch = client.post(
        "/api/v1/workspaces",
        headers=auth_headers,
        json={
            "task_id": task_id,
            "repo_id": "ucol",
            "base_ref": "main",
            "working_branch": "main",
            "sandbox_id": "smolvm:p3-contract",
            "idempotency_key": "ws-bad-branch",
        },
    )
    assert bad_branch.status_code == 403

    # 404 on missing workspace
    missing_ws = client.get("/api/v1/workspaces/does-not-exist", headers=auth_headers)
    assert missing_ws.status_code == 404
    assert "error" in missing_ws.json()

    # 409 on empty commit
    ws_ok = client.post(
        "/api/v1/workspaces",
        headers=auth_headers,
        json={
            "task_id": task_id,
            "repo_id": "ucol",
            "base_ref": "main",
            "working_branch": "feat/conflict-check",
            "sandbox_id": "smolvm:p3-contract",
            "idempotency_key": "ws-conflict-1",
        },
    )
    assert ws_ok.status_code == 201
    ws_id = ws_ok.json()["workspace_id"]

    state["empty_commit"] = True
    empty_cm = client.post(
        f"/api/v1/workspaces/{ws_id}/commit",
        headers=auth_headers,
        json={
            "message": "empty",
            "files": ["app.py"],
            "actor": "agent-2",
            "idempotency_key": "cm-empty-1",
        },
    )
    assert empty_cm.status_code == 409
    assert empty_cm.json()["error"]["code"] == "empty_commit"


def test_phase3_execution_task_accepts_workspace_id_and_repo_id(
    client: TestClient,
    auth_headers: dict[str, str],
    phase3_contract_env: tuple[SandboxManager, MagicMock, dict[str, bool]],
) -> None:
    task_id = _create_task(client, auth_headers)
    assert (
        client.post(
            "/api/v1/repositories",
            headers=auth_headers,
            json={
                "repo_id": "ucol",
                "name": "Bvesroy/ucol",
                "remote_url": "https://github.com/Bvesroy/ucol.git",
            },
        ).status_code
        == 201
    )
    ws_resp = client.post(
        "/api/v1/workspaces",
        headers=auth_headers,
        json={
            "task_id": task_id,
            "repo_id": "ucol",
            "base_ref": "main",
            "working_branch": "feat/exec-ws",
            "sandbox_id": "smolvm:p3-contract",
            "idempotency_key": "ws-exec-1",
        },
    )
    assert ws_resp.status_code == 201
    ws = ws_resp.json()

    exec_resp = client.post(
        "/api/v1/executions",
        headers=auth_headers,
        json={
            "schema_version": "2.0",
            "task_id": task_id,
            "subtask_id": "sub-ws-1",
            "idempotency_key": "exec-ws-idem-1",
            "objective": "Run tests inside workspace",
            "instructions": "pytest",
            "working_dir": ws["workspace_path"],
            "workspace_id": ws["workspace_id"],
            "repo_id": "ucol",
            "preferred_provider": "smolvm",
            "metadata": {"commands": ["pytest -q"]},
        },
    )
    assert exec_resp.status_code == 201, exec_resp.text
    assert exec_resp.json()["status"] == ExecutionStatus.SUCCEEDED.value
