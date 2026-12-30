"""Phase 3 local-Git integration tests using real bare remotes and isolated temp workspaces."""

from __future__ import annotations

from pathlib import Path
import subprocess
import time
import uuid

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.models.task import Task
from app.models.workspace import WorkspaceModel
from app.providers.base import CollectedArtifact, ExecutionOutput, SandboxProviderAdapter, ProvisionSpec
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
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceService


class LocalTempSandboxAdapter(SandboxProviderAdapter):
    """Sandbox adapter that executes commands in an isolated host temp directory."""

    provider_name = "smolvm"

    def __init__(self, profile: SandboxProfile) -> None:
        self._profile = profile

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
        start = time.monotonic()
        proc_env = None
        if env:
            import os

            proc_env = {**os.environ, **env}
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
        return []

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


def _init_bare_remote_with_main(tmp_path: Path) -> tuple[Path, str]:
    """Create a real bare git remote and push an initial commit on main."""
    bare_dir = tmp_path / "remote-ucol.git"
    bare_dir.mkdir(parents=True, exist_ok=True)
    _run_git(bare_dir, "init", "--bare", "--initial-branch=main")

    seed_dir = tmp_path / "seed-repo"
    seed_dir.mkdir(parents=True, exist_ok=True)
    _run_git(seed_dir, "init", "--initial-branch=main")
    _run_git(seed_dir, "config", "user.name", "Seed User")
    _run_git(seed_dir, "config", "user.email", "seed@ucol.local")
    (seed_dir / "README.md").write_text("# UCOL Local Test Repo\n", encoding="utf-8")
    (seed_dir / "app.py").write_text("def hello() -> str:\n    return 'world'\n", encoding="utf-8")
    _run_git(seed_dir, "add", "-A")
    _run_git(seed_dir, "commit", "-m", "chore: initial commit")
    _run_git(seed_dir, "remote", "add", "origin", str(bare_dir))
    _run_git(seed_dir, "push", "-u", "origin", "main")
    base_sha = _run_git(seed_dir, "rev-parse", "HEAD")
    return bare_dir, base_sha


def _make_local_manager() -> SandboxManager:
    profile = SandboxProfile(
        profile_id="smolvm:local-git",
        provider="smolvm",
        resource_id="local-git",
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
    return SandboxManager(providers={"smolvm": LocalTempSandboxAdapter(profile)})


def _create_task(db: Session) -> Task:
    task = Task(
        id=str(uuid.uuid4()),
        source="telegram",
        external_user_id="tg-git-local",
        input_text="Phase 3 local git flow",
        idempotency_key=f"git-local-task-{uuid.uuid4().hex[:8]}",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def test_phase3_local_git_full_lifecycle(db_session: Session, tmp_path: Path) -> None:
    """Exercise register -> create -> modify -> status -> diff -> commit -> publish -> cleanup -> events."""
    bare_dir, initial_sha = _init_bare_remote_with_main(tmp_path)
    unrelated_file = tmp_path / "unrelated_keep_me.txt"
    unrelated_file.write_text("do not delete", encoding="utf-8")

    ws_base = tmp_path / "workspaces"
    manager = _make_local_manager()
    service = WorkspaceService(sandbox_manager=manager, workspace_base_dir=str(ws_base))
    task = _create_task(db_session)

    # 1. Register local bare repository
    spec, created_repo = service.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="local-ucol",
            name="Bvesroy/ucol-local",
            remote_url=str(bare_dir),
        ),
        allow_local_bare=True,
    )
    assert created_repo is True
    assert spec.host == "local"

    # 2. Create workspace + idempotent replay
    ws_req = WorkspaceCreateRequest(
        task_id=task.id,
        repo_id="local-ucol",
        base_ref="main",
        working_branch="feat/local-git-e2e",
        sandbox_id="smolvm:local-git",
        actor="agent-2",
        idempotency_key="ws-local-create-1",
    )
    ws, created_ws = service.create_workspace(
        db_session, ws_req, manager=manager, allow_local_bare=True
    )
    assert created_ws is True
    assert ws.status == WorkspaceStatus.READY
    assert ws.base_commit == initial_sha
    assert ws.head_commit == initial_sha
    assert ws.working_branch == "feat/local-git-e2e"

    ws_replay, created_replay = service.create_workspace(
        db_session, ws_req, manager=manager, allow_local_bare=True
    )
    assert created_replay is False
    assert ws_replay.workspace_id == ws.workspace_id

    # 3. Modify file inside isolated workspace and inspect status & diff
    ws_dir = Path(ws.workspace_path)
    assert ws_dir.exists()
    (ws_dir / "app.py").write_text(
        "def hello() -> str:\n    return 'phase3'\n", encoding="utf-8"
    )

    status_resp = service.get_status(db_session, ws.workspace_id, manager=manager)
    assert status_resp.dirty is True
    assert status_resp.branch == "feat/local-git-e2e"
    assert any(item.path == "app.py" and item.status == "modified" for item in status_resp.changed_files)

    diff_resp = service.get_diff(db_session, ws.workspace_id, manager=manager)
    assert "return 'phase3'" in diff_resp.diff
    assert diff_resp.truncated is False

    # 4. Commit changes + idempotent replay
    commit_req = WorkspaceCommitRequest(
        message="feat: update hello return value",
        files=["app.py"],
        actor="agent-2",
        idempotency_key="commit-local-1",
    )
    commit_resp = service.commit_changes(db_session, ws.workspace_id, commit_req, manager=manager)
    assert commit_resp.status == WorkspaceStatus.COMMITTED
    assert commit_resp.commit_sha != initial_sha
    assert commit_resp.changed_files == ["app.py"]

    commit_replay = service.commit_changes(db_session, ws.workspace_id, commit_req, manager=manager)
    assert commit_replay.commit_sha == commit_resp.commit_sha

    # 5. Request & confirm server-side publish approval, then publish and verify bare remote received ref
    approval, apr_created = service.request_publish_approval(
        db_session,
        ws.workspace_id,
        PublishApprovalCreateRequest(
            actor="agent-2",
            commit_sha=commit_resp.commit_sha,
            idempotency_key="apr-local-1",
        ),
    )
    assert apr_created is True
    assert approval.status == ApprovalStatus.REQUESTED

    confirmed = service.confirm_publish_approval(
        db_session,
        approval.approval_id,
        PublishApprovalConfirmRequest(
            approver_id="12345",
            approver_role="admin",
            approval_source="telegram",
            confirmation_ref="tg-approve-local-1",
            decision="approved",
            commit_sha=commit_resp.commit_sha,
        ),
    )
    assert confirmed.status == ApprovalStatus.APPROVED

    pub_req = WorkspacePublishRequest(
        actor="agent-2",
        approval_id=confirmed.approval_id,
        expected_commit_sha=commit_resp.commit_sha,
        idempotency_key="pub-local-1",
    )
    pub_resp = service.publish_changes(db_session, ws.workspace_id, pub_req, manager=manager)
    assert pub_resp.status == WorkspaceStatus.PUBLISHED
    assert pub_resp.remote_ref == "refs/heads/feat/local-git-e2e"
    assert pub_resp.commit_sha == commit_resp.commit_sha

    remote_sha = _run_git(bare_dir, "rev-parse", "refs/heads/feat/local-git-e2e")
    assert remote_sha == commit_resp.commit_sha

    # Idempotent replay of publish
    pub_replay = service.publish_changes(db_session, ws.workspace_id, pub_req, manager=manager)
    assert pub_replay.commit_sha == commit_resp.commit_sha

    # 6. Cleanup isolated workspace directory without touching bare remote or unrelated files
    cleanup_resp = service.cleanup_workspace(
        db_session, ws.workspace_id, actor="agent-2", manager=manager
    )
    assert cleanup_resp.status == WorkspaceStatus.CLEANED
    assert cleanup_resp.cleaned is True
    assert not ws_dir.exists()
    assert bare_dir.exists()
    assert unrelated_file.read_text(encoding="utf-8") == "do not delete"

    # 7. Audit events contain repo, branch, commit, actor, approval, operation
    events = service.list_audit_events(db_session, ws.workspace_id)
    ops = [ev.operation for ev in events]
    assert ops == [
        "create",
        "commit",
        "approval_requested",
        "approval_approved",
        "publish",
        "cleanup",
    ]

    publish_ev = next(ev for ev in events if ev.operation == "publish")
    assert publish_ev.repo_id == "local-ucol"
    assert publish_ev.branch == "feat/local-git-e2e"
    assert publish_ev.commit_sha == commit_resp.commit_sha
    assert publish_ev.actor == "agent-2"
    assert publish_ev.approval_granted is True
    assert publish_ev.operation == "publish"


def test_phase3_recover_workspaces_on_startup_fresh_session(
    db_session: Session, tmp_path: Path
) -> None:
    """Verify recover_workspaces_on_startup marks interrupted pending/cloning workspaces as failed."""
    task = _create_task(db_session)
    service = WorkspaceService(workspace_base_dir=str(tmp_path / "ws"))
    service.register_repository(
        db_session,
        RepositoryRegisterRequest(
            repo_id="local-rec",
            name="Bvesroy/ucol-rec",
            remote_url=str(tmp_path / "bare.git"),
        ),
        allow_local_bare=True,
    )

    ws_cloning = WorkspaceModel(
        workspace_id=str(uuid.uuid4()),
        task_id=task.id,
        repo_id="local-rec",
        remote_url=str(tmp_path / "bare.git"),
        sandbox_id="smolvm:local-git",
        provider="smolvm",
        workspace_path=str(tmp_path / "ws" / "cloning-1"),
        base_ref="main",
        working_branch="feat/interrupted",
        status=WorkspaceStatus.CLONING.value,
        idempotency_key="rec-cloning-1",
    )
    ws_ready = WorkspaceModel(
        workspace_id=str(uuid.uuid4()),
        task_id=task.id,
        repo_id="local-rec",
        remote_url=str(tmp_path / "bare.git"),
        sandbox_id="smolvm:local-git",
        provider="smolvm",
        workspace_path=str(tmp_path / "ws" / "ready-1"),
        base_ref="main",
        working_branch="feat/survives",
        status=WorkspaceStatus.READY.value,
        idempotency_key="rec-ready-1",
    )
    db_session.add_all([ws_cloning, ws_ready])
    db_session.commit()

    # Use a fresh DB session bound to the same engine to simulate server restart
    FreshSession = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    with FreshSession() as fresh_db:
        recovered_count = service.recover_workspaces_on_startup(fresh_db)
        assert recovered_count == 1

        reloaded_cloning = fresh_db.get(WorkspaceModel, ws_cloning.workspace_id)
        reloaded_ready = fresh_db.get(WorkspaceModel, ws_ready.workspace_id)
        assert reloaded_cloning is not None
        assert reloaded_cloning.status == WorkspaceStatus.FAILED.value
        assert reloaded_cloning.error is not None
        assert reloaded_cloning.error["code"] == "interrupted_on_startup"
        assert reloaded_ready is not None
        assert reloaded_ready.status == WorkspaceStatus.READY.value
