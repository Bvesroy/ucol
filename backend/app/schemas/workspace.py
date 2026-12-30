"""Pydantic v2 schemas for Phase 3 repository, workspace, and git delivery contracts."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class WorkspaceStatus(str, Enum):
    """Lifecycle states for a repository workspace."""

    PENDING = "pending"
    CLONING = "cloning"
    READY = "ready"
    DIRTY = "dirty"
    COMMITTED = "committed"
    PUBLISHED = "published"
    CLEANED = "cleaned"
    FAILED = "failed"


class ApprovalStatus(str, Enum):
    """Lifecycle states for a server-side publish approval."""

    REQUESTED = "requested"
    APPROVED = "approved"
    CONSUMING = "consuming"
    CONSUMED = "consumed"
    REJECTED = "rejected"
    EXPIRED = "expired"
    REVOKED = "revoked"
    FAILED = "failed"


class RepositoryRegisterRequest(BaseModel):
    """Request payload to register or update an approved repository."""

    schema_version: Literal["3.0"] = "3.0"
    repo_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    remote_url: str = Field(min_length=1, max_length=2048)
    host: str | None = Field(default=None, max_length=255)
    default_branch: str = Field(default="main", min_length=1, max_length=128)
    allowed_branches: list[str] = Field(
        default_factory=lambda: ["feat/*", "fix/*", "agent/*"]
    )
    requires_publish_approval: bool = True
    active: bool = True


class RepositorySpec(BaseModel):
    """Approved repository specification."""

    model_config = ConfigDict(from_attributes=True)

    schema_version: Literal["3.0"] = "3.0"
    repo_id: str
    name: str
    remote_url: str
    host: str
    default_branch: str
    allowed_branches: list[str] = Field(default_factory=list)
    requires_publish_approval: bool = True
    active: bool = True
    created_at: datetime


class WorkspaceCreateRequest(BaseModel):
    """Request payload to allocate an isolated repository workspace."""

    schema_version: Literal["3.0"] = "3.0"
    task_id: str = Field(min_length=1, max_length=64)
    repo_id: str = Field(min_length=1, max_length=128)
    base_ref: str = Field(default="main", min_length=1, max_length=255)
    working_branch: str = Field(min_length=1, max_length=255)
    sandbox_id: str | None = Field(default=None, max_length=255)
    actor: str = Field(default="system", min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=255)


class WorkspaceResponse(BaseModel):
    """Serialized repository workspace metadata and state."""

    model_config = ConfigDict(from_attributes=True)

    schema_version: Literal["3.0"] = "3.0"
    workspace_id: str
    task_id: str
    repo_id: str
    remote_url: str
    sandbox_id: str | None = None
    provider: str | None = None
    workspace_path: str
    base_ref: str
    working_branch: str
    base_commit: str | None = None
    head_commit: str | None = None
    status: WorkspaceStatus
    error: dict[str, Any] | str | None = None
    created_at: datetime
    updated_at: datetime


class WorkspaceCheckoutRequest(BaseModel):
    """Request payload to fetch or checkout a ref/branch in a workspace."""

    ref: str = Field(min_length=1, max_length=255)
    create_branch: bool = False
    actor: str = Field(default="system", min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=255)


class ChangedFileItem(BaseModel):
    """Single modified/untracked file entry in a workspace status response."""

    path: str = Field(min_length=1, max_length=1024)
    status: str = Field(min_length=1, max_length=64)


class WorkspaceStatusResponse(BaseModel):
    """Git status, HEAD, dirty state, and changed files for a workspace."""

    workspace_id: str
    repo_id: str
    branch: str
    head_commit: str | None = None
    dirty: bool = False
    changed_files: list[ChangedFileItem] = Field(default_factory=list)
    ahead: int = Field(default=0, ge=0)
    behind: int = Field(default=0, ge=0)


class WorkspaceDiffResponse(BaseModel):
    """Secret-redacted Git diff for a workspace."""

    workspace_id: str
    branch: str
    base_commit: str | None = None
    head_commit: str | None = None
    diff: str = ""
    truncated: bool = False


class WorkspaceCommitRequest(BaseModel):
    """Request payload to stage and commit changes on the working branch."""

    message: str = Field(min_length=1, max_length=4000)
    files: list[str] = Field(default_factory=list)
    actor: str = Field(default="system", min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=255)


class WorkspaceCommitResponse(BaseModel):
    """Result of committing changes in a workspace."""

    workspace_id: str
    repo_id: str
    branch: str
    commit_sha: str
    changed_files: list[str] = Field(default_factory=list)
    status: WorkspaceStatus = WorkspaceStatus.COMMITTED


class PublishApprovalCreateRequest(BaseModel):
    """Request payload to create a server-side publish approval."""

    actor: str = Field(default="system", min_length=1, max_length=128)
    commit_sha: str | None = Field(default=None, min_length=1, max_length=64)
    ttl_sec: int = Field(default=900, ge=1, le=3600)
    idempotency_key: str = Field(min_length=1, max_length=255)


class PublishApprovalConfirmRequest(BaseModel):
    """Request payload to confirm or reject a pending publish approval."""

    approver_id: str = Field(min_length=1, max_length=128)
    approver_role: str = Field(min_length=1, max_length=32)
    approval_source: str = Field(min_length=1, max_length=64)
    confirmation_ref: str | None = Field(default=None, max_length=255)
    decision: Literal["approved", "rejected"] = "approved"
    commit_sha: str | None = Field(default=None, min_length=1, max_length=64)


class PublishApprovalRevokeRequest(BaseModel):
    """Request payload to revoke a requested or approved publish approval."""

    actor: str = Field(default="system", min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=1000)


class PublishApprovalResponse(BaseModel):
    """Serialized server-side publish approval record."""

    model_config = ConfigDict(from_attributes=True)

    schema_version: Literal["3.2"] = "3.2"
    approval_id: str
    task_id: str
    workspace_id: str
    repo_id: str
    branch: str
    commit_sha: str
    requested_by: str
    approver_id: str | None = None
    approver_role: str | None = None
    approval_source: str | None = None
    confirmation_ref: str | None = None
    status: ApprovalStatus
    expires_at: datetime
    consumed_at: datetime | None = None
    idempotency_key: str
    created_at: datetime
    updated_at: datetime


class WorkspacePublishApprovalFlags(BaseModel):
    """Explicit approval flags required before publishing a workspace branch."""

    external_publish_approved: bool = False


class WorkspacePublishRequest(BaseModel):
    """Request payload to push a committed working branch to origin."""

    actor: str = Field(default="system", min_length=1, max_length=128)
    approval_id: str = Field(min_length=1, max_length=64)
    expected_commit_sha: str | None = Field(default=None, min_length=1, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=255)


class WorkspacePublishResponse(BaseModel):
    """Result of publishing a workspace branch to the remote repository."""

    workspace_id: str
    repo_id: str
    branch: str
    commit_sha: str
    remote_ref: str
    status: WorkspaceStatus = WorkspaceStatus.PUBLISHED
    pr_supported: bool = False
    pr_created: bool = False
    pr_url: str | None = None
    pr_number: int | None = None


class WorkspaceCleanupResponse(BaseModel):
    """Result of cleaning up an isolated workspace directory."""

    workspace_id: str
    repo_id: str
    status: WorkspaceStatus = WorkspaceStatus.CLEANED
    cleaned: bool = True
    message: str = "Workspace cleaned"


class WorkspaceAuditEvent(BaseModel):
    """Append-only audit event for workspace git operations."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    workspace_id: str
    task_id: str
    repo_id: str
    branch: str
    commit_sha: str | None = None
    actor: str
    approval_granted: bool = False
    operation: str
    message: str
    idempotency_key: str | None = None
    created_at: datetime
