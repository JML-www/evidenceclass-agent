"""add attempt lineage for agent runs

此前重试复用同一条 ``agent_runs`` 记录（把 status 重置为 INITIALIZING），于是
「这个任务试了几次、每次为什么失败」在数据模型里是断的：后一次尝试覆盖了前一次
的痕迹。对一个以「可审计」立命的平台，这与核心主张直接冲突。

本迁移补齐尝试血缘，让每次尝试都是一条独立记录：

  - agent_runs.attempt            第几次尝试（1 起算）
  - agent_runs.failure_code       这次尝试的失败码（成功为 NULL）
  - agent_runs.failure_category   失败归属层，便于按层统计
  - agent_runs.failure_retryable  这次失败是否值得重试
  - agent_runs.failure_stage      失败发生在哪个阶段节点
  - analysis_jobs.attempt         当前尝试次数（冗余一份，列表接口免于再查 run）

历史行按 1 回填：它们此前只有一次尝试，语义正确。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3d4e5f6a7b8"
# 接在失败结构化字段迁移之后，保持单一 head。
down_revision: str | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("agent_runs") as batch:
        batch.add_column(
            sa.Column("attempt", sa.Integer(), nullable=False, server_default="1")
        )
        batch.add_column(sa.Column("failure_code", sa.String(length=64), nullable=True))
        batch.add_column(
            sa.Column("failure_category", sa.String(length=32), nullable=True)
        )
        batch.add_column(sa.Column("failure_retryable", sa.Boolean(), nullable=True))
        batch.add_column(sa.Column("failure_stage", sa.String(length=64), nullable=True))

    with op.batch_alter_table("analysis_jobs") as batch:
        batch.add_column(
            sa.Column("attempt", sa.Integer(), nullable=False, server_default="1")
        )


def downgrade() -> None:
    with op.batch_alter_table("analysis_jobs") as batch:
        batch.drop_column("attempt")

    with op.batch_alter_table("agent_runs") as batch:
        batch.drop_column("failure_stage")
        batch.drop_column("failure_retryable")
        batch.drop_column("failure_category")
        batch.drop_column("failure_code")
        batch.drop_column("attempt")
