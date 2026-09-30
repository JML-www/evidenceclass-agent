"""add structured job failure columns

此前 ``analysis_jobs`` 只记录 ``error_code``（历史上还常被写成 Python 异常类名，
例如 ``OperationalError``）与一段自由文本 ``error_message``。界面拿到这两样东西
无法判断「该做什么」，只能对所有失败显示同一句「请检查媒体格式和大小，再重新
运行」——于是一个数据库结构过期的错误被显示成素材问题，用户反复重试却永远失败。

本迁移补齐失败的结构化描述，字段由 ``packages/observability/reliability.py``
的失败目录统一产出：

  - error_category   失败归属层（INPUT/MEDIA/SCHEMA/DATABASE/MODEL/BROKER/BUDGET/
                     PERMISSION/RETRIEVAL/INTERNAL），用于错误切片与统计
  - error_retryable  是否值得重试
  - error_action     界面应当呈现的处置动作（RETRY/FIX_MEDIA/RESTART_TO_HEAL/…）
  - error_hint       可直接展示给用户的原因说明
  - failed_stage     失败发生在哪个阶段节点，便于定位

全部可空：历史失败记录没有这些字段，接口层会按 ``error_code`` 反查目录补算，
因此不需要回填数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b2c3d4e5f6a7"
# 接在证据帧级溯源迁移之后，使整条链只有单一 head。
down_revision: str | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    sa.Column("error_category", sa.String(length=32), nullable=True),
    sa.Column("error_retryable", sa.Boolean(), nullable=True),
    sa.Column("error_action", sa.String(length=32), nullable=True),
    sa.Column("error_hint", sa.Text(), nullable=True),
    sa.Column("failed_stage", sa.String(length=64), nullable=True),
)


def upgrade() -> None:
    with op.batch_alter_table("analysis_jobs") as batch:
        for column in _COLUMNS:
            batch.add_column(column)


def downgrade() -> None:
    with op.batch_alter_table("analysis_jobs") as batch:
        for column in reversed(_COLUMNS):
            batch.drop_column(column.name)
