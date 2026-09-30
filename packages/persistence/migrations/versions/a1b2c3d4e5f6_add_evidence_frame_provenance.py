"""add evidence frame provenance columns

证据此前只持久化了一句 ``fact`` 文本加一个时间范围，无法回答「这条证据是从
哪一帧、哪个相机/区域、在什么采样与观测策略下、由哪个模型版本看到的」。
结论校验门要判定一条结论是否真的有证据支撑，靠的正是这些字段；缺了它们，
「可核查」就只能停留在文字上。

本迁移为 evidence_items 补齐帧级溯源：
  - timestamp_ms            全局毫秒时间轴（秒是浮点，毫秒是整数，用于精确导航）
  - camera_id               相机/流标识
  - region_id               画面区域（front/middle/back/teacher_zone）
  - label                   该证据支撑的可观测标签，如 raise_hand
  - visible_person_count    观测到的可见人数，未知为 NULL
  - sampling_policy_version 采样策略版本
  - observation_policy_version 观测标签词表版本
  - model_revision          产出观测的模型版本
  - content_hash            源帧字节的 sha256，用于检测篡改

全部可空：转写、OCR 与知识引用类证据没有相机与帧哈希，保持 NULL 是正确语义。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1b2c3d4e5f6"
# 接在密码重置迁移之后，使整条链只有单一 head。
down_revision: str | None = "b7e2f9a4c1d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("evidence_items") as batch:
        batch.add_column(sa.Column("timestamp_ms", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("camera_id", sa.String(length=128), nullable=True))
        batch.add_column(sa.Column("region_id", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("label", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("visible_person_count", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("sampling_policy_version", sa.String(length=64), nullable=True))
        batch.add_column(
            sa.Column("observation_policy_version", sa.String(length=64), nullable=True)
        )
        batch.add_column(sa.Column("model_revision", sa.String(length=128), nullable=True))
        batch.add_column(sa.Column("content_hash", sa.String(length=128), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("evidence_items") as batch:
        batch.drop_column("content_hash")
        batch.drop_column("model_revision")
        batch.drop_column("observation_policy_version")
        batch.drop_column("sampling_policy_version")
        batch.drop_column("visible_person_count")
        batch.drop_column("label")
        batch.drop_column("region_id")
        batch.drop_column("camera_id")
        batch.drop_column("timestamp_ms")
