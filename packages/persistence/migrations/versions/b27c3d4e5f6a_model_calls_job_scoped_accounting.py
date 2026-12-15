"""model_calls 允许脱离工具调用记账；新增自建模型端点表

两部分改动，理由不同，放在同一个迁移里是因为它们属于同一件事：
**让「换基底模型」这件事可配置、可追溯**。

一、``model_calls``
------------------
``tool_call_id`` 原本是 NOT NULL 外键，只有经过 ``ToolRegistry`` 的调用才记得到账。
但生产链路的观测者是**直接调用**视觉模型的（手写帧级循环，不建 tool_call），
于是每一次真实调用都无处落账——``model_calls`` 长期是空表，「这次任务用了哪个
模型、调用几次、耗时多少」全部无从回答，换基底模型之后也无法验证是否真的生效。

1. ``tool_call_id`` 改为可空：空值表示「不属于任何工具调用」，不是「不知道」。
2. 直接挂 ``job_id`` 与 ``step_id``：按任务/步骤聚合是最常做的查询，
   不该为了拿到这两个值去 join 四张表。
3. 新增 ``capability``：text / vision / asr / ocr 分开统计。同一个工作区里
   两条链路的模型可能来自不同 Provider，混在一起算平均延迟会误导。

二、``model_endpoints``
----------------------
用户自建 OpenAI 兼容端点。把「换模型」做成一条数据而不是一次代码改动：
界面里填地址与模型名，保存后即出现在模型下拉里。

本迁移同时把历史上分叉出的两个 head（``a16b1c2d3e4f`` 与 ``e8814e4a9c20``）
合并成一个，此后只保留单一 head。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b27c3d4e5f6a"
down_revision: str | Sequence[str] | None = ("a16b1c2d3e4f", "e8814e4a9c20")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "model_endpoints",
        sa.Column(
            "workspace_id",
            sa.Uuid(),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("label", sa.String(length=64), nullable=False),
        sa.Column("base_url", sa.String(length=512), nullable=False),
        sa.Column("api_key", sa.String(length=512), nullable=False),
        sa.Column("text_model", sa.String(length=128), nullable=True),
        sa.Column("vision_model", sa.String(length=128), nullable=True),
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("workspace_id", "label", name="uq_model_endpoints_label"),
    )

    with op.batch_alter_table("model_calls") as batch:
        batch.alter_column("tool_call_id", existing_type=sa.Uuid(), nullable=True)
        # 外键必须显式命名：batch 模式在 SQLite 上靠重建表实现，匿名约束会报
        # 「Constraint must have a name」。
        batch.add_column(
            sa.Column(
                "job_id",
                sa.Uuid(),
                sa.ForeignKey(
                    "analysis_jobs.id",
                    ondelete="CASCADE",
                    name="fk_model_calls_job",
                ),
                nullable=True,
            )
        )
        batch.add_column(
            sa.Column(
                "step_id",
                sa.Uuid(),
                sa.ForeignKey(
                    "agent_steps.id",
                    ondelete="SET NULL",
                    name="fk_model_calls_step",
                ),
                nullable=True,
            )
        )
        # server_default 只用于给历史行回填；新行的值由代码显式写入。
        batch.add_column(
            sa.Column(
                "capability", sa.String(length=32), nullable=False, server_default="text"
            )
        )
    op.create_index("ix_model_calls_job", "model_calls", ["job_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_model_calls_job", table_name="model_calls")
    with op.batch_alter_table("model_calls") as batch:
        batch.drop_column("capability")
        batch.drop_column("step_id")
        batch.drop_column("job_id")
        batch.alter_column("tool_call_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_table("model_endpoints")
