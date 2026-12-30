"""Phase 3.1 hardening tests for A1 (publish contract), A2 (GitHub opt-in), and A4 (security & lifecycle)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from unittest.mock import MagicMock
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api.sandboxes import get_sandbox_manager
from app.main import app
from app.models.task import Task, TaskStatus
from app.providers.base import ExecutionOutput, SandboxProviderAdapter
from app.providers.smolvm_provider import SmolVMProvider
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
from app.security.repo_policy import RepositoryPolicyError, WorkspaceConflictError
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceService


def _seed_task(db: Session, task_id: str) -> None:
    db.add(
        Task(
            id=task_id,
            source="telegram",
            external_user_id="tg-hardening",
            input_text="Phase 3.1 hardening test",
            status=TaskStatus.PLANNED.value,
            idempotency_key=f"idem-{task_id}",
        )
    )
    db.commit()


def test_a1_publish_contract_approval_idempotency_and_failure(
    client: TestClient,
    auth_headers: dict[str, str],
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify A1: approval_flags enforced even with approval_token, idempotency_key required & replayed, failure reported."""
    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    bare_dir = tmp_path / "bare.git"
    seed_dir = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(bare_dir)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare_dir), str(seed_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_dir), "config", "user.email", "t@ucol.local"], check=True)
    subprocess.run(["git", "-C", str(seed_dir), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(seed_dir), "checkout", "-B", "main"], check=True, capture_output=True)
    (seed_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(seed_dir), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_dir), "push", "origin", "main"], check=True, capture_output=True)

    ws_base = tmp_path / "workspaces"
    ws_base.mkdir()

    adapter = MagicMock(spec=SandboxProviderAdapter)
    adapter.provider_name = "smolvm"
    adapter.capabilities.return_value = {
        "provision": CapabilityStatus.VERIFIED,
        "exec": CapabilityStatus.VERIFIED,
        "snapshot": CapabilityStatus.VERIFIED,
        "ssh": CapabilityStatus.VERIFIED,
    }
    adapter.discover.return_value = [
        SandboxProfile(
            profile_id="smolvm:bves",
            provider="smolvm",
            resource_id="Bves",
            os="linux",
            arch="arm64",
            cpu_cores=2,
            ram_mb=2048,
            disk_mb=4096,
            network_policy="nat",
            isolation_level="microvm",
            capabilities={k: "verified" for k in ("provision", "exec", "snapshot", "ssh")},
            health_status="healthy",
            availability="available",
        )
    ]

    def real_exec(_rid: str, cmd: str | list[str], *, working_dir: str | None = None, timeout_sec: int = 30, env: dict | None = None) -> ExecutionOutput:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
        run_env = os.environ.copy()
        if env:
            run_env.update(env)
        proc = subprocess.run(cmd_str, shell=True, cwd=working_dir, env=run_env, capture_output=True, text=True, timeout=timeout_sec)
        return ExecutionOutput(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr, duration_sec=0.05)

    adapter.execute.side_effect = real_exec
    manager = SandboxManager(providers={"smolvm": adapter})
    app.dependency_overrides[get_sandbox_manager] = lambda: manager

    try:
        # Create task & register repo
        t_resp = client.post(
            "/api/v1/tasks",
            headers=auth_headers,
            json={"source": "telegram", "external_user_id": "u1", "input_text": "test", "idempotency_key": "a1-t1"},
        )
        assert t_resp.status_code == 201
        task_id = t_resp.json()["id"]

        r_resp = client.post(
            "/api/v1/repositories",
            headers=auth_headers,
            json={
                "repo_id": "a1-repo",
                "name": "a1/repo",
                "remote_url": f"file://{bare_dir}",
                "default_branch": "main",
                "allowed_branches": ["feat/*"],
            },
        )
        assert r_resp.status_code in (200, 201)

        from app.api.repositories import get_workspace_service
        ws_service = WorkspaceService(manager, workspace_base_dir=str(ws_base))
        app.dependency_overrides[get_workspace_service] = lambda: ws_service

        w_resp = client.post(
            "/api/v1/workspaces",
            headers=auth_headers,
            json={
                "task_id": task_id,
                "repo_id": "a1-repo",
                "base_ref": "main",
                "working_branch": "feat/a1-test",
                "actor": "agent-2",
                "idempotency_key": "a1-ws-1",
            },
        )
        assert w_resp.status_code == 201
        ws_id = w_resp.json()["workspace_id"]
        ws_path = Path(w_resp.json()["workspace_path"])

        # Modify file and commit
        (ws_path / "feature.py").write_text("x = 1\n", encoding="utf-8")
        c_resp = client.post(
            f"/api/v1/workspaces/{ws_id}/commit",
            headers=auth_headers,
            json={"message": "feat: add feature", "files": ["feature.py"], "actor": "agent-2", "idempotency_key": "a1-c1"},
        )
        assert c_resp.status_code == 200
        commit_sha = c_resp.json()["commit_sha"]

        # 1. Arbitrary approval_token / approval_flags without approval_id -> 422; unknown approval_id -> 403
        legacy_pub = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_flags": {"external_publish_approved": True},
                "approval_token": "arbitrary-string-token",
                "idempotency_key": "a1-pub-bad",
            },
        )
        assert legacy_pub.status_code == 422

        unapproved = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": "nonexistent-approval-id",
                "idempotency_key": "a1-pub-bad-id",
            },
        )
        assert unapproved.status_code == 403

        # 2. Missing idempotency_key MUST return 422
        no_idem = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": "some-approval-id",
            },
        )
        assert no_idem.status_code == 422

        # Request & confirm server-side approval
        apr = client.post(
            f"/api/v1/workspaces/{ws_id}/approvals",
            headers=auth_headers,
            json={"actor": "agent-2", "commit_sha": commit_sha, "idempotency_key": "a1-apr-1"},
        )
        assert apr.status_code == 201
        approval_id = apr.json()["approval_id"]
        conf = client.post(
            f"/api/v1/approvals/{approval_id}/confirm",
            headers=auth_headers,
            json={
                "approver_id": "admin-1",
                "approver_role": "admin",
                "approval_source": "telegram",
                "confirmation_ref": "tg-approved-123",
                "decision": "approved",
                "commit_sha": commit_sha,
            },
        )
        assert conf.status_code == 200

        # 3. Valid approval + idempotency_key -> 200 published (no silent merge to main)
        pub1 = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": approval_id,
                "expected_commit_sha": commit_sha,
                "idempotency_key": "a1-pub-1",
            },
        )
        assert pub1.status_code == 200
        assert pub1.json()["commit_sha"] == commit_sha
        assert pub1.json()["remote_ref"] == "refs/heads/feat/a1-test"

        # 4. Replay with same idempotency_key does not duplicate audit events or fail
        pub2 = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": approval_id,
                "expected_commit_sha": commit_sha,
                "idempotency_key": "a1-pub-1",
            },
        )
        assert pub2.status_code == 200
        assert pub2.json()["commit_sha"] == commit_sha

        events = client.get(f"/api/v1/workspaces/{ws_id}/events", headers=auth_headers).json()
        publish_events = [e for e in events if e["operation"] == "publish"]
        assert len(publish_events) == 1

        # Verify main was NOT merged
        main_sha = subprocess.run(
            ["git", "--git-dir", str(bare_dir), "rev-parse", "refs/heads/main"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert main_sha != commit_sha

        # 5. Cleanup -> subsequent publish returns 409 conflict
        assert client.post(f"/api/v1/workspaces/{ws_id}/cleanup", headers=auth_headers, json={"actor": "agent-2"}).status_code == 200
        pub_after_clean = client.post(
            f"/api/v1/workspaces/{ws_id}/publish",
            headers=auth_headers,
            json={
                "actor": "agent-2",
                "approval_id": approval_id,
                "idempotency_key": "a1-pub-after-clean",
            },
        )
        assert pub_after_clean.status_code == 409
    finally:
        app.dependency_overrides.pop(get_workspace_service, None)
        app.dependency_overrides.pop(get_sandbox_manager, None)


def test_a4_failed_provisioning_cleanup_and_sandbox_disconnect(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Verify A4: failed clone cleans partial workspace dir; sandbox disconnect records failure cleanly; non-local clone disables redirects."""
    _seed_task(db_session, "t-a4")
    ws_base = tmp_path / "ws_base"
    ws_base.mkdir()

    executed_cmds: list[str] = []
    adapter = MagicMock(spec=SandboxProviderAdapter)
    adapter.provider_name = "smolvm"
    adapter.capabilities.return_value = {k: CapabilityStatus.VERIFIED for k in ("provision", "exec", "snapshot", "ssh")}
    adapter.discover.return_value = [
        SandboxProfile(
            profile_id="smolvm:bves",
            provider="smolvm",
            resource_id="Bves",
            os="linux",
            arch="arm64",
            cpu_cores=2,
            ram_mb=2048,
            disk_mb=4096,
            network_policy="nat",
            isolation_level="microvm",
            capabilities={k: "verified" for k in ("provision", "exec", "snapshot", "ssh")},
            health_status="healthy",
            availability="available",
        )
    ]

    def fail_on_clone(_rid: str, cmd: str | list[str], **_kwargs) -> ExecutionOutput:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
        executed_cmds.append(cmd_str)
        if "git" in cmd_str and "clone" in cmd_str:
            return ExecutionOutput(exit_code=128, stdout="", stderr="fatal: sandbox disconnected mid-clone", duration_sec=0.1)
        return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)

    adapter.execute.side_effect = fail_on_clone
    mgr = SandboxManager(providers={"smolvm": adapter})
    svc = WorkspaceService(mgr, workspace_base_dir=str(ws_base))

    svc.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="gh-ucol",
            name="Bvesroy/ucol",
            remote_url="https://github.com/Bvesroy/ucol.git",
            default_branch="main",
            allowed_branches=["feat/*"],
        ),
    )

    with pytest.raises(WorkspaceConflictError):
        svc.create_workspace(
            db_session,
            WorkspaceCreateRequest(
                task_id="t-a4",
                repo_id="gh-ucol",
                base_ref="main",
                working_branch="feat/a4-fail",
                idempotency_key="a4-ws-fail",
            ),
        )

    # 1. Verify redirect/protocol hardening flags were passed on non-local clone
    clone_cmd = next(c for c in executed_cmds if "clone" in c)
    assert "http.followRedirects=false" in clone_cmd
    assert "protocol.file.allow=never" in clone_cmd
    assert "protocol.ext.allow=never" in clone_cmd

    # 2. Verify cleanup command (rm -rf) was invoked after failed provisioning
    assert any("rm -rf" in c for c in executed_cmds)


@pytest.mark.skipif(
    not os.environ.get("UCOL_LIVE_GITHUB_TEST"),
    reason="Opt-in real GitHub + SmolVM test (set UCOL_LIVE_GITHUB_TEST=1)",
)
def test_a2_optin_real_github_test_repo(db_session: Session) -> None:
    """Opt-in test against a real GitHub repo (UCOL_GITHUB_TEST_REPO or Bvesroy/ucol) in real SmolVM."""
    provider = SmolVMProvider()
    if provider._resolve_binary() is None:
        pytest.skip("smolvm binary not available")

    repo_url = os.environ.get("UCOL_GITHUB_TEST_REPO", "https://github.com/Bvesroy/ucol.git")
    token = os.environ.get("UCOL_GITHUB_TEST_TOKEN")
    _seed_task(db_session, "t-a2-live")

    mgr = SandboxManager(providers={"smolvm": provider})
    svc = WorkspaceService(mgr)
    svc.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="live-gh-test",
            name="live/gh-test",
            remote_url=repo_url,
            default_branch="main",
            allowed_branches=["feat/*", "test/*"],
        ),
    )

    ws, created = svc.create_workspace(
        db_session,
        WorkspaceCreateRequest(
            task_id="t-a2-live",
            repo_id="live-gh-test",
            base_ref="main",
            working_branch=f"test/phase31-{uuid.uuid4().hex[:6]}",
            actor="agent-1-accept",
            idempotency_key=f"live-a2-{uuid.uuid4().hex[:8]}",
        ),
        token=token,
    )
    assert created is True
    try:
        # Controlled file change + status + diff + commit inside real SmolVM
        provider.execute(
            "Bves",
            f"cd {ws.workspace_path} && echo 'phase3.1' > _accept_test.txt",
            timeout_sec=15,
        )
        status = svc.get_status(db_session, ws.workspace_id)
        assert status.dirty is True
        diff = svc.get_diff(db_session, ws.workspace_id)
        assert "_accept_test.txt" in diff.diff or status.changed_files

        commit = svc.commit_changes(
            db_session,
            ws.workspace_id,
            WorkspaceCommitRequest(
                message="test: controlled Phase 3.1 verification commit",
                files=["_accept_test.txt"],
                actor="agent-1-accept",
                idempotency_key=f"live-c-{uuid.uuid4().hex[:8]}",
            ),
        )
        assert len(commit.commit_sha) == 40

        # Only push to remote if dedicated write repo + token explicitly provided
        if os.environ.get("UCOL_GITHUB_TEST_REPO") and token:
            apr, _ = svc.request_publish_approval(
                db_session,
                ws.workspace_id,
                PublishApprovalCreateRequest(
                    actor="agent-1-accept",
                    commit_sha=commit.commit_sha,
                    idempotency_key=f"live-apr-{uuid.uuid4().hex[:8]}",
                ),
            )
            confirmed = svc.confirm_publish_approval(
                db_session,
                apr.approval_id,
                PublishApprovalConfirmRequest(
                    approver_id="admin-1",
                    approver_role="admin",
                    approval_source="cli",
                    confirmation_ref="optin-live-approval",
                    decision="approved",
                    commit_sha=commit.commit_sha,
                ),
            )
            pub = svc.publish_changes(
                db_session,
                ws.workspace_id,
                WorkspacePublishRequest(
                    actor="agent-1-accept",
                    approval_id=confirmed.approval_id,
                    expected_commit_sha=commit.commit_sha,
                    idempotency_key=f"live-p-{uuid.uuid4().hex[:8]}",
                ),
                token=token,
            )
            assert pub.commit_sha == commit.commit_sha
    finally:
        svc.cleanup_workspace(db_session, ws.workspace_id)
