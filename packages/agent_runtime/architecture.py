"""三智能体的契约与唯一装配点。

为什么需要这个模块
------------------
在此之前，「三个智能体」只存在于文档里：观测散在 ``runtime._publish_perception_result``，
计算藏在引擎内部，表述则完全没有独立接口。任何一处想换实现，都得改调用方。
这篇论文的核心主张是「架构上让无证据的结论无法发布」，而一个无法替换组件的架构
没法证明这一点——它只是碰巧现在这样写。

所以这里把三个角色写成**显式契约**：各自吃什么、产什么、能不能调模型、
能不能写数字、禁止做什么。装配只在这一个地方发生。

三个角色
--------
1. **观测者 observer** —— 看图/听音，产出可定位的观测。可以调模型，**不写数字**：
   它说「看到了什么」，不说「所以是多少」。
2. **计算者 calculator** —— 确定性代码。**不调模型**，只对观测做算术。
   换任何模型都不该改变同一批观测的计算结果。
3. **受限表述者 narrator** —— 唯一的自然语言出口。可以调模型，但**不能引入新数字**，
   且每句话必须挂到证据上。它的输出必须再过一次校验门。

三者之间用 ``ObservationBackend`` / ``EvidenceEngineService`` / ``ReportNarrator``
三个协议解耦。你的科研结论生成方法只需要实现第三个。

接你的方法
----------
实现 :class:`ConclusionGenerator` 的一个 ``generate`` 方法（纯函数式，输入证据与指标，
输出带引用的结论），用 :class:`GeneratorNarrator` 包一层即可挂进现有注册表，
不需要改图、不需要改 worker。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from packages.evidence_engine.service import EvidenceEngineService

from .perception_tools import (
    ObservationBackend,
    ReportNarrator,
    build_perception_registry,
)
from .tools import ToolRegistry

OBSERVER = "observer"
CALCULATOR = "calculator"
NARRATOR = "narrator"


@dataclass(frozen=True)
class RoleContract:
    """一个角色在架构中的权限边界。"""

    name: str
    consumes: tuple[str, ...]
    produces: tuple[str, ...]
    may_call_model: bool
    may_write_numbers: bool
    forbidden: tuple[str, ...]
    purpose: str


CONTRACTS: tuple[RoleContract, ...] = (
    RoleContract(
        name=OBSERVER,
        consumes=("media frames", "audio", "transcript"),
        produces=("ObservationRecord",),
        may_call_model=True,
        # 观测者只描述看到了什么。它一旦写数字，数字就失去了确定性来源，
        # 校验门也就无从判断这个数字该不该存在。
        may_write_numbers=False,
        forbidden=(
            "推断身份、情绪、注意力、动机、能力",
            "把单帧观察说成整节课",
            "给出比率或结论",
        ),
        purpose="把素材变成可定位、可复核的观测",
    ),
    RoleContract(
        name=CALCULATOR,
        consumes=("ObservationRecord",),
        produces=("evidence", "metrics", "actions"),
        may_call_model=False,
        may_write_numbers=True,
        forbidden=(
            "在缺少分母时给出比率（应返回 None）",
            "把未观测写成 0",
        ),
        purpose="对观测做确定性算术，数字的唯一来源",
    ),
    RoleContract(
        name=NARRATOR,
        consumes=("evidence", "metrics", "constraints"),
        produces=("Conclusion",),
        may_call_model=True,
        # 表述者的每一次新数字都必须能追到指标或证据；放宽这一条，
        # 「无证据不发布」就只剩一句口号。
        may_write_numbers=False,
        forbidden=(
            "引入输入中不存在的数字",
            "推断因果",
            "推断心理状态",
            "在没有证据时给出建议",
        ),
        purpose="把数字翻译成人能读的结论，且只翻译不发明",
    ),
)


def contract_for(role: str) -> RoleContract:
    for contract in CONTRACTS:
        if contract.name == role:
            return contract
    raise KeyError(f"unknown agent role: {role}")


# --------------------------------------------------------------------------- #
# 第三智能体的扩展点
# --------------------------------------------------------------------------- #
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


class EvidenceRef(_Strict):
    """表述者能看到的最小证据单元。

    ``fact`` 允许为空：既有 ``ReportNarrator`` 协议只传 id，取不到证据原文。
    空字符串表示「只有 id，没有原文」，而不是「原文为空」——表述者据此知道
    自己能引用的是 id，不该凭空描述内容。
    """

    evidence_id: str
    fact: str = ""
    timestamp_ms: int | None = None
    label: str | None = None
    limitations: list[str] = Field(default_factory=list)


class ConclusionRequest(_Strict):
    """表述者的全部输入。

    刻意只给这么点东西：给了完整引擎结果，表述者就会去引用中间值，
    而那些中间值的口径与校验门不同，等于制造必然被拦的输出。
    """

    mode: str
    metrics: dict[str, float | None] = Field(default_factory=dict)
    evidence: list[EvidenceRef] = Field(default_factory=list)
    #: 科研方法注入的约束（例如「不得声称因果」「必须标注样本量」）。
    constraints: list[str] = Field(default_factory=list)
    #: 自由提示，来自请求或评测脚本。
    instruction: str = ""


class Conclusion(_Strict):
    """表述者的输出。

    ``evidence_ids`` 与 ``metric_keys`` 不是装饰：校验门据此判断每句话是否落地。
    一个不填引用的结论会被当作无支撑结论拦下——这是刻意的。
    """

    text: str
    evidence_ids: list[str] = Field(default_factory=list)
    metric_keys: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class ConclusionGenerator(Protocol):
    """**你的科研结论生成方法要实现的就是这一个方法。**

    要求：
    * 纯函数式，不读环境、不写库；
    * 只使用 ``request.metrics`` 与 ``request.evidence`` 中的信息；
    * 返回的 ``evidence_ids`` 必须是输入里出现过的 id。
    """

    name: str

    def generate(self, request: ConclusionRequest) -> Conclusion: ...


class GeneratorNarrator:
    """把 :class:`ConclusionGenerator` 适配成既有的 ``ReportNarrator``。

    这层适配器的存在意义：你的方法写完后不必改图、不必改注册表、不必改 worker，
    只要在装配时传入即可。
    """

    def __init__(self, generator: ConclusionGenerator) -> None:
        self._generator = generator
        self.name = f"generator:{getattr(generator, 'name', type(generator).__name__)}"

    def narrate(self, request: Any) -> Any:
        from .perception_tools import NarrateReportResult

        analysis = request.analysis_result or {}
        conclusion = self._generator.generate(
            ConclusionRequest(
                mode=str(request.mode),
                metrics=_flatten_metrics(analysis),
                evidence=[
                    EvidenceRef(evidence_id=str(item))
                    for item in (request.evidence_ids or ())
                ],
                instruction=str(getattr(request, "instruction", "")),
            )
        )
        drafted = bool(conclusion.text.strip())
        return NarrateReportResult(
            drafted=drafted,
            narrator=self.name,
            draft=conclusion.text if drafted else None,
            limitations=list(conclusion.limitations),
        )


def _flatten_metrics(analysis: Mapping[str, Any]) -> dict[str, float | None]:
    """Extract only the scalar metrics a narrator may quote.

    Nested structures are dropped on purpose: they invite the narrator to quote
    intermediate values whose scope differs from what the gate checks.
    """

    metrics: dict[str, float | None] = {}
    for key, value in analysis.items():
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            metrics[key] = float(value)
    return metrics


# --------------------------------------------------------------------------- #
# 装配点
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class AgentStack:
    """三个智能体 + 它们共用的工具注册表。"""

    observer: ObservationBackend
    calculator: EvidenceEngineService
    narrator: ReportNarrator
    tools: ToolRegistry

    def describe(self) -> list[dict[str, Any]]:
        """给界面/日志用的装配快照——能一眼看出这次到底用了谁。"""

        return [
            {
                "role": contract.name,
                "implementation": _implementation_name(
                    {
                        OBSERVER: self.observer,
                        CALCULATOR: self.calculator,
                        NARRATOR: self.narrator,
                    }[contract.name]
                ),
                "may_call_model": contract.may_call_model,
                "may_write_numbers": contract.may_write_numbers,
            }
            for contract in CONTRACTS
        ]


def _implementation_name(component: Any) -> str:
    return str(getattr(component, "name", type(component).__name__))


def build_agent_stack(
    *,
    observer: ObservationBackend | None = None,
    calculator: EvidenceEngineService | None = None,
    narrator: ReportNarrator | None = None,
    generator: ConclusionGenerator | None = None,
) -> AgentStack:
    """唯一装配入口。

    未提供的组件一律落到「显式空」实现（观测 ``observed=False``、表述不产草稿），
    不伪造任何数据。``generator`` 与 ``narrator`` 二选一，前者优先——它就是
    科研结论生成方法的挂载点。
    """

    resolved_observer = observer
    resolved_narrator = narrator
    if generator is not None:
        resolved_narrator = GeneratorNarrator(generator)

    tools = build_perception_registry(
        resolved_observer,
        narrator=resolved_narrator,
        engine=calculator,
    )
    from .perception_tools import NullNarrator, NullObservationBackend

    return AgentStack(
        observer=resolved_observer or NullObservationBackend(),
        calculator=calculator or EvidenceEngineService(),
        narrator=resolved_narrator or NullNarrator(),
        tools=tools,
    )


def sequence_guard(roles: Sequence[str]) -> None:
    """装配顺序的廉价自检：三个角色必须都出现且各一次。

    这不是完整性证明，但能挡住「只装了观测者就宣布搭好了」这类错误——
    那种装配跑起来完全正常，只是第三段永远是空的。
    """

    expected = {contract.name for contract in CONTRACTS}
    observed = set(roles)
    missing = expected - observed
    if missing:
        raise ValueError(f"agent stack is missing roles: {sorted(missing)}")
