"""add phase-13 deletion audit table

删除审计刻意不设外键：任务被物理清理后记录仍需保留。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f14b1c8d5e32"
down_revision: str | None = "f13a0b7c4d21"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "deletion_audits",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "reason", sa.String(length=255), server_default="user_request", nullable=False
        ),
        sa.Column("purge_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("surfaces", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_deletion_audits_workspace_job",
        "deletion_audits",
        ["workspace_id", "job_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_deletion_audits_workspace_job", table_name="deletion_audits")
    op.drop_table("deletion_audits")
