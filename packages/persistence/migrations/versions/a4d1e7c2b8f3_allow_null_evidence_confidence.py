"""allow null evidence confidence

证据置信度原先被建成 NOT NULL + server_default '0'，于是「模型没有给出置信度」
会被静默写成 0.0，界面上显示成「置信度 0%」——把「没给」显示成「确信度为 0」，
等于替模型编造了一个它从未表达过的判断。

改成可空：NULL = 未提供，0.0 = 模型确实给出了 0。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d1e7c2b8f3"
down_revision: str | None = "f15c2d9e6a43"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("evidence_items") as batch:
        batch.alter_column(
            "confidence",
            existing_type=sa.Float(),
            nullable=True,
            server_default=None,
        )
    # 此前的语义是「0 表示未提供」（观察契约缺省 0.0、模型提示模板也写死 0.0），
    # 因此存量数据里的 0 一律代表「没给」而不是「确信度为 0」，重置为 NULL 才如实。
    op.execute("UPDATE evidence_items SET confidence = NULL WHERE confidence = 0")


def downgrade() -> None:
    op.execute("UPDATE evidence_items SET confidence = 0 WHERE confidence IS NULL")
    with op.batch_alter_table("evidence_items") as batch:
        batch.alter_column(
            "confidence",
            existing_type=sa.Float(),
            nullable=False,
            server_default="0",
        )
