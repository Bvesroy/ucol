"""Phase 3 security tests: URL policy, branch protection, publish approval, and credential scrubbing."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock
import uuid

import pytest
from sqlalchemy.orm import Session

from app.models.task import Task
from app.models.workspace import WorkspaceAuditEventModel, WorkspaceModel
from app.providers.base import ExecutionOutput, SandboxProviderAdapter
from app.schemas.execution import CapabilityStatus, SandboxProfile
from app.schemas.workspace import (
    PublishApprovalCreateRequest,
    RepositoryRegisterRequest,
    WorkspaceCommitRequest,
    WorkspaceCreateRequest,
    WorkspacePublishApprovalFlags,
    WorkspacePublishRequest,
)
from app.security.repo_policy import (
    RepositoryPolicyError,
    build_scoped_git_env,
    enforce_publish_approval,
    matches_allowed_branches,
    scrub_git_output,
    validate_branch_name,
    validate_repository_url,
)
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceService


def _create_task(db: Session) -> Task:
    task = Task(
        id=str(uuid.uuid4()),
        source="telegram",
        external_user_id="tg-sec-test",
        input_text="Phase 3 security test",
        idempotency_key=f"sec-task-{uuid.uuid4().hex[:8]}",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _make_mock_manager() -> tuple[SandboxManager, MagicMock]:
    profile = SandboxProfile(
        profile_id="smolvm:sec-vm",
        provider="smolvm",
        resource_id="sec-vm",
        os="linux",
        arch="arm64",
        cpu_cores=2,
        ram_mb=1024,
        disk_mb=4096,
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
    return SandboxManager(providers={"smolvm": adapter}), adapter


# ---------------------------------------------------------------------------
# 1. Malicious URL rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///tmp/bare.git",
        "/tmp/bare.git",
        "ext::sh -c id% /tmp/repo",
        "javascript:alert(1)",
        "data:text/plain,hello",
        "vbscript:msgbox(1)",
        "https://user:secretpass@github.com/Bvesroy/ucol.git",
        "https://token@github.com/Bvesroy/ucol.git",
        "ssh://user@github.com/Bvesroy/ucol.git",
        "ssh://git:pass@github.com/Bvesroy/ucol.git",
        "http://github.com/Bvesroy/ucol.git",
        "https://evil.com/Bvesroy/ucol.git",
        "https://github.com/Bvesroy/../etc/passwd",
        "https://github.com/",
        "",
        "   ",
        "https://github.com/Bvesroy/ucol.git\x00evil",
    ],
)
def test_validate_repository_url_rejects_malicious_and_unapproved_urls(
    bad_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", raising=False)
    with pytest.raises(RepositoryPolicyError):
        validate_repository_url(bad_url, allow_local_bare=False)


def test_validate_repository_url_allows_valid_github_https_and_ssh() -> None:
    url_https, host_https = validate_repository_url("https://github.com/Bvesroy/ucol.git")
    assert url_https == "https://github.com/Bvesroy/ucol.git"
    assert host_https == "github.com"

    url_ssh, host_ssh = validate_repository_url("ssh://git@github.com/Bvesroy/ucol.git")
    assert url_ssh == "ssh://git@github.com/Bvesroy/ucol.git"
    assert host_ssh == "github.com"


def test_validate_repository_url_local_bare_optin_still_blocks_traversal() -> None:
    url, host = validate_repository_url("file:///tmp/safe/repo.git", allow_local_bare=True)
    assert url == "file:///tmp/safe/repo.git"
    assert host == "local"

    with pytest.raises(RepositoryPolicyError):
        validate_repository_url("file:///tmp/../etc/passwd", allow_local_bare=True)


# ---------------------------------------------------------------------------
# 2. Protected & invalid branch rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_branch",
    [
        "main",
        "MAIN",
        "master",
        "refs/heads/main",
        "refs/heads/master",
        "-c",
        "--force",
        "-u",
        "feat/bad..branch",
        "feat/bad~1",
        "feat/bad^2",
        "feat/bad:ref",
        "feat/bad@{0}",
        "feat/bad.lock",
        "feat/bad.",
        "/feat/leading-slash",
        "feat/trailing-slash/",
        "feat/with space",
        "",
        "   ",
    ],
)
def test_validate_branch_name_rejects_protected_and_invalid_names(bad_branch: str) -> None:
    with pytest.raises(RepositoryPolicyError):
        validate_branch_name(bad_branch)


def test_validate_branch_name_allows_safe_working_branches() -> None:
    assert validate_branch_name("feat/phase3-task-1") == "feat/phase3-task-1"
    assert validate_branch_name("fix/auth-check") == "fix/auth-check"
    assert validate_branch_name("agent/run-42") == "agent/run-42"


def test_matches_allowed_branches_glob_patterns() -> None:
    patterns = ["feat/*", "fix/*", "agent/*"]
    assert matches_allowed_branches("feat/new-api", patterns) is True
    assert matches_allowed_branches("fix/bug-1", patterns) is True
    assert matches_allowed_branches("release/v1", patterns) is False


# ---------------------------------------------------------------------------
# 3. Unapproved publish rejection & branch policy in WorkspaceService
# ---------------------------------------------------------------------------


def test_enforce_publish_approval_rejects_false_or_missing() -> None:
    with pytest.raises(RepositoryPolicyError) as exc_info:
        enforce_publish_approval({"external_publish_approved": False})
    assert exc_info.value.code == "publish_approval_required"

    with pytest.raises(RepositoryPolicyError):
        enforce_publish_approval(WorkspacePublishApprovalFlags(external_publish_approved=False))

    with pytest.raises(RepositoryPolicyError):
        enforce_publish_approval(None)

    enforce_publish_approval({"external_publish_approved": True})
    enforce_publish_approval(WorkspacePublishApprovalFlags(external_publish_approved=True))


def test_workspace_service_rejects_unapproved_publish(
    db_session: Session, tmp_path: Path
) -> None:
    manager, adapter = _make_mock_manager()
    service = WorkspaceService(
        sandbox_manager=manager,
        workspace_base_dir=str(tmp_path / "ws"),
    )
    task = _create_task(db_session)
    service.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="ucol",
            name="Bvesroy/ucol",
            remote_url="https://github.com/Bvesroy/ucol.git",
        ),
    )

    ws = WorkspaceModel(
        workspace_id=str(uuid.uuid4()),
        task_id=task.id,
        repo_id="ucol",
        remote_url="https://github.com/Bvesroy/ucol.git",
        sandbox_id="smolvm:sec-vm",
        provider="smolvm",
        workspace_path=str(tmp_path / "ws" / "ws-unapproved"),
        base_ref="main",
        working_branch="feat/unapproved-pub",
        base_commit="abc123",
        head_commit="def456",
        status="committed",
        idempotency_key=f"ws-unapproved-{uuid.uuid4().hex[:8]}",
    )
    db_session.add(ws)
    db_session.commit()

    def clean_exec(_rid: str, cmd: str | list[str], **_kwargs) -> ExecutionOutput:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
        if "remote get-url origin" in cmd_str:
            return ExecutionOutput(
                exit_code=0,
                stdout="https://github.com/Bvesroy/ucol.git\n",
                stderr="",
                duration_sec=0.01,
            )
        if "rev-parse --abbrev-ref HEAD" in cmd_str:
            return ExecutionOutput(
                exit_code=0,
                stdout="feat/unapproved-pub\n",
                stderr="",
                duration_sec=0.01,
            )
        if "status --porcelain" in cmd_str:
            return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)
        if "rev-parse HEAD" in cmd_str:
            return ExecutionOutput(exit_code=0, stdout="def456\n", stderr="", duration_sec=0.01)
        return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)

    adapter.execute.side_effect = clean_exec

    # 1. Missing / unknown approval_id -> rejected
    with pytest.raises(RepositoryPolicyError) as exc_info:
        service.publish_changes(
            db_session,
            ws.workspace_id,
            WorkspacePublishRequest(
                actor="agent-2",
                approval_id="nonexistent-approval-id",
                idempotency_key="pub-denied-1",
            ),
            manager=manager,
        )
    assert exc_info.value.code == "publish_approval_required"
    assert not any(" push " in f" {c.args[1]} " for c in adapter.execute.call_args_list)

    # 2. Unconfirmed (status='requested') approval_id -> rejected
    approval, _ = service.request_publish_approval(
        db_session,
        ws.workspace_id,
        PublishApprovalCreateRequest(
            actor="agent-2",
            commit_sha="def456",
            idempotency_key="apr-unconfirmed-1",
        ),
    )
    with pytest.raises(RepositoryPolicyError) as exc_info2:
        service.publish_changes(
            db_session,
            ws.workspace_id,
            WorkspacePublishRequest(
                actor="agent-2",
                approval_id=approval.approval_id,
                idempotency_key="pub-denied-2",
            ),
            manager=manager,
        )
    assert exc_info2.value.code == "approval_requested"
    assert not any(" push " in f" {c.args[1]} " for c in adapter.execute.call_args_list)


# ---------------------------------------------------------------------------
# 4. Credential scoping & scrubbing in diffs/logs/audit events/DB
# ---------------------------------------------------------------------------


def test_build_scoped_git_env_and_scrub_git_output() -> None:
    secret_tok = "ghp_superSecretTokenValue12345"
    env = build_scoped_git_env(secret_tok)
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert "extraheader" in env["GIT_CONFIG_KEY_0"]
    assert secret_tok in env["GIT_CONFIG_VALUE_0"]
    assert secret_tok not in os.environ.values()

    raw = (
        f"fatal: could not read from https://x-access-token:{secret_tok}@github.com/Bvesroy/ucol.git\n"
        "Authorization: Bearer tok_live_abc123xyz\n"
        "API_KEY=sk-proj-verysecretkey123456\n"
    )
    scrubbed = scrub_git_output(raw, extra_secrets=[secret_tok])
    assert secret_tok not in scrubbed
    assert "tok_live_abc123xyz" not in scrubbed
    assert "sk-proj-verysecretkey123456" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_credential_scrubbing_in_diff_audit_events_and_clone_errors(
    db_session: Session, tmp_path: Path
) -> None:
    manager, adapter = _make_mock_manager()
    service = WorkspaceService(
        sandbox_manager=manager,
        workspace_base_dir=str(tmp_path / "ws"),
    )
    task = _create_task(db_session)
    service.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="ucol",
            name="Bvesroy/ucol",
            remote_url="https://github.com/Bvesroy/ucol.git",
        ),
    )

    transient_token = "custom_transient_pat_998877"
    # Simulate clone failure leaking the transient token in stderr
    def fail_on_clone(_rid: str, cmd: str | list[str], **_kwargs) -> ExecutionOutput:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
        if cmd_str.startswith("mkdir"):
            return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)
        return ExecutionOutput(
            exit_code=128,
            stdout="",
            stderr=f"fatal: auth failed with token {transient_token} and ghp_leak123456789",
            duration_sec=0.05,
        )

    adapter.execute.side_effect = fail_on_clone
    with pytest.raises(Exception):
        service.create_workspace(
            db_session,
            WorkspaceCreateRequest(
                task_id=task.id,
                repo_id="ucol",
                base_ref="main",
                working_branch="feat/scrub-clone",
                sandbox_id="smolvm:sec-vm",
                actor="agent-2",
                idempotency_key=f"ws-fail-{uuid.uuid4().hex[:8]}",
            ),
            manager=manager,
            token=transient_token,
        )

    failed_ws = db_session.query(WorkspaceModel).filter_by(working_branch="feat/scrub-clone").one()
    assert failed_ws.status == "failed"
    err_str = str(failed_ws.error)
    assert transient_token not in err_str
    assert "ghp_leak123456789" not in err_str
    assert "[REDACTED]" in err_str

    # Now test diff & commit audit event scrubbing on a ready workspace
    ws_ready = WorkspaceModel(
        workspace_id=str(uuid.uuid4()),
        task_id=task.id,
        repo_id="ucol",
        remote_url="https://github.com/Bvesroy/ucol.git",
        sandbox_id="smolvm:sec-vm",
        provider="smolvm",
        workspace_path=str(tmp_path / "ws" / "ws-scrub-ready"),
        base_ref="main",
        working_branch="feat/scrub-diff",
        base_commit="111111",
        head_commit="111111",
        status="ready",
        idempotency_key=f"ws-ready-{uuid.uuid4().hex[:8]}",
    )
    db_session.add(ws_ready)
    db_session.commit()

    def diff_and_commit_exec(_rid: str, cmd: str | list[str], **_kwargs) -> ExecutionOutput:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
        if "git -C" in cmd_str and "diff" in cmd_str and "--cached" not in cmd_str:
            return ExecutionOutput(
                exit_code=0,
                stdout="diff --git a/cfg.py b/cfg.py\n+TOKEN=ghp_diffSecretToken98765\n+AUTH='Bearer bear_tok_555'\n",
                stderr="",
                duration_sec=0.01,
            )
        if "rev-parse --abbrev-ref" in cmd_str:
            return ExecutionOutput(exit_code=0, stdout="feat/scrub-diff\n", stderr="", duration_sec=0.01)
        if "diff --cached --name-only" in cmd_str:
            return ExecutionOutput(exit_code=0, stdout="cfg.py\n", stderr="", duration_sec=0.01)
        if "rev-parse HEAD" in cmd_str:
            return ExecutionOutput(exit_code=0, stdout="222222\n", stderr="", duration_sec=0.01)
        return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)

    adapter.execute.side_effect = diff_and_commit_exec

    diff_resp = service.get_diff(db_session, ws_ready.workspace_id, manager=manager)
    assert "ghp_diffSecretToken98765" not in diff_resp.diff
    assert "bear_tok_555" not in diff_resp.diff
    assert "[REDACTED]" in diff_resp.diff

    service.commit_changes(
        db_session,
        ws_ready.workspace_id,
        WorkspaceCommitRequest(
            message="feat: update config with ghp_commitSecretToken99999",
            files=["cfg.py"],
            actor="agent-2",
            idempotency_key="commit-scrub-1",
        ),
        manager=manager,
    )
    events = db_session.query(WorkspaceAuditEventModel).filter_by(workspace_id=ws_ready.workspace_id).all()
    assert len(events) == 1
    assert "ghp_commitSecretToken99999" not in events[0].message
    assert "[REDACTED]" in events[0].message
