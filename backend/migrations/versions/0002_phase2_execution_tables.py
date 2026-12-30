"""Phase 2 execution, event, artifact, and sandbox reservation tables.

Revision ID: 0002_phase2_execution_tables
Revises: 0001_initial_schema
Create Date: 2026-12-30 16:45:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0002_phase2_execution_tables"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create Phase 2 execution tables and their indexes."""
    op.create_table(
        "execution_sessions",
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("subtask_id", sa.String(length=128), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("sandbox_id", sa.String(length=255), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=True),
        sa.Column("worker_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column("working_dir", sa.String(length=1024), nullable=False),
        sa.Column("repo_url", sa.String(length=2048), nullable=True),
        sa.Column("required_tools", sa.JSON(), nullable=False),
        sa.Column("tool_permissions", sa.JSON(), nullable=False),
        sa.Column("resource_requirements", sa.JSON(), nullable=False),
        sa.Column("approval_flags", sa.JSON(), nullable=False),
        sa.Column("checkpoint_id", sa.String(length=255), nullable=True),
        sa.Column("preferred_provider", sa.String(length=64), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("stdout_log", sa.Text(), nullable=False),
        sa.Column("stderr_log", sa.Text(), nullable=False),
        sa.Column("metadata", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index(
        "ix_execution_sessions_task_id",
        "execution_sessions",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_execution_sessions_idempotency_key",
        "execution_sessions",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_execution_sessions_sandbox_id",
        "execution_sessions",
        ["sandbox_id"],
        unique=False,
    )
    op.create_index(
        "ix_execution_sessions_provider",
        "execution_sessions",
        ["provider"],
        unique=False,
    )
    op.create_index(
        "ix_execution_sessions_status",
        "execution_sessions",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_execution_sessions_task_id_status",
        "execution_sessions",
        ["task_id", "status"],
        unique=False,
    )

    op.create_table(
        "execution_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"], ["execution_sessions.session_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_execution_events_session_id",
        "execution_events",
        ["session_id"],
        unique=False,
    )
    op.create_index(
        "ix_execution_events_task_id",
        "execution_events",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_execution_events_event_type",
        "execution_events",
        ["event_type"],
        unique=False,
    )
    op.create_index(
        "ix_execution_events_created_at",
        "execution_events",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "uq_execution_events_session_idempotency",
        "execution_events",
        ["session_id", "idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_execution_events_session_created",
        "execution_events",
        ["session_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "artifacts",
        sa.Column("artifact_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("path", sa.String(length=1024), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.String(length=255), nullable=False),
        sa.Column("preview", sa.Text(), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"], ["execution_sessions.session_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("artifact_id"),
    )
    op.create_index("ix_artifacts_session_id", "artifacts", ["session_id"], unique=False)
    op.create_index("ix_artifacts_task_id", "artifacts", ["task_id"], unique=False)
    op.create_index("ix_artifacts_created_at", "artifacts", ["created_at"], unique=False)
    op.create_index(
        "ix_artifacts_session_path", "artifacts", ["session_id", "path"], unique=False
    )

    op.create_table(
        "sandbox_reservations",
        sa.Column("reservation_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("sandbox_id", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"], ["execution_sessions.session_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("reservation_id"),
    )
    op.create_index(
        "ix_sandbox_reservations_session_id",
        "sandbox_reservations",
        ["session_id"],
        unique=False,
    )
    op.create_index(
        "ix_sandbox_reservations_provider",
        "sandbox_reservations",
        ["provider"],
        unique=False,
    )
    op.create_index(
        "ix_sandbox_reservations_sandbox_id",
        "sandbox_reservations",
        ["sandbox_id"],
        unique=False,
    )
    op.create_index(
        "ix_sandbox_reservations_status",
        "sandbox_reservations",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_sandbox_reservations_provider_status",
        "sandbox_reservations",
        ["provider", "status"],
        unique=False,
    )


def downgrade() -> None:
    """Drop Phase 2 execution tables and their indexes."""
    op.drop_index(
        "ix_sandbox_reservations_provider_status", table_name="sandbox_reservations"
    )
    op.drop_index("ix_sandbox_reservations_status", table_name="sandbox_reservations")
    op.drop_index(
        "ix_sandbox_reservations_sandbox_id", table_name="sandbox_reservations"
    )
    op.drop_index("ix_sandbox_reservations_provider", table_name="sandbox_reservations")
    op.drop_index(
        "ix_sandbox_reservations_session_id", table_name="sandbox_reservations"
    )
    op.drop_table("sandbox_reservations")

    op.drop_index("ix_artifacts_session_path", table_name="artifacts")
    op.drop_index("ix_artifacts_created_at", table_name="artifacts")
    op.drop_index("ix_artifacts_task_id", table_name="artifacts")
    op.drop_index("ix_artifacts_session_id", table_name="artifacts")
    op.drop_table("artifacts")

    op.drop_index("ix_execution_events_session_created", table_name="execution_events")
    op.drop_index(
        "uq_execution_events_session_idempotency", table_name="execution_events"
    )
    op.drop_index("ix_execution_events_created_at", table_name="execution_events")
    op.drop_index("ix_execution_events_event_type", table_name="execution_events")
    op.drop_index("ix_execution_events_task_id", table_name="execution_events")
    op.drop_index("ix_execution_events_session_id", table_name="execution_events")
    op.drop_table("execution_events")

    op.drop_index(
        "ix_execution_sessions_task_id_status", table_name="execution_sessions"
    )
    op.drop_index("ix_execution_sessions_status", table_name="execution_sessions")
    op.drop_index("ix_execution_sessions_provider", table_name="execution_sessions")
    op.drop_index("ix_execution_sessions_sandbox_id", table_name="execution_sessions")
    op.drop_index(
        "ix_execution_sessions_idempotency_key", table_name="execution_sessions"
    )
    op.drop_index("ix_execution_sessions_task_id", table_name="execution_sessions")
    op.drop_table("execution_sessions")
