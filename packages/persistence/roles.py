"""Workspace 角色与权限矩阵（教程阶段 13.1）。

数据面（Repository / SQL）永远带 workspace 过滤，这一点由 ``_workspace_id``
保证；这里定义的是「谁能在该 workspace 内执行哪类动作」。

两者缺一不可：只做数据面过滤，任何成员都能删数据；只做角色判断，
跨租户仍会读到别人的任务。权限点未定义时默认拒绝（fail closed）。
"""

from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    """workspace 内的四种角色。

    用 ``str, Enum`` 而非 ``StrEnum``：本项目的 venv 基于 Python 3.10，
    而 ``StrEnum`` 需要 3.11+。继承 ``str`` 后取值与比较行为保持一致。
    """

    OWNER = "OWNER"
    ANALYST = "ANALYST"
    REVIEWER = "REVIEWER"
    VIEWER = "VIEWER"


_ALL = frozenset({Role.OWNER, Role.ANALYST, Role.REVIEWER, Role.VIEWER})

#: 权限点 → 允许的角色集合。
PERMISSIONS: dict[str, frozenset[Role]] = {
    # workspace 自身：只有 Owner 能配置与删除
    "workspace:manage": frozenset({Role.OWNER}),
    "workspace:delete": frozenset({Role.OWNER}),
    # 分析任务：Analyst 负责创建与运行，读取对四个角色开放
    "job:create": frozenset({Role.OWNER, Role.ANALYST}),
    "job:run": frozenset({Role.OWNER, Role.ANALYST}),
    "job:delete": frozenset({Role.OWNER}),
    "job:read": _ALL,
    # 证据与产物：只读能力，四个角色都有
    "evidence:read": _ALL,
    # 人工复核：Reviewer 的本职
    "review:decide": frozenset({Role.OWNER, Role.REVIEWER}),
    # 知识库：涉及工作区知识来源，仅 Owner 可写
    "knowledge:manage": frozenset({Role.OWNER}),
    # 报告问答会产生消息记录（写操作），因此 Viewer 只读不提问
    "conversation:write": frozenset({Role.OWNER, Role.ANALYST}),
    "conversation:ask": frozenset({Role.OWNER, Role.ANALYST, Role.REVIEWER}),
}


def allowed_roles(permission: str) -> frozenset[Role]:
    """某个权限点允许的角色；未定义则返回空集合（默认拒绝）。"""

    return PERMISSIONS.get(permission, frozenset())


def role_allows(role: str, permission: str) -> bool:
    """角色是否具备该权限。未知角色一律拒绝。"""

    try:
        candidate = Role(str(role).strip().upper())
    except ValueError:
        return False
    return candidate in allowed_roles(permission)


def is_valid_role(role: str) -> bool:
    """判断字符串是否是受支持的角色名。"""

    try:
        Role(str(role).strip().upper())
    except ValueError:
        return False
    return True
