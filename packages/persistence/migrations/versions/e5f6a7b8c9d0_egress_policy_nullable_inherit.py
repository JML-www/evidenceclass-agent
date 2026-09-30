"""出境策略改为「可空 = 跟随部署默认」

``workspace_policies.egress_policy`` 原本是 ``NOT NULL DEFAULT 'local_only'``，
于是库里每一个 ``local_only`` 都有两种可能——用户真的选了最严格档，或仅仅是
建行时抄了默认值——而**两者在数据里不可区分**。

后果不是显示问题而是功能失效：部署级环境变量
``EVIDENCECLASS_EGRESS_POLICY`` 被这份数据永远盖住，成了死配置。服务端明明
放开了，任务仍在 ``EGRESS_DENIED`` 上失败，界面上还显示「当前 local_only」，
看不出这是谁定的。

改成可空且无默认值后，NULL 明确表示「未设置，跟随部署默认」。生效顺序变为：

    工作区显式配置  >  部署默认（环境变量）  >  代码兜底 local_only

同时把**已经存在的** ``local_only`` 行复位为 NULL：它们的值与「未设置」本来就
等价（那个值来自 server_default，不是用户选择），复位只是把这件事显式化。
复位后是否放行仍由部署默认与用户之后的显式选择决定，默认姿态不变——部署默认
本身也是 fail-closed 的 ``local_only``。

只改 ``local_only`` 是有意的：其余取值（``text_external_allowed``、
``media_external_allowed``）不可能来自 server_default，一定是用户选的，必须保留。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: str | None = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 用 batch_alter_table：SQLite 不支持 ALTER COLUMN，普通 alter_column 会直接
    # 报 `near "ALTER": syntax error`，而迁移测试恰恰是在 SQLite 上跑的。
    with op.batch_alter_table("workspace_policies") as batch:
        batch.alter_column(
            "egress_policy",
            existing_type=sa.String(length=32),
            nullable=True,
            server_default=None,
        )
    op.execute(
        "UPDATE workspace_policies SET egress_policy = NULL "
        "WHERE egress_policy = 'local_only'"
    )


def downgrade() -> None:
    # 回到 NOT NULL 之前必须先把 NULL 填成一个具体值，否则约束加不上。
    # 用 local_only：那是这一列在旧版里的默认值，也是唯一 fail-closed 的选择。
    op.execute(
        "UPDATE workspace_policies SET egress_policy = 'local_only' "
        "WHERE egress_policy IS NULL"
    )
    with op.batch_alter_table("workspace_policies") as batch:
        batch.alter_column(
            "egress_policy",
            existing_type=sa.String(length=32),
            nullable=False,
            server_default="local_only",
        )
