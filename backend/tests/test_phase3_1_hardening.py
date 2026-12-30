"""Phase 3.1 integration hardening tests: publish contract, concurrency, disconnects, and cleanup."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
from unittest.mock import MagicMock
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api.sandboxes import get_sandbox_manager
from app.main import app
from app.providers.base import ExecutionOutput, SandboxProviderAdapter
from app.schemas.execution import CapabilityStatus, SandboxProfile
from app.schemas.workspace import (
    PublishApprovalConfirmRequest,
    PublishApprovalCreateRequest,
    RepositoryRegisterRequest,
    WorkspaceCommitRequest,
    WorkspaceCreateRequest,
    WorkspacePublishRequest,
    WorkspaceStatus,
)
from app.security.repo_policy import RepositoryPolicyError
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceConflictError, WorkspaceService


def _create_phase1_task(client: TestClient, auth_headers: dict[str, str], idem: str) -> str:
    resp = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "tg-p31",
            "input_text": "Phase 3.1 hardening task",
            "idempotency_key": idem,
        },
    )
    assert resp.status_code == 201
    return resp.json()["id"]


def _init_bare_remote(base_dir: Path) -> Path:
    bare = base_dir / "remote.git"
    work = base_dir / "seed"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "seed@ucol.local"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Seed"], check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "main"], check=True, capture_output=True)
    (work / "README.md").write_text("# Seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)
    return bare


class _LocalHostSandbox(SandboxProviderAdapter):
    provider_name = "smolvm"

    def __init__(self, fail_on_cmd_substring: str | None = None) -> None:
        self.fail_on_cmd_substring = fail_on_cmd_substring
        self.executed_cmds: list[str] = []

    def discover(self) -> list[SandboxProfile]:
        return [
            SandboxProfile(
                schema_version="2.0",
                profile_id="smolvm:local-test",
                provider="smolvm",
                resource_id="local-test",
                os="linux",
                arch="arm64",
                cpu_cores=2,
                ram_mb=2048,
                disk_mb=10240,
                network_policy="restricted",
                isolation_level="microvm",
                capabilities={"provision": "verified", "exec": "verified"},
                health_status="healthy",
                availability="available",
                cost_hint="local_free",
            )
        ]

    def capabilities(self) -> dict[str, CapabilityStatus]:
        return {"provision": CapabilityStatus.VERIFIED, "exec": CapabilityStatus.VERIFIED}

    def health_check(self) -> dict[str, object]:
        return {"status": "healthy"}

    def list_resources(self) -> list[dict[str, object]]:
        return [{"id": "local-test"}]

    def provision(self, spec):
        return "local-test"

    def allocate(self, resource_id: str, session_id: str) -> str:
        return resource_id

    def connect(self, resource_id: str) -> dict[str, object]:
        return {"connected": True}

    def execute(self, resource_id: str, command, *, working_dir=None, env=None, timeout_sec=300):
        cmd_str = command if isinstance(command, str) else " ".join(command)
        self.executed_cmds.append(cmd_str)
        if self.fail_on_cmd_substring and self.fail_on_cmd_substring in cmd_str:
            raise ConnectionError("Sandbox disconnected mid-operation")
        proc = subprocess.run(
            cmd_str if isinstance(command, str) else command,
            shell=isinstance(command, str),
            cwd=working_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return ExecutionOutput(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr, duration_sec=0.01)

    def collect_artifacts(self, resource_id: str, paths, *, working_dir=None):
        return []

    def checkpoint(self, resource_id: str, label=None) -> str:
        return "chk-1"

    def terminate(self, resource_id: str) -> bool:
        return True


def test_a1_publish_requires_approval_idempotency_and_reports_pr_unsupported(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    bare = _init_bare_remote(tmp_path / "git")
    adapter = _LocalHostSandbox()
    manager = SandboxManager(providers={"smolvm": adapter})
    app.dependency_overrides[get_sandbox_manager] = lambda: manager

    try:
        reg = client.post(
            "/api/v1/repositories",
            headers=auth_headers,
            json={
                "repo_id": "repo-a1",
                "name": "local/repo-a1",
                "remote_url": str(bare),
                "default_branch": "main",
                "allowed_branches": ["feat/*"],
            },
        )
        assert reg.status_code == 201

        task_id = _create_phase1_task(client, auth_headers, "a1-task")
        ws = client.post(
            "/api/v1/workspaces",
            headers=auth_headers,
            json={
                "task_id": task_id,
                "repo_id": "repo-a1",
                "base_ref": "main",
                "working_branch": "feat/a1-test",
                "idempotency_key": "ws-a1-1",
            },
        )
        assert ws.status_code == 201
        ws_id = ws.json()["workspace_id"]
        ws_path = Path(ws.json()["workspace_path"])
        (ws_path / "hello.txt").write_text("hi\n", encoding="utf-8")

        cm = client.post(
            f"/api/v1/workspaces/{ws_id}/commit",
            headers=auth_headers,
            json={"message": "feat: add hello", "files": ["hello.txt"], "actor": "agent-2", "idempotency_key": "cm-a1-1"},
        )
        assert cm.status_code == 200

        # 1. Missing idempotency_key -> 422
        missing_idem = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={"actor": "agent-2", "approval_id": "some-id"},
        )
        assert missing_idem.status_code == 422

        # 2. Arbitrary approval_token / external_publish_approved without approval_id -> 422; forged approval_id -> 403
        legacy_payload = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_flags": {"external_publish_approved": True},
                "approval_token": "fake-token",
                "idempotency_key": "pub-a1-legacy",
            },
        )
        assert legacy_payload.status_code == 422

        forged_id = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": "fake-token",
                "idempotency_key": "pub-a1-denied",
            },
        )
        assert forged_id.status_code == 403

        # 3. Unconfirmed approval -> 403
        commit_sha = cm.json()["commit_sha"]
        apr_resp = client.post(
            f"/api/v1/workspaces/{ws_id}/approvals",
            headers=auth_headers,
            json={"actor": "agent-2", "commit_sha": commit_sha, "idempotency_key": "apr-a1-1"},
        )
        assert apr_resp.status_code == 201
        approval_id = apr_resp.json()["approval_id"]

        unconfirmed_pub = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": approval_id,
                "idempotency_key": "pub-a1-unconfirmed",
            },
        )
        assert unconfirmed_pub.status_code == 403

        # Confirm approval
        conf_resp = client.post(
            f"/api/v1/approvals/{approval_id}/confirm",
            headers=auth_headers,
            json={
                "approver_id": "admin-1",
                "approver_role": "admin",
                "approval_source": "telegram",
                "confirmation_ref": "tg-approved-1",
                "decision": "approved",
                "commit_sha": commit_sha,
            },
        )
        assert conf_resp.status_code == 200

        # 4. Valid publish -> 200, pr_supported=False, pr_created=False, no merge on main
        pub = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": approval_id,
                "expected_commit_sha": commit_sha,
                "idempotency_key": "pub-a1-ok",
            },
        )
        assert pub.status_code == 200
        pub_data = pub.json()
        assert pub_data["status"] == "published"
        assert pub_data["pr_supported"] is False
        assert pub_data["pr_created"] is False
        assert pub_data["pr_url"] is None

        # Replay with same idempotency_key does not execute another git push
        push_count_before = sum(1 for c in adapter.executed_cmds if " push " in f" {c} ")
        pub_replay = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": approval_id,
                "expected_commit_sha": commit_sha,
                "idempotency_key": "pub-a1-ok",
            },
        )
        assert pub_replay.status_code == 200
        push_count_after = sum(1 for c in adapter.executed_cmds if " push " in f" {c} ")
        assert push_count_after == push_count_before

        # Verify main branch on bare remote was NOT silently merged
        main_sha = subprocess.check_output(["git", "-C", str(bare), "rev-parse", "refs/heads/main"], text=True).strip()
        feat_sha = subprocess.check_output(["git", "-C", str(bare), "rev-parse", "refs/heads/feat/a1-test"], text=True).strip()
        assert main_sha != feat_sha

        client.post(f"/api/v1/workspaces/{ws_id}/cleanup", headers=auth_headers, json={"actor": "agent-2"})
    finally:
        app.dependency_overrides.pop(get_sandbox_manager, None)


def test_a4_failed_provisioning_cleanup_and_sandbox_disconnect(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    ws_base = tmp_path / "ws_base"
    svc = WorkspaceService(workspace_base_dir=str(ws_base))

    # Seed task & local repo
    from app.models.task import Task, TaskStatus
    task = Task(id="t-a4", source="telegram", external_user_id="u1", input_text="a4", status=TaskStatus.PLANNED.value, idempotency_key="t-a4-idem")
    db_session.add(task)
    db_session.commit()

    bare = _init_bare_remote(tmp_path / "git")
    svc.register_repository(
        db_session,
        RepositoryRegisterRequest(repo_id="repo-a4", name="local/a4", remote_url=str(bare), allowed_branches=["feat/*"]),
        allow_local_bare=True,
    )

    # 1. Sandbox disconnect during checkout -> failed workspace + partial directory cleaned up
    disconnect_adapter = _LocalHostSandbox(fail_on_cmd_substring="checkout -B")
    mgr_disc = SandboxManager(providers={"smolvm": disconnect_adapter})
    with pytest.raises(ConnectionError, match="Sandbox disconnected"):
        svc.create_workspace(
            db_session,
            WorkspaceCreateRequest(
                task_id="t-a4",
                repo_id="repo-a4",
                base_ref="main",
                working_branch="feat/disc",
                idempotency_key="ws-disc-1",
            ),
            manager=mgr_disc,
            allow_local_bare=True,
        )
    # Partial workspace directory must be cleaned up
    assert not list(ws_base.glob("*"))

    # 2. Failed push produces publish_failed audit event & leaves workspace non-published
    ok_adapter = _LocalHostSandbox()
    mgr_ok = SandboxManager(providers={"smolvm": ok_adapter})
    ws, created = svc.create_workspace(
        db_session,
        WorkspaceCreateRequest(
            task_id="t-a4",
            repo_id="repo-a4",
            base_ref="main",
            working_branch="feat/fail-push",
            idempotency_key="ws-fail-push-1",
        ),
        manager=mgr_ok,
        allow_local_bare=True,
    )
    assert created is True
    (Path(ws.workspace_path) / "f.txt").write_text("x\n", encoding="utf-8")
    cm = svc.commit_changes(
        db_session,
        ws.workspace_id,
        WorkspaceCommitRequest(message="feat: f", files=["f.txt"], actor="agent-2", idempotency_key="cm-fp-1"),
        manager=mgr_ok,
    )

    apr, _ = svc.request_publish_approval(
        db_session,
        ws.workspace_id,
        PublishApprovalCreateRequest(actor="agent-2", commit_sha=cm.commit_sha, idempotency_key="apr-fp-1"),
    )
    confirmed = svc.confirm_publish_approval(
        db_session,
        apr.approval_id,
        PublishApprovalConfirmRequest(
            approver_id="admin-1",
            approver_role="admin",
            approval_source="telegram",
            confirmation_ref="tg-fp-1",
            decision="approved",
            commit_sha=cm.commit_sha,
        ),
    )

    push_disc_adapter = _LocalHostSandbox(fail_on_cmd_substring=" push ")
    mgr_push_disc = SandboxManager(providers={"smolvm": push_disc_adapter})
    with pytest.raises(ConnectionError, match="Sandbox disconnected"):
        svc.publish_changes(
            db_session,
            ws.workspace_id,
            WorkspacePublishRequest(
                actor="agent-2",
                approval_id=confirmed.approval_id,
                idempotency_key="pub-fp-1",
            ),
            manager=mgr_push_disc,
        )
    events = svc.list_audit_events(db_session, ws.workspace_id)
    assert any(e.operation == "publish_failed" for e in events)
    assert svc.get_workspace(db_session, ws.workspace_id).status != WorkspaceStatus.PUBLISHED


def test_a4_remote_clone_enforces_redirect_and_protocol_restrictions(
    db_session: Session,
    tmp_path: Path,
) -> None:
    from app.models.task import Task, TaskStatus
    task = Task(id="t-redir", source="telegram", external_user_id="u1", input_text="redir", status=TaskStatus.PLANNED.value, idempotency_key="t-redir-idem")
    db_session.add(task)
    db_session.commit()

    svc = WorkspaceService(workspace_base_dir=str(tmp_path / "ws"))
    svc.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="gh-ucol",
            name="Bvesroy/ucol",
            remote_url="https://github.com/Bvesroy/ucol.git",
            allowed_branches=["feat/*"],
        ),
    )

    mock_adapter = MagicMock(spec=SandboxProviderAdapter)
    mock_adapter.provider_name = "smolvm"
    mock_adapter.discover.return_value = [
        SandboxProfile(
            schema_version="2.0",
            profile_id="smolvm:bves",
            provider="smolvm",
            resource_id="Bves",
            os="linux",
            arch="arm64",
            cpu_cores=2,
            ram_mb=2048,
            disk_mb=10240,
            network_policy="nat",
            isolation_level="microvm",
            capabilities={"provision": "verified", "exec": "verified"},
            health_status="healthy",
            availability="available",
            cost_hint="local_free",
        )
    ]
    mock_adapter.execute.return_value = ExecutionOutput(exit_code=0, stdout="deadbeef\n", stderr="", duration_sec=0.01)
    mgr = SandboxManager(providers={"smolvm": mock_adapter})

    svc.create_workspace(
        db_session,
        WorkspaceCreateRequest(
            task_id="t-redir",
            repo_id="gh-ucol",
            base_ref="main",
            working_branch="feat/redir-check",
            idempotency_key="ws-redir-1",
        ),
        manager=mgr,
    )
    cmds = [str(c.args[1]) for c in mock_adapter.execute.call_args_list]
    clone_cmds = [c for c in cmds if " clone " in f" {c} "]
    assert clone_cmds, f"Expected clone command in {cmds}"
    assert "http.followRedirects=false" in clone_cmds[0]
    assert "protocol.file.allow=never" in clone_cmds[0]
    assert "protocol.ext.allow=never" in clone_cmds[0]
