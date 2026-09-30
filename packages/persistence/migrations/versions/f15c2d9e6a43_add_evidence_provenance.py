"""add evidence provenance columns

证据的来源类型、置信度与时间范围原本只写在 analysis_result 产物里，
界面要按这些字段展示证据，所以同步持久化到 evidence_items。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f15c2d9e6a43"
down_revision: str | None = "f14b1c8d5e32"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("evidence_items") as batch:
        batch.add_column(
            sa.Column(
                "source_type", sa.String(length=64), nullable=False, server_default="observation"
            )
        )
        batch.add_column(
            sa.Column("confidence", sa.Float(), nullable=False, server_default="0")
        )
        batch.add_column(sa.Column("timestamp_start_sec", sa.Float(), nullable=True))
        batch.add_column(sa.Column("timestamp_end_sec", sa.Float(), nullable=True))
        batch.add_column(
            sa.Column(
                "schema_version",
                sa.String(length=64),
                nullable=False,
                server_default="contracts.v0.1",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("evidence_items") as batch:
        batch.drop_column("schema_version")
        batch.drop_column("timestamp_end_sec")
        batch.drop_column("timestamp_start_sec")
        batch.drop_column("confidence")
        batch.drop_column("source_type")
