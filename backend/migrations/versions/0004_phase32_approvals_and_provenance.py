"""Phase 3.2 server-side publish approvals table.

Revision ID: 0004_phase32_approvals_and_provenance
Revises: 0003_phase3_workspace_tables
Create Date: 2026-12-31 04:40:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0004_phase32_approvals_and_provenance"
down_revision: Union[str, None] = "0003_phase3_workspace_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create publish_approvals table and indexes."""
    op.create_table(
        "publish_approvals",
        sa.Column("approval_id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("repo_id", sa.String(length=128), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("requested_by", sa.String(length=128), nullable=False),
        sa.Column("approver_id", sa.String(length=128), nullable=True),
        sa.Column("approver_role", sa.String(length=32), nullable=True),
        sa.Column("approval_source", sa.String(length=64), nullable=True),
        sa.Column("confirmation_ref", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.workspace_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["repo_id"], ["repositories.repo_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("approval_id"),
    )
    op.create_index(
        "ix_publish_approvals_task_id",
        "publish_approvals",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_publish_approvals_workspace_id",
        "publish_approvals",
        ["workspace_id"],
        unique=False,
    )
    op.create_index(
        "ix_publish_approvals_repo_id",
        "publish_approvals",
        ["repo_id"],
        unique=False,
    )
    op.create_index(
        "ix_publish_approvals_status",
        "publish_approvals",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_publish_approvals_expires_at",
        "publish_approvals",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_publish_approvals_idempotency_key",
        "publish_approvals",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_publish_approvals_ws_status",
        "publish_approvals",
        ["workspace_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_publish_approvals_ws_branch_commit",
        "publish_approvals",
        ["workspace_id", "branch", "commit_sha"],
        unique=False,
    )


def downgrade() -> None:
    """Drop publish_approvals table and indexes."""
    op.drop_index(
        "ix_publish_approvals_ws_branch_commit", table_name="publish_approvals"
    )
    op.drop_index("ix_publish_approvals_ws_status", table_name="publish_approvals")
    op.drop_index(
        "ix_publish_approvals_idempotency_key", table_name="publish_approvals"
    )
    op.drop_index("ix_publish_approvals_expires_at", table_name="publish_approvals")
    op.drop_index("ix_publish_approvals_status", table_name="publish_approvals")
    op.drop_index("ix_publish_approvals_repo_id", table_name="publish_approvals")
    op.drop_index(
        "ix_publish_approvals_workspace_id", table_name="publish_approvals"
    )
    op.drop_index("ix_publish_approvals_task_id", table_name="publish_approvals")
    op.drop_table("publish_approvals")
