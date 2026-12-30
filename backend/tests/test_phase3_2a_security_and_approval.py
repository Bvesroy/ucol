"""Phase 3.2A Mission G tests: remote trust, branch enforcement, dirty worktree, server-side approvals, concurrency, reconciliation, recovery, and artifact provenance."""

from __future__ import annotations

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import os
from pathlib import Path
import subprocess
import threading
import time
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.api.repositories import get_workspace_service
from app.api.sandboxes import get_sandbox_manager
from app.database import Base
from app.main import app
from app.models.task import Task
from app.models.workspace import PublishApprovalModel, WorkspaceModel, utcnow
from app.providers.base import CollectedArtifact, ExecutionOutput, ProvisionSpec, SandboxProviderAdapter
from app.schemas.execution import CapabilityStatus, SandboxProfile
from app.schemas.workspace import (
    ApprovalStatus,
    PublishApprovalConfirmRequest,
    PublishApprovalCreateRequest,
    RepositoryRegisterRequest,
    WorkspaceCommitRequest,
    WorkspaceCreateRequest,
    WorkspacePublishRequest,
    WorkspaceStatus,
)
from app.security.repo_policy import ArtifactIntegrityError, RepositoryPolicyError
from app.services import execution_service
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceConflictError, WorkspaceService


class _RealGitSandboxAdapter(SandboxProviderAdapter):
    """Sandbox adapter executing real git commands inside isolated temp directories."""

    provider_name = "smolvm"

    def __init__(self, fail_once_on_substring: str | None = None) -> None:
        self.executed_cmds: list[str] = []
        self._fail_once_on_substring = fail_once_on_substring
        self._failed_once = False
        self._lock = threading.Lock()
        self._profile = SandboxProfile(
            profile_id="smolvm:p32-git",
            provider="smolvm",
            resource_id="p32-git",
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

    def discover(self) -> list[SandboxProfile]:
        return [self._profile]

    def capabilities(self) -> dict[str, CapabilityStatus]:
        return dict(self._profile.capabilities)

    def health_check(self) -> dict[str, str]:
        return {"status": "healthy"}

    def list_resources(self) -> list[dict[str, str]]:
        return [{"resource_id": self._profile.resource_id}]

    def provision(self, spec: ProvisionSpec) -> SandboxProfile:
        return self._profile

    def allocate(self, resource_id: str, session_id: str) -> dict[str, str]:
        return {"sandbox_id": self._profile.profile_id, "state": "running"}

    def connect(self, resource_id: str) -> dict[str, str]:
        return {"sandbox_id": self._profile.profile_id, "connected": "true"}

    def execute(
        self,
        resource_id: str,
        command: str | list[str],
        *,
        working_dir: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int = 120,
    ) -> ExecutionOutput:
        cmd_str = command if isinstance(command, str) else " ".join(command)
        with self._lock:
            self.executed_cmds.append(cmd_str)
            should_fail = (
                self._fail_once_on_substring is not None
                and not self._failed_once
                and self._fail_once_on_substring in cmd_str
            )
            if should_fail:
                self._failed_once = True
        if should_fail:
            raise RuntimeError("Simulated crash immediately after git push before DB commit")

        proc_env = {**os.environ, **env} if env else None
        start = time.monotonic()
        proc = subprocess.run(
            cmd_str,
            shell=True,
            cwd=working_dir,
            env=proc_env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        return ExecutionOutput(
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_sec=time.monotonic() - start,
            command=cmd_str,
        )

    def collect_artifacts(
        self,
        resource_id: str,
        working_dir: str,
        paths: list[str] | None = None,
    ) -> list[CollectedArtifact]:
        return [CollectedArtifact.from_bytes("provenance.txt", b"verified-bytes-v3.2\n")]

    def checkpoint(self, resource_id: str, label: str) -> str:
        return f"snap-{label}"

    def restore(self, resource_id: str, checkpoint_id: str) -> bool:
        return True

    def terminate(self, resource_id: str) -> bool:
        return True


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_remote(tmp_path: Path, name: str = "approved.git", extra_branches: tuple[str, ...] = ()) -> tuple[Path, str]:
    bare = tmp_path / name
    bare.mkdir(parents=True, exist_ok=True)
    _run_git(bare, "init", "--bare", "--initial-branch=main")

    seed = tmp_path / f"seed-{name}"
    seed.mkdir(parents=True, exist_ok=True)
    _run_git(seed, "init", "--initial-branch=main")
    _run_git(seed, "config", "user.name", "Seed")
    _run_git(seed, "config", "user.email", "seed@ucol.local")
    (seed / "README.md").write_text("# UCOL\n", encoding="utf-8")
    (seed / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _run_git(seed, "add", "-A")
    _run_git(seed, "commit", "-m", "chore: init")
    _run_git(seed, "remote", "add", "origin", str(bare))
    _run_git(seed, "push", "-u", "origin", "main")
    base_sha = _run_git(seed, "rev-parse", "HEAD")

    for branch in extra_branches:
        _run_git(seed, "checkout", "-b", branch)
        (seed / f"{branch.replace('/', '_')}.txt").write_text(branch, encoding="utf-8")
        _run_git(seed, "add", "-A")
        _run_git(seed, "commit", "-m", f"seed {branch}")
        _run_git(seed, "push", "origin", branch)
        _run_git(seed, "checkout", "main")

    return bare, base_sha


@pytest.fixture()
def p32_http_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path], None, None]:
    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    monkeypatch.setattr(execution_service, "ARTIFACTS_BASE_DIR", tmp_path / "artifacts")
    ws_base = tmp_path / "workspaces"
    ws_base.mkdir(parents=True, exist_ok=True)

    adapter = _RealGitSandboxAdapter()
    manager = SandboxManager(providers={"smolvm": adapter})
    service = WorkspaceService(sandbox_manager=manager, workspace_base_dir=str(ws_base))

    app.dependency_overrides[get_sandbox_manager] = lambda: manager
    app.dependency_overrides[get_workspace_service] = lambda: service
    try:
        yield adapter, manager, service, ws_base
    finally:
        app.dependency_overrides.pop(get_sandbox_manager, None)
        app.dependency_overrides.pop(get_workspace_service, None)


def _create_task(client: TestClient, auth_headers: dict[str, str]) -> str:
    resp = client.post(
        "/api/v1/tasks",
        headers=auth_headers,
        json={
            "source": "telegram",
            "external_user_id": "tg-p32",
            "input_text": "Phase 3.2A security test",
            "idempotency_key": f"p32-task-{uuid.uuid4().hex[:8]}",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _register_and_create_ws(
    client: TestClient,
    auth_headers: dict[str, str],
    bare: Path,
    *,
    repo_id: str = "ucol-p32",
    branch: str = "feat/p32-test",
    allowed_branches: list[str] | None = None,
) -> tuple[str, Path]:
    task_id = _create_task(client, auth_headers)
    reg = client.post(
        "/api/v1/repositories",
        headers=auth_headers,
        json={
            "repo_id": repo_id,
            "name": f"local/{repo_id}",
            "remote_url": str(bare),
            "default_branch": "main",
            "allowed_branches": allowed_branches or ["feat/*", "fix/*"],
        },
    )
    assert reg.status_code in (200, 201), reg.text

    ws = client.post(
        "/api/v1/workspaces",
        headers=auth_headers,
        json={
            "task_id": task_id,
            "repo_id": repo_id,
            "base_ref": "main",
            "working_branch": branch,
            "actor": "agent-2",
            "idempotency_key": f"ws-{uuid.uuid4().hex[:8]}",
        },
    )
    assert ws.status_code == 201, ws.text
    data = ws.json()
    return data["workspace_id"], Path(data["workspace_path"])


def _commit_file(
    client: TestClient,
    auth_headers: dict[str, str],
    ws_id: str,
    ws_path: Path,
    filename: str = "app.py",
    content: str = "VALUE = 2\n",
) -> str:
    (ws_path / filename).write_text(content, encoding="utf-8")
    cm = client.post(
        f"/api/v1/workspaces/{ws_id}/commit",
        headers=auth_headers,
        json={
            "message": f"feat: update {filename}",
            "files": [filename],
            "actor": "agent-2",
            "idempotency_key": f"cm-{uuid.uuid4().hex[:8]}",
        },
    )
    assert cm.status_code == 200, cm.text
    return cm.json()["commit_sha"]


def _request_and_confirm_approval(
    client: TestClient,
    auth_headers: dict[str, str],
    ws_id: str,
    commit_sha: str,
    *,
    ttl_sec: int = 900,
) -> str:
    apr = client.post(
        f"/api/v1/workspaces/{ws_id}/approvals",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "commit_sha": commit_sha,
            "ttl_sec": ttl_sec,
            "idempotency_key": f"apr-{uuid.uuid4().hex[:8]}",
        },
    )
    assert apr.status_code == 201, apr.text
    approval_id = apr.json()["approval_id"]

    conf = client.post(
        f"/api/v1/approvals/{approval_id}/confirm",
        headers=auth_headers,
        json={
            "approver_id": "tg-admin-1",
            "approver_role": "admin",
            "approval_source": "telegram",
            "confirmation_ref": f"cb-{uuid.uuid4().hex[:8]}",
            "decision": "approved",
            "commit_sha": commit_sha,
        },
    )
    assert conf.status_code == 200, conf.text
    assert conf.json()["status"] == "approved"
    return approval_id


# ---------------------------------------------------------------------------
# 1. Tampered origin remote
# ---------------------------------------------------------------------------


def test_scenario_1_tampered_origin_remote_rejected_and_audited(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    approved_bare, _ = _init_bare_remote(tmp_path, "approved.git")
    evil_bare = tmp_path / "evil.git"
    evil_bare.mkdir(parents=True, exist_ok=True)
    _run_git(evil_bare, "init", "--bare", "--initial-branch=main")

    ws_id, ws_path = _register_and_create_ws(client, auth_headers, approved_bare, branch="feat/remote-trust")
    commit_sha = _commit_file(client, auth_headers, ws_id, ws_path)
    approval_id = _request_and_confirm_approval(client, auth_headers, ws_id, commit_sha)

    # Tamper with git remote origin inside the workspace
    _run_git(ws_path, "remote", "set-url", "origin", str(evil_bare))

    pub = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "approval_id": approval_id,
            "expected_commit_sha": commit_sha,
            "idempotency_key": "pub-tampered-remote",
        },
    )
    assert pub.status_code == 403
    assert pub.json()["error"]["code"] == "remote_url_mismatch"

    # Checkout must also reject tampered remote
    co = client.post(
        f"/api/v1/workspaces/{ws_id}/checkout",
        headers=auth_headers,
        json={
            "ref": "feat/remote-trust-2",
            "create_branch": True,
            "actor": "agent-2",
            "idempotency_key": "co-tampered-remote",
        },
    )
    assert co.status_code == 403
    assert co.json()["error"]["code"] == "remote_url_mismatch"

    events = client.get(f"/api/v1/workspaces/{ws_id}/events", headers=auth_headers).json()
    assert any(ev["operation"] == "security_remote_mismatch" for ev in events)

    # Unapproved remote must have received NO refs/updates
    assert (
        subprocess.run(
            ["git", "ls-remote", str(evil_bare)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == ""
    )


# ---------------------------------------------------------------------------
# 2. Branch policy at every boundary & detached HEAD
# ---------------------------------------------------------------------------


def test_scenario_2_branch_policy_and_detached_head_rejected(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    bare, _ = _init_bare_remote(
        tmp_path,
        "branch-policy.git",
        extra_branches=("master", "release/v1", "feat/allowed-existing"),
    )
    ws_id, ws_path = _register_and_create_ws(
        client,
        auth_headers,
        bare,
        repo_id="branch-repo",
        branch="feat/initial-branch",
        allowed_branches=["feat/*", "fix/*"],
    )

    # checkout_ref(create_branch=False) -> protected & disallowed branches rejected with 403
    for bad_ref in ("main", "master", "release/v1"):
        resp = client.post(
            f"/api/v1/workspaces/{ws_id}/checkout",
            headers=auth_headers,
            json={
                "ref": bad_ref,
                "create_branch": False,
                "actor": "agent-2",
                "idempotency_key": f"co-bad-{bad_ref}",
            },
        )
        assert resp.status_code == 403, f"Expected 403 for {bad_ref}, got {resp.status_code}: {resp.text}"

    # Unexpected branch switch before commit -> 403 + security_branch_mismatch
    _run_git(ws_path, "checkout", "-b", "feat/rogue-switch")
    (ws_path / "rogue.txt").write_text("rogue\n", encoding="utf-8")
    cm_rogue = client.post(
        f"/api/v1/workspaces/{ws_id}/commit",
        headers=auth_headers,
        json={
            "message": "rogue commit",
            "files": ["rogue.txt"],
            "actor": "agent-2",
            "idempotency_key": "cm-rogue",
        },
    )
    assert cm_rogue.status_code == 403
    assert cm_rogue.json()["error"]["code"] == "branch_mismatch"

    # Detached HEAD before commit -> 403 + security_branch_mismatch
    _run_git(ws_path, "checkout", "--detach", "HEAD")
    cm_detach = client.post(
        f"/api/v1/workspaces/{ws_id}/commit",
        headers=auth_headers,
        json={
            "message": "detached commit",
            "files": ["rogue.txt"],
            "actor": "agent-2",
            "idempotency_key": "cm-detach",
        },
    )
    assert cm_detach.status_code == 403
    assert cm_detach.json()["error"]["code"] == "branch_mismatch"

    # Switch back to expected working branch, commit cleanly, get approval
    (ws_path / "rogue.txt").unlink()
    _run_git(ws_path, "checkout", "feat/initial-branch")
    commit_sha = _commit_file(client, auth_headers, ws_id, ws_path, "app.py", "VALUE = 42\n")
    approval_id = _request_and_confirm_approval(client, auth_headers, ws_id, commit_sha)

    # Unexpected branch switch before publish -> 403
    _run_git(ws_path, "checkout", "main")
    pub_main = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "approval_id": approval_id,
            "idempotency_key": "pub-switched-main",
        },
    )
    assert pub_main.status_code == 403
    assert pub_main.json()["error"]["code"] == "branch_mismatch"

    # Detached HEAD before publish -> 403
    _run_git(ws_path, "checkout", "--detach", commit_sha)
    pub_detach = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "approval_id": approval_id,
            "idempotency_key": "pub-detached",
        },
    )
    assert pub_detach.status_code == 403
    assert pub_detach.json()["error"]["code"] == "branch_mismatch"

    events = client.get(f"/api/v1/workspaces/{ws_id}/events", headers=auth_headers).json()
    branch_mismatch_events = [ev for ev in events if ev["operation"] == "security_branch_mismatch"]
    assert len(branch_mismatch_events) >= 4


# ---------------------------------------------------------------------------
# 3. Dirty worktree before publish
# ---------------------------------------------------------------------------


def test_scenario_3_dirty_worktree_before_publish_rejected_409(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    bare, _ = _init_bare_remote(tmp_path, "dirty.git")
    ws_id, ws_path = _register_and_create_ws(client, auth_headers, bare, branch="feat/dirty-check")
    commit_sha = _commit_file(client, auth_headers, ws_id, ws_path)
    approval_id = _request_and_confirm_approval(client, auth_headers, ws_id, commit_sha)

    # 3a. Modified tracked file (unstaged)
    orig_readme = (ws_path / "README.md").read_text(encoding="utf-8")
    (ws_path / "README.md").write_text("# Dirty unstaged\n", encoding="utf-8")
    r_unstaged = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": approval_id, "idempotency_key": "pub-unstaged"},
    )
    assert r_unstaged.status_code == 409
    assert r_unstaged.json()["error"]["code"] == "dirty_worktree"

    # 3b. Staged-but-uncommitted file
    _run_git(ws_path, "add", "README.md")
    r_staged = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": approval_id, "idempotency_key": "pub-staged"},
    )
    assert r_staged.status_code == 409
    assert r_staged.json()["error"]["code"] == "dirty_worktree"
    _run_git(ws_path, "reset", "HEAD", "README.md")
    (ws_path / "README.md").write_text(orig_readme, encoding="utf-8")

    # 3c. Untracked file
    (ws_path / "untracked.tmp").write_text("scratch\n", encoding="utf-8")
    r_untracked = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": approval_id, "idempotency_key": "pub-untracked"},
    )
    assert r_untracked.status_code == 409
    assert r_untracked.json()["error"]["code"] == "dirty_worktree"
    (ws_path / "untracked.tmp").unlink()

    # Clean worktree succeeds with the still-unconsumed approval
    r_clean = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": approval_id, "idempotency_key": "pub-clean"},
    )
    assert r_clean.status_code == 200
    assert r_clean.json()["status"] == "published"


# ---------------------------------------------------------------------------
# 4. Arbitrary token / client boolean flag rejected + approval role/state enforcement
# ---------------------------------------------------------------------------


def test_scenario_4_arbitrary_token_and_client_flags_rejected(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    bare, _ = _init_bare_remote(tmp_path, "auth-apr.git")
    ws_id, ws_path = _register_and_create_ws(client, auth_headers, bare, branch="feat/approval-gate")
    commit_sha = _commit_file(client, auth_headers, ws_id, ws_path)

    # Client-supplied external_publish_approved=True + arbitrary approval_token without approval_id -> 422
    legacy = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "approval_flags": {"external_publish_approved": True},
            "approval_token": "tg-arbitrary-token",
            "idempotency_key": "pub-legacy-flags",
        },
    )
    assert legacy.status_code == 422

    # Non-existent approval_id -> 403
    forged = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={
            "actor": "agent-2",
            "approval_id": "arbitrary-approval-token",
            "idempotency_key": "pub-forged",
        },
    )
    assert forged.status_code == 403

    # Request approval, verify non-admin/operator role cannot confirm
    apr = client.post(
        f"/api/v1/workspaces/{ws_id}/approvals",
        headers=auth_headers,
        json={"actor": "agent-2", "commit_sha": commit_sha, "idempotency_key": "apr-role-test"},
    )
    assert apr.status_code == 201
    approval_id = apr.json()["approval_id"]

    bad_role = client.post(
        f"/api/v1/approvals/{approval_id}/confirm",
        headers=auth_headers,
        json={
            "approver_id": "bot-1",
            "approver_role": "agent",
            "approval_source": "api",
            "decision": "approved",
        },
    )
    assert bad_role.status_code == 403
    assert bad_role.json()["error"]["code"] == "invalid_approver_role"


# ---------------------------------------------------------------------------
# 5. Expired approval rejected
# ---------------------------------------------------------------------------


def test_scenario_5_expired_approval_rejected(
    client: TestClient,
    auth_headers: dict[str, str],
    db_session: Session,
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    bare, _ = _init_bare_remote(tmp_path, "expired.git")
    ws_id, ws_path = _register_and_create_ws(client, auth_headers, bare, branch="feat/expiry")
    commit_sha = _commit_file(client, auth_headers, ws_id, ws_path)

    # 5a. Confirming an expired requested approval fails with 403
    apr1 = client.post(
        f"/api/v1/workspaces/{ws_id}/approvals",
        headers=auth_headers,
        json={"actor": "agent-2", "commit_sha": commit_sha, "ttl_sec": 60, "idempotency_key": "apr-exp-1"},
    )
    assert apr1.status_code == 201
    apr1_id = apr1.json()["approval_id"]
    row1 = db_session.get(PublishApprovalModel, apr1_id)
    assert row1 is not None
    row1.expires_at = utcnow() - timedelta(seconds=30)
    db_session.commit()

    conf_exp = client.post(
        f"/api/v1/approvals/{apr1_id}/confirm",
        headers=auth_headers,
        json={
            "approver_id": "admin-1",
            "approver_role": "admin",
            "approval_source": "telegram",
            "decision": "approved",
        },
    )
    assert conf_exp.status_code == 403
    assert conf_exp.json()["error"]["code"] == "approval_expired"

    # 5b. Publishing with an approved approval whose TTL subsequently expired fails with 403
    apr2_id = _request_and_confirm_approval(client, auth_headers, ws_id, commit_sha, ttl_sec=60)
    row2 = db_session.get(PublishApprovalModel, apr2_id)
    assert row2 is not None
    row2.expires_at = utcnow() - timedelta(seconds=5)
    db_session.commit()

    pub_exp = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": apr2_id, "idempotency_key": "pub-exp-2"},
    )
    assert pub_exp.status_code == 403
    assert pub_exp.json()["error"]["code"] == "approval_expired"
    assert (
        subprocess.run(
            ["git", "ls-remote", str(bare), "refs/heads/feat/expiry"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == ""
    )


# ---------------------------------------------------------------------------
# 6. Replayed consumed approval with different idempotency_key -> 409
# ---------------------------------------------------------------------------


def test_scenario_6_replayed_consumed_approval_rejected_409(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    bare, _ = _init_bare_remote(tmp_path, "replay.git")
    ws_id, ws_path = _register_and_create_ws(client, auth_headers, bare, branch="feat/replay-apr")
    commit_sha = _commit_file(client, auth_headers, ws_id, ws_path)
    approval_id = _request_and_confirm_approval(client, auth_headers, ws_id, commit_sha)

    first = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": approval_id, "idempotency_key": "pub-first"},
    )
    assert first.status_code == 200

    got = client.get(f"/api/v1/approvals/{approval_id}", headers=auth_headers)
    assert got.status_code == 200
    assert got.json()["status"] == "consumed"

    replay_diff_key = client.post(
        f"/api/v1/workspaces/{ws_id}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": approval_id, "idempotency_key": "pub-second-key"},
    )
    assert replay_diff_key.status_code == 409
    assert replay_diff_key.json()["error"]["code"] == "approval_consumed"


# ---------------------------------------------------------------------------
# 7. Approval bound to another commit SHA or another workspace -> 403
# ---------------------------------------------------------------------------


def test_scenario_7_approval_wrong_commit_or_wrong_workspace_rejected_403(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    bare, _ = _init_bare_remote(tmp_path, "binding.git")
    ws_a, ws_a_path = _register_and_create_ws(client, auth_headers, bare, repo_id="bind-repo", branch="feat/bind-a")
    sha_a1 = _commit_file(client, auth_headers, ws_a, ws_a_path, "app.py", "VALUE = 10\n")
    apr_a1 = _request_and_confirm_approval(client, auth_headers, ws_a, sha_a1)

    # Cross-workspace reuse (same repo, same branch name or different workspace) -> 403
    ws_b, ws_b_path = _register_and_create_ws(client, auth_headers, bare, repo_id="bind-repo", branch="feat/bind-a")
    _commit_file(client, auth_headers, ws_b, ws_b_path, "app.py", "VALUE = 10\n")
    cross_ws = client.post(
        f"/api/v1/workspaces/{ws_b}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": apr_a1, "idempotency_key": "pub-cross-ws"},
    )
    assert cross_ws.status_code == 403
    assert cross_ws.json()["error"]["code"] == "approval_workspace_mismatch"

    # Second commit in ws_a invalidates apr_a1 for ws_a -> 403
    _commit_file(client, auth_headers, ws_a, ws_a_path, "app.py", "VALUE = 20\n")
    wrong_sha = client.post(
        f"/api/v1/workspaces/{ws_a}/publish",
        headers=auth_headers,
        json={"actor": "agent-2", "approval_id": apr_a1, "idempotency_key": "pub-wrong-sha"},
    )
    assert wrong_sha.status_code == 403
    assert wrong_sha.json()["error"]["code"] == "approval_commit_mismatch"


# ---------------------------------------------------------------------------
# 8. Concurrent approval consumption race (4 threads) -> only ONE succeeds
# ---------------------------------------------------------------------------


def test_scenario_8_concurrent_approval_consumption_only_one_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    db_path = tmp_path / "race.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    try:
        bare, _ = _init_bare_remote(tmp_path, "race.git")
        ws_base = tmp_path / "ws_race"
        adapter = _RealGitSandboxAdapter()
        manager = SandboxManager(providers={"smolvm": adapter})
        service = WorkspaceService(sandbox_manager=manager, workspace_base_dir=str(ws_base))

        with SessionLocal() as db:
            task = Task(
                id="t-race",
                source="telegram",
                external_user_id="tg-race",
                input_text="Concurrent publish race",
                idempotency_key="t-race-idem",
            )
            db.add(task)
            db.commit()
            service.register_repository(
                db,
                RepositoryRegisterRequest(
                    repo_id="race-repo",
                    name="local/race",
                    remote_url=str(bare),
                    allowed_branches=["feat/*"],
                ),
                allow_local_bare=True,
            )
            ws, _ = service.create_workspace(
                db,
                WorkspaceCreateRequest(
                    task_id="t-race",
                    repo_id="race-repo",
                    base_ref="main",
                    working_branch="feat/race-branch",
                    idempotency_key="ws-race-1",
                ),
                manager=manager,
                allow_local_bare=True,
            )
            (Path(ws.workspace_path) / "race.txt").write_text("race\n", encoding="utf-8")
            cm = service.commit_changes(
                db,
                ws.workspace_id,
                WorkspaceCommitRequest(
                    message="feat: race commit",
                    files=["race.txt"],
                    actor="agent-2",
                    idempotency_key="cm-race-1",
                ),
                manager=manager,
            )
            apr, _ = service.request_publish_approval(
                db,
                ws.workspace_id,
                PublishApprovalCreateRequest(
                    actor="agent-2",
                    commit_sha=cm.commit_sha,
                    idempotency_key="apr-race-1",
                ),
            )
            confirmed = service.confirm_publish_approval(
                db,
                apr.approval_id,
                PublishApprovalConfirmRequest(
                    approver_id="admin-1",
                    approver_role="admin",
                    approval_source="telegram",
                    confirmation_ref="tg-race-1",
                    decision="approved",
                    commit_sha=cm.commit_sha,
                ),
            )
            ws_id = ws.workspace_id
            approval_id = confirmed.approval_id
            commit_sha = cm.commit_sha

        barrier = threading.Barrier(4)

        def _race_worker(idx: int) -> tuple[str, str]:
            with SessionLocal() as thread_db:
                barrier.wait(timeout=10)
                try:
                    resp = service.publish_changes(
                        thread_db,
                        ws_id,
                        WorkspacePublishRequest(
                            actor=f"racer-{idx}",
                            approval_id=approval_id,
                            expected_commit_sha=commit_sha,
                            idempotency_key=f"pub-race-{idx}",
                        ),
                        manager=manager,
                    )
                    return ("ok", resp.commit_sha)
                except WorkspaceConflictError as exc:
                    return ("conflict", exc.code)

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(_race_worker, range(4)))

        successes = [o for o in outcomes if o[0] == "ok"]
        conflicts = [o for o in outcomes if o[0] == "conflict"]
        assert len(successes) == 1, f"Expected exactly 1 success, got {outcomes}"
        assert len(conflicts) == 3, f"Expected 3 conflicts, got {outcomes}"
        push_cmds = [c for c in adapter.executed_cmds if " push " in f" {c} "]
        assert len(push_cmds) == 1

        with SessionLocal() as verify_db:
            final_apr = verify_db.get(PublishApprovalModel, approval_id)
            assert final_apr is not None
            assert final_apr.status == ApprovalStatus.CONSUMED.value
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


# ---------------------------------------------------------------------------
# 9. Repeated successful publish with SAME idempotency_key -> idempotent 200 OK, no duplicate git push
# ---------------------------------------------------------------------------


def test_scenario_9_idempotent_publish_replay_no_duplicate_push(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    adapter, _, _, _ = p32_http_env
    bare, _ = _init_bare_remote(tmp_path, "idem-pub.git")
    ws_id, ws_path = _register_and_create_ws(client, auth_headers, bare, branch="feat/idem-pub")
    commit_sha = _commit_file(client, auth_headers, ws_id, ws_path)
    approval_id = _request_and_confirm_approval(client, auth_headers, ws_id, commit_sha)

    payload = {
        "actor": "agent-2",
        "approval_id": approval_id,
        "expected_commit_sha": commit_sha,
        "idempotency_key": "pub-same-key-1",
    }
    r1 = client.post(f"/api/v1/workspaces/{ws_id}/publish", headers=auth_headers, json=payload)
    assert r1.status_code == 200
    pushes_after_first = sum(1 for c in adapter.executed_cmds if " push " in f" {c} ")
    assert pushes_after_first == 1

    r2 = client.post(f"/api/v1/workspaces/{ws_id}/publish", headers=auth_headers, json=payload)
    assert r2.status_code == 200
    assert r2.json() == r1.json()
    pushes_after_replay = sum(1 for c in adapter.executed_cmds if " push " in f" {c} ")
    assert pushes_after_replay == 1


# ---------------------------------------------------------------------------
# 10. Crash/restart immediately after git push before DB commit -> reconciled via ls-remote
# ---------------------------------------------------------------------------


def test_scenario_10_crash_after_push_reconciled_via_ls_remote_without_repush(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    bare, _ = _init_bare_remote(tmp_path, "reconcile.git")
    ws_base = tmp_path / "ws_reconcile"

    # Fail once right after `git push` (during post-push verification `ls-remote` or before DB commit)
    # Wait: `ls-remote` runs before push AND after push; failing on second ls-remote simulates crash after push!
    class _CrashAfterPushAdapter(_RealGitSandboxAdapter):
        def __init__(self) -> None:
            super().__init__()
            self._saw_push = False
            self._crashed = False

        def execute(self, resource_id, command, *, working_dir=None, env=None, timeout_sec=120):
            out = super().execute(resource_id, command, working_dir=working_dir, env=env, timeout_sec=timeout_sec)
            cmd_str = command if isinstance(command, str) else " ".join(command)
            if " push " in f" {cmd_str} ":
                self._saw_push = True
                if not self._crashed:
                    self._crashed = True
                    raise RuntimeError("Simulated crash right after git push before DB commit")
            return out

    crash_adapter = _CrashAfterPushAdapter()
    manager = SandboxManager(providers={"smolvm": crash_adapter})
    service = WorkspaceService(sandbox_manager=manager, workspace_base_dir=str(ws_base))

    task = Task(
        id="t-rec-push",
        source="telegram",
        external_user_id="tg-rec",
        input_text="Reconcile after push",
        idempotency_key="t-rec-push-idem",
    )
    db_session.add(task)
    db_session.commit()

    service.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="rec-repo",
            name="local/rec",
            remote_url=str(bare),
            allowed_branches=["feat/*"],
        ),
        allow_local_bare=True,
    )
    ws, _ = service.create_workspace(
        db_session,
        WorkspaceCreateRequest(
            task_id="t-rec-push",
            repo_id="rec-repo",
            base_ref="main",
            working_branch="feat/reconcile-push",
            idempotency_key="ws-rec-1",
        ),
        manager=manager,
        allow_local_bare=True,
    )
    (Path(ws.workspace_path) / "rec.txt").write_text("reconcile\n", encoding="utf-8")
    cm = service.commit_changes(
        db_session,
        ws.workspace_id,
        WorkspaceCommitRequest(
            message="feat: reconcile",
            files=["rec.txt"],
            actor="agent-2",
            idempotency_key="cm-rec-1",
        ),
        manager=manager,
    )

    apr1, _ = service.request_publish_approval(
        db_session,
        ws.workspace_id,
        PublishApprovalCreateRequest(actor="agent-2", commit_sha=cm.commit_sha, idempotency_key="apr-rec-1"),
    )
    service.confirm_publish_approval(
        db_session,
        apr1.approval_id,
        PublishApprovalConfirmRequest(
            approver_id="admin-1",
            approver_role="admin",
            approval_source="telegram",
            decision="approved",
            commit_sha=cm.commit_sha,
        ),
    )

    # First attempt pushes to bare remote, then crashes before marking PUBLISHED
    with pytest.raises(RuntimeError, match="Simulated crash"):
        service.publish_changes(
            db_session,
            ws.workspace_id,
            WorkspacePublishRequest(
                actor="agent-2",
                approval_id=apr1.approval_id,
                idempotency_key="pub-rec-1",
            ),
            manager=manager,
        )

    assert _run_git(bare, "rev-parse", "refs/heads/feat/reconcile-push") == cm.commit_sha
    ws_mid = service.get_workspace(db_session, ws.workspace_id)
    assert ws_mid.status == WorkspaceStatus.COMMITTED

    # Retry with a fresh approval: pre-push `ls-remote` detects commit is already on bare remote and reconciles without re-pushing!
    apr2, _ = service.request_publish_approval(
        db_session,
        ws.workspace_id,
        PublishApprovalCreateRequest(actor="agent-2", commit_sha=cm.commit_sha, idempotency_key="apr-rec-2"),
    )
    service.confirm_publish_approval(
        db_session,
        apr2.approval_id,
        PublishApprovalConfirmRequest(
            approver_id="admin-1",
            approver_role="admin",
            approval_source="telegram",
            decision="approved",
            commit_sha=cm.commit_sha,
        ),
    )

    push_count_before = sum(1 for c in crash_adapter.executed_cmds if " push " in f" {c} ")
    reconciled = service.publish_changes(
        db_session,
        ws.workspace_id,
        WorkspacePublishRequest(
            actor="agent-2",
            approval_id=apr2.approval_id,
            expected_commit_sha=cm.commit_sha,
            idempotency_key="pub-rec-2",
        ),
        manager=manager,
    )
    push_count_after = sum(1 for c in crash_adapter.executed_cmds if " push " in f" {c} ")

    assert push_count_after == push_count_before
    assert reconciled.status == WorkspaceStatus.PUBLISHED
    assert reconciled.commit_sha == cm.commit_sha
    assert service.get_publish_approval(db_session, apr2.approval_id).status == ApprovalStatus.CONSUMED


# ---------------------------------------------------------------------------
# 11. Failed create_workspace idempotency & startup recovery dir containment
# ---------------------------------------------------------------------------


def test_scenario_11_failed_idempotency_and_startup_recovery_containment(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    bare, _ = _init_bare_remote(tmp_path, "recov.git")
    ws_base = tmp_path / "ws_base"
    ws_base.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside_important"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("must survive", encoding="utf-8")

    adapter = _RealGitSandboxAdapter()
    manager = SandboxManager(providers={"smolvm": adapter})
    service = WorkspaceService(sandbox_manager=manager, workspace_base_dir=str(ws_base))

    task = Task(
        id="t-recov",
        source="telegram",
        external_user_id="tg-recov",
        input_text="Recovery test",
        idempotency_key="t-recov-idem",
    )
    db_session.add(task)
    db_session.commit()
    service.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="recov-repo",
            name="local/recov",
            remote_url=str(bare),
            allowed_branches=["feat/*"],
        ),
        allow_local_bare=True,
    )

    # 11a. Failed create_workspace (bad base_ref) -> FAILED in DB, replay raises WorkspaceConflictError
    with pytest.raises(WorkspaceConflictError):
        service.create_workspace(
            db_session,
            WorkspaceCreateRequest(
                task_id="t-recov",
                repo_id="recov-repo",
                base_ref="nonexistent-ref",
                working_branch="feat/will-fail",
                idempotency_key="ws-fail-idem-1",
            ),
            manager=manager,
            allow_local_bare=True,
        )

    with pytest.raises(WorkspaceConflictError) as replay_err:
        service.create_workspace(
            db_session,
            WorkspaceCreateRequest(
                task_id="t-recov",
                repo_id="recov-repo",
                base_ref="main",
                working_branch="feat/will-fail",
                idempotency_key="ws-fail-idem-1",
            ),
            manager=manager,
            allow_local_bare=True,
        )
    assert replay_err.value.code == "workspace_failed"

    # 11b. Interrupted CLONING workspace + orphaned dir inside ws_base + active READY dir + outside dir
    ready_ws, _ = service.create_workspace(
        db_session,
        WorkspaceCreateRequest(
            task_id="t-recov",
            repo_id="recov-repo",
            base_ref="main",
            working_branch="feat/survives",
            idempotency_key="ws-ready-idem-1",
        ),
        manager=manager,
        allow_local_bare=True,
    )
    cloning_dir = ws_base / "ws-cloning-interrupted"
    cloning_dir.mkdir(parents=True, exist_ok=True)
    orphan_dir = ws_base / "orphan-temp-dir"
    orphan_dir.mkdir(parents=True, exist_ok=True)

    cloning_ws = WorkspaceModel(
        workspace_id="ws-cloning-interrupted",
        task_id="t-recov",
        repo_id="recov-repo",
        remote_url=str(bare),
        sandbox_id="smolvm:p32-git",
        provider="smolvm",
        workspace_path=str(cloning_dir),
        base_ref="main",
        working_branch="feat/cloning-interrupted",
        status=WorkspaceStatus.CLONING.value,
        idempotency_key="ws-cloning-idem",
    )
    db_session.add(cloning_ws)
    db_session.commit()

    FreshSession = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    with FreshSession() as fresh_db:
        count1 = service.recover_workspaces_on_startup(fresh_db, manager=manager)
        assert count1 == 1
        reloaded = fresh_db.get(WorkspaceModel, "ws-cloning-interrupted")
        assert reloaded is not None
        assert reloaded.status == WorkspaceStatus.FAILED.value
        assert reloaded.error is not None
        assert reloaded.error["code"] == "interrupted_on_startup"

        # Orphaned & cloning dirs cleaned, active READY dir and outside dir preserved
        assert not cloning_dir.exists()
        assert not orphan_dir.exists()
        assert Path(ready_ws.workspace_path).exists()
        assert outside_file.read_text(encoding="utf-8") == "must survive"

        # Repeated restart is safe & idempotent
        count2 = service.recover_workspaces_on_startup(fresh_db, manager=manager)
        assert count2 == 0
        events = service.list_audit_events(fresh_db, "ws-cloning-interrupted")
        assert sum(1 for ev in events if ev.operation == "recovery_failed") == 1
        assert Path(ready_ws.workspace_path).exists()
        assert outside_file.read_text(encoding="utf-8") == "must survive"


# ---------------------------------------------------------------------------
# 12. Artifact integrity fail-closed on modification / deletion
# ---------------------------------------------------------------------------


def test_scenario_12_artifact_integrity_provenance_and_fail_closed(
    client: TestClient,
    auth_headers: dict[str, str],
    db_session: Session,
    tmp_path: Path,
    p32_http_env: tuple[_RealGitSandboxAdapter, SandboxManager, WorkspaceService, Path],
) -> None:
    task_id = _create_task(client, auth_headers)
    exec_resp = client.post(
        "/api/v1/executions",
        headers=auth_headers,
        json={
            "schema_version": "2.0",
            "task_id": task_id,
            "subtask_id": "sub-art",
            "idempotency_key": f"exec-art-{uuid.uuid4().hex[:8]}",
            "objective": "Produce verified artifact",
            "instructions": "echo ok",
            "worker_type": "shell",
            "working_dir": str(tmp_path / "exec_wd"),
            "metadata": {"command": "echo ok"},
        },
    )
    assert exec_resp.status_code == 201, exec_resp.text
    sess = exec_resp.json()
    session_id = sess["session_id"]
    expected_sha = hashlib.sha256(b"verified-bytes-v3.2\n").hexdigest()

    # Valid bytes return integrity_status='verified' and verified_sha256
    arts_resp = client.get(f"/api/v1/executions/{session_id}/artifacts", headers=auth_headers)
    assert arts_resp.status_code == 200
    arts = arts_resp.json()
    assert len(arts) == 1
    art_id = arts[0]["artifact_id"]
    assert arts[0]["integrity_status"] == "verified"
    assert arts[0]["verified_sha256"] == expected_sha
    assert arts[0]["verified_size_bytes"] == len(b"verified-bytes-v3.2\n")
    assert arts[0]["verification_source"] == "backend_disk_sha256"

    art_single = client.get(
        f"/api/v1/executions/{session_id}/artifacts/{art_id}", headers=auth_headers
    )
    assert art_single.status_code == 200
    assert art_single.json()["integrity_status"] == "verified"
    assert art_single.json()["verified_sha256"] == expected_sha

    # Modify bytes on disk -> 409 Conflict / ArtifactIntegrityError
    disk_path = tmp_path / "artifacts" / session_id / "provenance.txt"
    disk_path.write_bytes(b"tampered-content")

    tampered_list = client.get(f"/api/v1/executions/{session_id}/artifacts", headers=auth_headers)
    assert tampered_list.status_code == 409
    assert tampered_list.json()["error"]["code"] == "artifact_integrity_mismatch"

    tampered_get = client.get(
        f"/api/v1/executions/{session_id}/artifacts/{art_id}", headers=auth_headers
    )
    assert tampered_get.status_code == 409
    assert tampered_get.json()["error"]["code"] == "artifact_integrity_mismatch"

    with pytest.raises(ArtifactIntegrityError):
        execution_service.get_artifact(db_session, session_id, art_id)
    with pytest.raises(ArtifactIntegrityError):
        execution_service.list_artifacts(db_session, session_id)

    # Delete file on disk -> 409 Conflict / ArtifactIntegrityError
    disk_path.unlink()
    missing_list = client.get(f"/api/v1/executions/{session_id}/artifacts", headers=auth_headers)
    assert missing_list.status_code == 409
    assert missing_list.json()["error"]["code"] == "artifact_missing_on_disk"

    missing_get = client.get(
        f"/api/v1/executions/{session_id}/artifacts/{art_id}", headers=auth_headers
    )
    assert missing_get.status_code == 409
    assert missing_get.json()["error"]["code"] == "artifact_missing_on_disk"

    with pytest.raises(ArtifactIntegrityError):
        execution_service.get_artifact(db_session, session_id, art_id)
    with pytest.raises(ArtifactIntegrityError):
        execution_service.list_artifacts(db_session, session_id)


def test_server_approver_registry_enforces_role_identity(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server-side approver registry rejects spoofed roles and records trust_mode."""
    from app.config import get_settings

    monkeypatch.setenv("UCOL_ALLOW_LOCAL_GIT_REMOTES", "1")
    bare, _ = _init_bare_remote(tmp_path)
    adapter = _RealGitSandboxAdapter()
    manager = SandboxManager(providers={"smolvm": adapter})
    app.dependency_overrides[get_sandbox_manager] = lambda: manager

    try:
        task_id = _create_task(client, auth_headers)
        reg = client.post(
            "/api/v1/repositories",
            headers=auth_headers,
            json={
                "repo_id": "repo-reg",
                "name": "local/reg",
                "remote_url": str(bare),
                "default_branch": "main",
                "allowed_branches": ["feat/*"],
            },
        )
        assert reg.status_code == 201
        ws = client.post(
            "/api/v1/workspaces",
            headers=auth_headers,
            json={
                "task_id": task_id,
                "repo_id": "repo-reg",
                "base_ref": "main",
                "working_branch": "feat/reg-test",
                "idempotency_key": "ws-reg-1",
            },
        )
        assert ws.status_code == 201
        ws_id = ws.json()["workspace_id"]
        ws_path = Path(ws.json()["workspace_path"])
        (ws_path / "reg.txt").write_text("reg\n", encoding="utf-8")
        cm = client.post(
            f"/api/v1/workspaces/{ws_id}/commit",
            headers=auth_headers,
            json={
                "message": "feat: reg",
                "files": ["reg.txt"],
                "actor": "agent-2",
                "idempotency_key": "cm-reg-1",
            },
        )
        assert cm.status_code == 200
        req_resp = client.post(
            f"/api/v1/workspaces/{ws_id}/approvals",
            headers=auth_headers,
            json={"actor": "agent-2", "idempotency_key": "apr-reg-1"},
        )
        assert req_resp.status_code == 201
        approval_id = req_resp.json()["approval_id"]

        # 1. Configure server-side registry: only admin-1 is admin, op-1 is operator
        monkeypatch.setenv("APPROVED_ADMIN_IDS", "admin-1")
        monkeypatch.setenv("APPROVED_OPERATOR_IDS", "op-1")
        get_settings.cache_clear()

        spoof = client.post(
            f"/api/v1/approvals/{approval_id}/confirm",
            headers=auth_headers,
            json={
                "approver_id": "op-1",
                "approver_role": "admin",
                "approval_source": "telegram",
                "decision": "approved",
            },
        )
        assert spoof.status_code == 403
        assert spoof.json()["error"]["code"] == "unverified_approver_identity"

        # 2. Strict mode with empty registry rejects unverified approvers
        monkeypatch.delenv("APPROVED_ADMIN_IDS", raising=False)
        monkeypatch.delenv("APPROVED_OPERATOR_IDS", raising=False)
        monkeypatch.setenv("REQUIRE_SERVER_APPROVER_REGISTRY", "true")
        get_settings.cache_clear()

        strict_reject = client.post(
            f"/api/v1/approvals/{approval_id}/confirm",
            headers=auth_headers,
            json={
                "approver_id": "admin-1",
                "approver_role": "admin",
                "approval_source": "telegram",
                "decision": "approved",
            },
        )
        assert strict_reject.status_code == 403
        assert strict_reject.json()["error"]["code"] == "unverified_approver_identity"

        # 3. Verified admin succeeds and records trust_mode=server_approver_registry
        monkeypatch.setenv("APPROVED_ADMIN_IDS", "admin-1")
        get_settings.cache_clear()

        ok = client.post(
            f"/api/v1/approvals/{approval_id}/confirm",
            headers=auth_headers,
            json={
                "approver_id": "admin-1",
                "approver_role": "admin",
                "approval_source": "telegram",
                "decision": "approved",
            },
        )
        assert ok.status_code == 200
        assert ok.json()["status"] == "approved"

        events = client.get(
            f"/api/v1/workspaces/{ws_id}/events", headers=auth_headers
        ).json()
        assert any("trust_mode=server_approver_registry" in e["message"] for e in events)

        client.post(
            f"/api/v1/workspaces/{ws_id}/cleanup",
            headers=auth_headers,
            json={"actor": "agent-2"},
        )
    finally:
        get_settings.cache_clear()
        app.dependency_overrides.pop(get_sandbox_manager, None)
