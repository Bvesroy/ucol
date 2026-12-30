"""Opt-in live GitHub + SmolVM microVM test for Phase 3 workspace lifecycle."""

from __future__ import annotations

import os
from pathlib import Path
import uuid

from fastapi.testclient import TestClient
import pytest

from app.api.sandboxes import get_sandbox_manager
from app.main import app
from app.providers.smolvm_provider import SmolVMProvider
from app.schemas.workspace import (
    RepositoryRegisterRequest,
    WorkspaceCreateRequest,
    WorkspaceStatus,
)
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceService


@pytest.mark.skipif(
    not os.environ.get("UCOL_LIVE_GITHUB_TEST"),
    reason="Opt-in real GitHub + SmolVM test",
)
def test_phase3_live_github_smolvm_workspace_lifecycle(
    client: TestClient,
    auth_headers: dict[str, str],
    db_session,
    tmp_path: Path,
) -> None:
    """Clone https://github.com/Bvesroy/ucol.git inside a real smolvm microVM (Bves), inspect status/diff, and clean up."""
    provider = SmolVMProvider()
    if provider._resolve_binary() is None:
        pytest.skip("smolvm binary not present on host")

    profiles = provider.discover()
    if not profiles:
        pytest.skip("No smolvm machines discovered on host")

    target_profile = next((p for p in profiles if p.resource_id == "Bves"), profiles[0])
    live_manager = SandboxManager(providers={"smolvm": provider})
    app.dependency_overrides[get_sandbox_manager] = lambda: live_manager

    try:
        task_resp = client.post(
            "/api/v1/tasks",
            headers=auth_headers,
            json={
                "source": "telegram",
                "external_user_id": "tg-phase3-live",
                "input_text": "Live GitHub clone in SmolVM",
                "idempotency_key": f"live-p3-task-{uuid.uuid4().hex[:8]}",
            },
        )
        assert task_resp.status_code == 201, task_resp.text
        task_id = task_resp.json()["id"]

        service = WorkspaceService(
            sandbox_manager=live_manager,
            workspace_base_dir=f"/tmp/ucol_live_ws_{uuid.uuid4().hex[:8]}",
        )
        service.register_repository(
            db_session,
            RepositoryRegisterRequest(
                repo_id="ucol-live",
                name="Bvesroy/ucol",
                remote_url="https://github.com/Bvesroy/ucol.git",
            ),
        )

        ws, created = service.create_workspace(
            db_session,
            WorkspaceCreateRequest(
                task_id=task_id,
                repo_id="ucol-live",
                base_ref="main",
                working_branch=f"feat/live-test-{uuid.uuid4().hex[:6]}",
                sandbox_id=target_profile.profile_id,
                actor="agent-2",
                idempotency_key=f"live-ws-{uuid.uuid4().hex[:8]}",
            ),
            manager=live_manager,
        )
        assert created is True
        assert ws.status == WorkspaceStatus.READY
        assert ws.base_commit is not None

        status_resp = service.get_status(db_session, ws.workspace_id, manager=live_manager)
        assert status_resp.dirty is False
        assert status_resp.branch == ws.working_branch

        # Controlled test-file change inside the SmolVM workspace
        provider.execute(
            target_profile.resource_id,
            f"cd {ws.workspace_path} && printf '\\n<!-- phase3_live_check -->\\n' >> README.md",
            timeout_sec=30,
        )
        dirty_status = service.get_status(db_session, ws.workspace_id, manager=live_manager)
        assert dirty_status.dirty is True
        assert any(c.path == "README.md" for c in dirty_status.changed_files)

        diff_resp = service.get_diff(db_session, ws.workspace_id, manager=live_manager)
        assert "phase3_live_check" in diff_resp.diff

        from app.schemas.workspace import (
            WorkspaceCommitRequest,
            WorkspacePublishRequest,
        )
        from app.security.repo_policy import RepositoryPolicyError

        commit_resp = service.commit_changes(
            db_session,
            ws.workspace_id,
            WorkspaceCommitRequest(
                message="test: phase3 live smolvm verification",
                files=["README.md"],
                actor="agent-1",
                idempotency_key=f"live-cm-{uuid.uuid4().hex[:8]}",
            ),
            manager=live_manager,
        )
        assert len(commit_resp.commit_sha) >= 7
        assert commit_resp.commit_sha != ws.base_commit

        # Unapproved publish must be rejected
        with pytest.raises(RepositoryPolicyError):
            service.publish_changes(
                db_session,
                ws.workspace_id,
                WorkspacePublishRequest(
                    actor="agent-1",
                    approval_id="unapproved-id",
                    idempotency_key=f"live-pub-deny-{uuid.uuid4().hex[:8]}",
                ),
                manager=live_manager,
            )

        cleanup_resp = service.cleanup_workspace(
            db_session, ws.workspace_id, actor="agent-2", manager=live_manager
        )
        assert cleanup_resp.status == WorkspaceStatus.CLEANED
        assert cleanup_resp.cleaned is True
    finally:
        app.dependency_overrides.pop(get_sandbox_manager, None)
