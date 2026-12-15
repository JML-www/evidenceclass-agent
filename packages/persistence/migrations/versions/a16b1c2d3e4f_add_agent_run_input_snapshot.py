"""add agent run input snapshot

续跑（人工复核通过后继续）原本会**重新观察一遍素材**：重复调用视觉模型，
而且模型是非确定性的——复核人看到的证据与实际发布的内容可能不是同一份。

把首次运行的观察结果存成快照后，续跑直接读快照：不再调模型，
发布的内容与复核的内容严格一致。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a16b1c2d3e4f"
down_revision: str | None = "e5f6a7b8c9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("agent_runs") as batch:
        # 可空：老运行没有快照，续跑时退回"重新观察"并记一条告警。
        batch.add_column(sa.Column("input_snapshot_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("agent_runs") as batch:
        batch.drop_column("input_snapshot_json")
