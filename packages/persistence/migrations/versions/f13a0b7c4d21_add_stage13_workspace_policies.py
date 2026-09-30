"""add phase-13 workspace egress policy table

新增工作区级策略表，用于阶段 13.5 的模型数据出境开关。
默认值 local_only 与 packages/model_gateway/egress.py 的默认保持一致。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f13a0b7c4d21"
down_revision: str | None = "b8f4c2d1e610"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workspace_policies",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column(
            "egress_policy",
            sa.String(length=32),
            nullable=False,
            server_default="local_only",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workspace_id"),
    )


def downgrade() -> None:
    op.drop_table("workspace_policies")
