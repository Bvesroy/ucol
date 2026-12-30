"""Authenticated Phase 3 repository workspace and Git delivery API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response
from fastapi import status as http_status
from sqlalchemy.orm import Session

from app.api.repositories import get_workspace_service
from app.api.sandboxes import get_sandbox_manager
from app.dependencies import get_db, require_internal_auth
from app.schemas.workspace import (
    PublishApprovalConfirmRequest,
    PublishApprovalCreateRequest,
    PublishApprovalResponse,
    PublishApprovalRevokeRequest,
    WorkspaceAuditEvent,
    WorkspaceCheckoutRequest,
    WorkspaceCleanupResponse,
    WorkspaceCommitRequest,
    WorkspaceCommitResponse,
    WorkspaceCreateRequest,
    WorkspaceDiffResponse,
    WorkspacePublishRequest,
    WorkspacePublishResponse,
    WorkspaceResponse,
    WorkspaceStatusResponse,
)
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceService

router = APIRouter(
    prefix="/api/v1/workspaces",
    tags=["workspaces"],
    dependencies=[require_internal_auth],
)

approvals_router = APIRouter(
    prefix="/api/v1/approvals",
    tags=["approvals"],
    dependencies=[require_internal_auth],
)


@router.post("", response_model=WorkspaceResponse, status_code=http_status.HTTP_201_CREATED)
def create_workspace(
    payload: WorkspaceCreateRequest,
    response: Response,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspaceResponse:
    """Allocate an isolated sandbox workspace idempotently (201 new, 200 replay)."""
    workspace, created = service.create_workspace(db, payload, manager=manager)
    response.status_code = (
        http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK
    )
    return workspace


@router.get("", response_model=list[WorkspaceResponse])
def list_workspaces(
    task_id: str | None = Query(default=None),
    repo_id: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> list[WorkspaceResponse]:
    """List workspaces with optional task_id and repo_id filters."""
    return service.list_workspaces(db, task_id=task_id, repo_id=repo_id, limit=limit)


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
def get_workspace(
    workspace_id: str,
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspaceResponse:
    """Get workspace metadata and status."""
    return service.get_workspace(db, workspace_id)


@router.post("/{workspace_id}/checkout", response_model=WorkspaceResponse)
def checkout_workspace(
    workspace_id: str,
    payload: WorkspaceCheckoutRequest,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspaceResponse:
    """Fetch and checkout a specific ref or working branch inside the sandbox."""
    return service.checkout_ref(db, workspace_id, payload, manager=manager)


@router.get("/{workspace_id}/status", response_model=WorkspaceStatusResponse)
def get_workspace_status(
    workspace_id: str,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspaceStatusResponse:
    """Return Git status, HEAD, dirty state, and changed files for a workspace."""
    return service.get_status(db, workspace_id, manager=manager)


@router.get("/{workspace_id}/diff", response_model=WorkspaceDiffResponse)
def get_workspace_diff(
    workspace_id: str,
    max_chars: int | None = Query(default=None, ge=1, le=200000),
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspaceDiffResponse:
    """Return secret-redacted Git diff for a workspace."""
    return service.get_diff(db, workspace_id, manager=manager, max_chars=max_chars)


@router.post("/{workspace_id}/commit", response_model=WorkspaceCommitResponse)
def commit_workspace(
    workspace_id: str,
    payload: WorkspaceCommitRequest,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspaceCommitResponse:
    """Stage and commit permitted changes on a non-protected working branch."""
    return service.commit_changes(db, workspace_id, payload, manager=manager)


@router.post("/{workspace_id}/publish", response_model=WorkspacePublishResponse)
def publish_workspace(
    workspace_id: str,
    payload: WorkspacePublishRequest,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspacePublishResponse:
    """Push working branch after verifying a server-side publish approval."""
    return service.publish_changes(db, workspace_id, payload, manager=manager)


@router.post(
    "/{workspace_id}/approvals",
    response_model=PublishApprovalResponse,
    status_code=http_status.HTTP_201_CREATED,
)
def request_publish_approval(
    workspace_id: str,
    payload: PublishApprovalCreateRequest,
    response: Response,
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> PublishApprovalResponse:
    """Create or idempotently replay a server-side publish approval request."""
    approval, created = service.request_publish_approval(db, workspace_id, payload)
    response.status_code = (
        http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK
    )
    return approval


@router.get("/{workspace_id}/approvals", response_model=list[PublishApprovalResponse])
def list_workspace_approvals(
    workspace_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> list[PublishApprovalResponse]:
    """List server-side publish approvals for a workspace."""
    return service.list_workspace_approvals(db, workspace_id, limit=limit)


@router.post("/{workspace_id}/cleanup", response_model=WorkspaceCleanupResponse)
def cleanup_workspace(
    workspace_id: str,
    actor: str = Query(default="system", min_length=1, max_length=128),
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
    service: WorkspaceService = Depends(get_workspace_service),
) -> WorkspaceCleanupResponse:
    """Safely delete isolated workspace directory and mark cleaned."""
    return service.cleanup_workspace(db, workspace_id, actor=actor, manager=manager)


@router.get("/{workspace_id}/events", response_model=list[WorkspaceAuditEvent])
def list_workspace_events(
    workspace_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> list[WorkspaceAuditEvent]:
    """List chronological audit events for a workspace."""
    return service.list_audit_events(db, workspace_id, limit=limit)


@approvals_router.post("/{approval_id}/confirm", response_model=PublishApprovalResponse)
def confirm_publish_approval(
    approval_id: str,
    payload: PublishApprovalConfirmRequest,
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> PublishApprovalResponse:
    """Confirm or reject a pending server-side publish approval."""
    return service.confirm_publish_approval(db, approval_id, payload)


@approvals_router.post("/{approval_id}/revoke", response_model=PublishApprovalResponse)
def revoke_publish_approval(
    approval_id: str,
    payload: PublishApprovalRevokeRequest,
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> PublishApprovalResponse:
    """Revoke a requested or approved server-side publish approval."""
    return service.revoke_publish_approval(db, approval_id, payload)


@approvals_router.get("/{approval_id}", response_model=PublishApprovalResponse)
def get_publish_approval(
    approval_id: str,
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> PublishApprovalResponse:
    """Fetch a single server-side publish approval by ID."""
    return service.get_publish_approval(db, approval_id)
