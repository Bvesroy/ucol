"""SQLAlchemy 2 ORM models for Phase 2 execution sessions, events, artifacts, and reservations."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.schemas.execution import ExecutionStatus


def utcnow() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(timezone.utc)


class ExecutionSessionModel(Base):
    """Persistent record for an execution session running in a sandbox."""

    __tablename__ = "execution_sessions"
    __table_args__ = (
        Index("ix_execution_sessions_task_id_status", "task_id", "status"),
    )

    session_id: Mapped[str] = mapped_column(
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
    subtask_id: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True
    )
    sandbox_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, index=True
    )
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    worker_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ExecutionStatus.PENDING.value,
        index=True,
    )
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    working_dir: Mapped[str] = mapped_column(
        String(1024), nullable=False, default="/workspace"
    )
    repo_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    required_tools: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    tool_permissions: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    resource_requirements: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    approval_flags: Mapped[dict[str, bool]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    checkpoint_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    preferred_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    stdout_log: Mapped[str] = mapped_column(Text, nullable=False, default="")
    stderr_log: Mapped[str] = mapped_column(Text, nullable=False, default="")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON, nullable=False, default=dict
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    events: Mapped[list["ExecutionEventModel"]] = relationship(
        "ExecutionEventModel",
        back_populates="session",
        order_by="ExecutionEventModel.created_at.asc()",
        cascade="all, delete-orphan",
    )
    artifacts: Mapped[list["ArtifactModel"]] = relationship(
        "ArtifactModel",
        back_populates="session",
        order_by="ArtifactModel.created_at.asc()",
        cascade="all, delete-orphan",
    )
    reservations: Mapped[list["SandboxReservationModel"]] = relationship(
        "SandboxReservationModel",
        back_populates="session",
        order_by="SandboxReservationModel.created_at.asc()",
        cascade="all, delete-orphan",
    )


class ExecutionEventModel(Base):
    """Append-only execution event associated with an ExecutionSessionModel."""

    __tablename__ = "execution_events"
    __table_args__ = (
        Index(
            "uq_execution_events_session_idempotency",
            "session_id",
            "idempotency_key",
            unique=True,
        ),
        Index("ix_execution_events_session_created", "session_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("execution_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    task_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )

    session: Mapped["ExecutionSessionModel"] = relationship(
        "ExecutionSessionModel", back_populates="events"
    )


class ArtifactModel(Base):
    """Persistent file artifact metadata and optional content from an execution."""

    __tablename__ = "artifacts"
    __table_args__ = (Index("ix_artifacts_session_path", "session_id", "path"),)

    artifact_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("execution_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    task_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )

    session: Mapped["ExecutionSessionModel"] = relationship(
        "ExecutionSessionModel", back_populates="artifacts"
    )


class SandboxReservationModel(Base):
    """Tracks sandbox lease/reservation lifecycle for an execution session."""

    __tablename__ = "sandbox_reservations"
    __table_args__ = (
        Index("ix_sandbox_reservations_provider_status", "provider", "status"),
    )

    reservation_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("execution_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    profile_id: Mapped[str] = mapped_column(String(128), nullable=False)
    sandbox_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="reserved", index=True
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    session: Mapped["ExecutionSessionModel"] = relationship(
        "ExecutionSessionModel", back_populates="reservations"
    )
