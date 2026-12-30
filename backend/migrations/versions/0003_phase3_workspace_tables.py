"""Phase 3 repository, workspace, and workspace audit event tables.

Revision ID: 0003_phase3_workspace_tables
Revises: 0002_phase2_execution_tables
Create Date: 2026-12-31 04:05:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0003_phase3_workspace_tables"
down_revision: Union[str, None] = "0002_phase2_execution_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create Phase 3 repository, workspace, and audit event tables and indexes."""
    op.create_table(
        "repositories",
        sa.Column("repo_id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("remote_url", sa.String(length=2048), nullable=False),
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column("default_branch", sa.String(length=128), nullable=False),
        sa.Column("allowed_branches", sa.JSON(), nullable=False),
        sa.Column("requires_publish_approval", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("repo_id"),
    )
    op.create_index("ix_repositories_host", "repositories", ["host"], unique=False)
    op.create_index("ix_repositories_active", "repositories", ["active"], unique=False)

    op.create_table(
        "workspaces",
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("repo_id", sa.String(length=128), nullable=False),
        sa.Column("remote_url", sa.String(length=2048), nullable=False),
        sa.Column("sandbox_id", sa.String(length=255), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=True),
        sa.Column("workspace_path", sa.String(length=1024), nullable=False),
        sa.Column("base_ref", sa.String(length=255), nullable=False),
        sa.Column("working_branch", sa.String(length=255), nullable=False),
        sa.Column("base_commit", sa.String(length=64), nullable=True),
        sa.Column("head_commit", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error", sa.JSON(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["repo_id"], ["repositories.repo_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("workspace_id"),
    )
    op.create_index("ix_workspaces_task_id", "workspaces", ["task_id"], unique=False)
    op.create_index("ix_workspaces_repo_id", "workspaces", ["repo_id"], unique=False)
    op.create_index(
        "ix_workspaces_sandbox_id", "workspaces", ["sandbox_id"], unique=False
    )
    op.create_index("ix_workspaces_provider", "workspaces", ["provider"], unique=False)
    op.create_index("ix_workspaces_status", "workspaces", ["status"], unique=False)
    op.create_index(
        "ix_workspaces_idempotency_key",
        "workspaces",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_workspaces_task_id_repo_id",
        "workspaces",
        ["task_id", "repo_id"],
        unique=False,
    )
    op.create_index(
        "ix_workspaces_task_id_status",
        "workspaces",
        ["task_id", "status"],
        unique=False,
    )

    op.create_table(
        "workspace_audit_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("repo_id", sa.String(length=128), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("approval_granted", sa.Boolean(), nullable=False),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.workspace_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_workspace_audit_events_workspace_id",
        "workspace_audit_events",
        ["workspace_id"],
        unique=False,
    )
    op.create_index(
        "ix_workspace_audit_events_task_id",
        "workspace_audit_events",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_workspace_audit_events_repo_id",
        "workspace_audit_events",
        ["repo_id"],
        unique=False,
    )
    op.create_index(
        "ix_workspace_audit_events_operation",
        "workspace_audit_events",
        ["operation"],
        unique=False,
    )
    op.create_index(
        "ix_workspace_audit_events_created_at",
        "workspace_audit_events",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "uq_workspace_audit_events_ws_idempotency",
        "workspace_audit_events",
        ["workspace_id", "idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_workspace_audit_events_ws_created",
        "workspace_audit_events",
        ["workspace_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Drop Phase 3 repository, workspace, and audit event tables and indexes."""
    op.drop_index(
        "ix_workspace_audit_events_ws_created", table_name="workspace_audit_events"
    )
    op.drop_index(
        "uq_workspace_audit_events_ws_idempotency",
        table_name="workspace_audit_events",
    )
    op.drop_index(
        "ix_workspace_audit_events_created_at", table_name="workspace_audit_events"
    )
    op.drop_index(
        "ix_workspace_audit_events_operation", table_name="workspace_audit_events"
    )
    op.drop_index(
        "ix_workspace_audit_events_repo_id", table_name="workspace_audit_events"
    )
    op.drop_index(
        "ix_workspace_audit_events_task_id", table_name="workspace_audit_events"
    )
    op.drop_index(
        "ix_workspace_audit_events_workspace_id", table_name="workspace_audit_events"
    )
    op.drop_table("workspace_audit_events")

    op.drop_index("ix_workspaces_task_id_status", table_name="workspaces")
    op.drop_index("ix_workspaces_task_id_repo_id", table_name="workspaces")
    op.drop_index("ix_workspaces_idempotency_key", table_name="workspaces")
    op.drop_index("ix_workspaces_status", table_name="workspaces")
    op.drop_index("ix_workspaces_provider", table_name="workspaces")
    op.drop_index("ix_workspaces_sandbox_id", table_name="workspaces")
    op.drop_index("ix_workspaces_repo_id", table_name="workspaces")
    op.drop_index("ix_workspaces_task_id", table_name="workspaces")
    op.drop_table("workspaces")

    op.drop_index("ix_repositories_active", table_name="repositories")
    op.drop_index("ix_repositories_host", table_name="repositories")
    op.drop_table("repositories")
