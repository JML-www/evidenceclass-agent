"""工作区级策略的读写。

两项策略都在这里：

* **模型数据出境策略**（阶段 13.5）——决定数据能否发给外部模型。
* **模型选择**——该工作区用哪个文本模型、哪个视觉模型。

出境策略是**三层**的，读的时候按顺序取第一个有值的：

    工作区显式配置  >  部署默认（环境变量）  >  代码兜底 local_only

之所以要有「部署默认」这一层：一个部署（学校机房、教学服务器）可能有几十上百个
工作区，逐个设置出境策略既不现实也容易漏；而它对每个工作区都是同一个答案。

之所以必须有「代码兜底」这一层：配置缺失或写错时必须落到 ``local_only``。
配置读不到绝不能被解读成「放行」。

模型选择则相反，未选择返回 ``None``，由调用方回落到目录里的默认模型——
「未选择」和「选择了某个具体模型」必须能区分开，否则界面无法如实显示
「跟随默认」还是「已固定为 X」。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from packages.model_gateway.egress import deployment_default_policy

from .models import WorkspacePolicy

#: 最后一层的代码兜底值。**只在环境变量也没设时才会用到。**
DEFAULT_EGRESS_POLICY = "local_only"

#: 生效值的来源。
SOURCE_WORKSPACE = "workspace"
SOURCE_DEPLOYMENT = "deployment"


@dataclass(frozen=True)
class EgressPolicyState:
    """一份工作区出境策略的完整状态。

    三件事必须一起给出，否则界面上会出现「显示的是生效值、用户以为是自己设的」
    这类看不见的分歧——那正是这次 EGRESS_DENIED 的成因。
    """

    #: 工作区**显式**设置的值；``None`` 表示未设置。
    explicit: str | None
    #: 最终生效的值。
    effective: str
    #: 生效值来自哪里：``workspace``（显式配置）或 ``deployment``（部署默认）。
    source: str


def _row(session: Session, workspace_id: UUID, *, create: bool) -> WorkspacePolicy | None:
    row = session.get(WorkspacePolicy, workspace_id)
    if row is None and create:
        # 新建行时**不写**任何策略值：这一行可能是因为「选了模型」而创建的，
        # 那并不代表用户对出境策略做过选择。
        row = WorkspacePolicy(workspace_id=workspace_id)
        session.add(row)
        session.flush()
    return row


def read_egress_policy(session: Session, workspace_id: UUID) -> EgressPolicyState:
    """读取工作区出境策略的显式值、生效值与来源（不写库）。"""

    row = session.get(WorkspacePolicy, workspace_id)
    explicit = (row.egress_policy or "").strip() if row is not None else ""
    if explicit:
        return EgressPolicyState(
            explicit=explicit, effective=explicit, source=SOURCE_WORKSPACE
        )
    deployment = deployment_default_policy().value
    return EgressPolicyState(
        explicit=None, effective=deployment, source=SOURCE_DEPLOYMENT
    )


def resolve_egress_policy(session: Session, workspace_id: UUID) -> str:
    """取**生效**出境策略。

    调用方几乎总是想用这个：判权限、传进适配器作用域、返回给界面，用的都必须是
    同一个值，否则又会出现「两层各自按不同策略判断」的老问题。
    """

    return read_egress_policy(session, workspace_id).effective


def set_egress_policy(
    session: Session, workspace_id: UUID, policy: str | None
) -> EgressPolicyState:
    """写入出境策略；``None``／空串表示**清除**工作区设置，回到跟随部署默认。

    清除是一项独立操作，不是「设为某个值」的特例：用户把工作区从「只允许本地」
    改回「跟随服务端」之后，之后服务端再调整默认值应当继续对它生效。
    """

    normalized = (policy or "").strip().lower()
    if normalized:
        row = _row(session, workspace_id, create=True)
        assert row is not None  # create=True 时必然存在
        row.egress_policy = normalized
    else:
        row = _row(session, workspace_id, create=False)
        if row is not None:
            row.egress_policy = None
    session.flush()
    return read_egress_policy(session, workspace_id)


def resolve_models(session: Session, workspace_id: UUID) -> tuple[str | None, str | None]:
    """取工作区选择的 ``(文本模型, 视觉模型)``；未选择的位置是 ``None``。"""

    row = session.get(WorkspacePolicy, workspace_id)
    if row is None:
        return None, None
    chat = (row.chat_model or "").strip() or None
    vision = (row.vision_model or "").strip() or None
    return chat, vision


def set_models(
    session: Session,
    workspace_id: UUID,
    *,
    chat_model: str | None = None,
    vision_model: str | None = None,
) -> tuple[str | None, str | None]:
    """写入模型选择（调用方负责先用目录校验取值），返回落库后的值。

    传 ``None`` 表示「改回跟随默认」，而不是「保持不变」——调用方要改一个
    能力时，总是把两个都传齐，避免出现「只想改视觉却顺手把文本也覆盖了」
    这种只能靠读代码才能发现的行为。
    """

    row = _row(session, workspace_id, create=True)
    assert row is not None
    row.chat_model = (chat_model or "").strip() or None
    row.vision_model = (vision_model or "").strip() or None
    session.flush()
    return row.chat_model, row.vision_model
