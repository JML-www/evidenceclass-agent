"""为工作区策略表新增模型选择列

把「用哪个模型」从环境变量搬到工作区级配置：文本模型与视觉模型**分开存**，
因为课堂画面观察需要能读图的模型，而报告问答只需要文本，两者不是同一类模型。

两列都可空且无默认值：NULL 表示「未选择，用目录默认值」。
默认值留在代码里（packages/model_gateway/catalog.py），这样以后更换默认模型
不需要再写一次数据迁移，也不会让已存在的工作区永久停在旧默认上。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e5f6a7b8c9"
down_revision: str | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "workspace_policies",
        sa.Column("chat_model", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "workspace_policies",
        sa.Column("vision_model", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workspace_policies", "vision_model")
    op.drop_column("workspace_policies", "chat_model")
