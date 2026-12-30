"""SQLAlchemy 2 ORM models for Phase 3 repositories, workspaces, and audit events."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.schemas.workspace import ApprovalStatus, WorkspaceStatus


def utcnow() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(timezone.utc)


class RepositoryModel(Base):
    """Persistent record for an approved Git repository."""

    __tablename__ = "repositories"

    repo_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    remote_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    default_branch: Mapped[str] = mapped_column(
        String(128), nullable=False, default="main"
    )
    allowed_branches: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    requires_publish_approval: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    workspaces: Mapped[list["WorkspaceModel"]] = relationship(
        "WorkspaceModel",
        back_populates="repository",
        cascade="all, delete-orphan",
    )


class WorkspaceModel(Base):
    """Persistent record for an isolated repository workspace."""

    __tablename__ = "workspaces"
    __table_args__ = (
        Index("ix_workspaces_task_id_repo_id", "task_id", "repo_id"),
        Index("ix_workspaces_task_id_status", "task_id", "status"),
    )

    workspace_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    task_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    repo_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("repositories.repo_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    remote_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    sandbox_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, index=True
    )
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    workspace_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    base_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    working_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    base_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    head_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=WorkspaceStatus.PENDING.value,
        index=True,
    )
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    repository: Mapped["RepositoryModel"] = relationship(
        "RepositoryModel", back_populates="workspaces"
    )
    events: Mapped[list["WorkspaceAuditEventModel"]] = relationship(
        "WorkspaceAuditEventModel",
        back_populates="workspace",
        order_by="WorkspaceAuditEventModel.created_at.asc()",
        cascade="all, delete-orphan",
    )
    approvals: Mapped[list["PublishApprovalModel"]] = relationship(
        "PublishApprovalModel",
        back_populates="workspace",
        order_by="PublishApprovalModel.created_at.desc()",
        cascade="all, delete-orphan",
    )


class WorkspaceAuditEventModel(Base):
    """Append-only audit event associated with a WorkspaceModel."""

    __tablename__ = "workspace_audit_events"
    __table_args__ = (
        Index(
            "uq_workspace_audit_events_ws_idempotency",
            "workspace_id",
            "idempotency_key",
            unique=True,
        ),
        Index(
            "ix_workspace_audit_events_ws_created",
            "workspace_id",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    workspace_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("workspaces.workspace_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    task_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    repo_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    approval_granted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    operation: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )

    workspace: Mapped["WorkspaceModel"] = relationship(
        "WorkspaceModel", back_populates="events"
    )


class PublishApprovalModel(Base):
    """Server-side publish approval bound to a workspace, branch, and commit SHA."""

    __tablename__ = "publish_approvals"
    __table_args__ = (
        Index("ix_publish_approvals_ws_status", "workspace_id", "status"),
        Index(
            "ix_publish_approvals_ws_branch_commit",
            "workspace_id",
            "branch",
            "commit_sha",
        ),
    )

    approval_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    task_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    workspace_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("workspaces.workspace_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    repo_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("repositories.repo_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    approver_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approver_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    approval_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmation_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ApprovalStatus.REQUESTED.value,
        index=True,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    workspace: Mapped["WorkspaceModel"] = relationship(
        "WorkspaceModel", back_populates="approvals"
    )
