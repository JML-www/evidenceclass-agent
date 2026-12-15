"""三个智能体的最小循环：观测者 / 计算者 / 表述者。

为什么要有这一层
----------------
在这之前，三个角色只是 `NODE_ROLES` 这张映射表里的**标签**：每个角色被调用一次，
调哪个工具写死在节点里，出错就整条流程失败。那不是智能体，是一段被命名的流水线。

这一层给每个角色三样东西：
1. **自己的循环**：决定 → 执行 → 自检 → 再决定（最多 N 轮，预算耗尽即停）；
2. **自己的工具集**：只允许它用的那几个，别的调不到；
3. **自己的停止理由**：`satisfied`（自检通过）/ `budget`（轮数用尽）/ `rejected`（决策非法）。

三条不许越的线（与项目主张一致，写进代码而不是只写进论文）
----------------------------------------------------------
* 观测者可以调视觉模型，但**不写数字**：人数与计数只能来自模型对画面的直接回答，
  并且要和可见人数自洽（计数之和 ≤ 可见人数）；数不清就是 `None`，不是 0。
* 计算者可以做**调度**，不能做**算术**：它输出的是「算哪些指标、怎么聚合」，
  参数只能是字段名与枚举；任何数值字面量一律拒绝，数字只能由确定性代码算出。
* 表述者可以**改写**文字，不能**改数字**：草稿里的每个数字都必须能在指标或证据里找到出处，
  找不到就重写；重写不过就停在 `gate_would_block`，交给外部的校验门，而不是自己放行。
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from packages.media_pipeline.vision import ALLOWED_LABELS

from .label_bridge import summarize_gaps, to_engine_frame
from .perception_tools import (
    ComputeMetricsRequest,
    NarrateReportRequest,
    ObservationRecord,
    ObserveFramesRequest,
    ObserveFramesResult,
)

ALLOWED_LABEL_SET = set(ALLOWED_LABELS)

#: 计算者允许申请的指标。名字是枚举，不是自由文本——否则模型可以凭空造一个指标名。
#:
#: 注意 `focus` **不在**这里：六标签封闭词表里没有「专注」这一项，
#: 专注率只能来自模型自评的 `focused` 计数，而实测那个数字是人数复制品。
#: 允许模型申请一个算不出来的指标，等于默许它编一个数，所以这里直接不给。
CALCULABLE_METRICS = (
    "participation",
    "interaction",
    "teacherGuidance",
    "abnormalRate",
)

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


@dataclass
class Round:
    """一轮决策的完整留痕。界面上「这个智能体转了几圈、为什么停」就靠它。"""

    index: int
    why: str
    action: str
    ok: bool
    note: str


@dataclass
class AgentOutcome:
    role: str
    rounds: list[Round] = field(default_factory=list)
    stop_reason: str = "satisfied"
    payload: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "stop_reason": self.stop_reason,
            "rounds": [vars(item) for item in self.rounds],
        }


class DecisionRejected(Exception):
    """决策不合法（工具越权、参数里带数字、引用不存在的字段）。"""


def metrics_self_check(
    result: Mapping[str, Any], evidence_ids: Sequence[str]
) -> tuple[bool, str]:
    """计算者的自检：指标块存在，且不把「缺失」写成 0。

    生产链路与 ``run-agents.py`` 共用这一份判断，避免出现「脚本里守规矩、
    线上不守」的两套标准。
    """

    metrics = _find_metrics(result)
    if not metrics:
        return False, "结果里没有指标块"
    zero_claims = [
        key
        for key, value in metrics.items()
        if value == 0 and key in {"focus", "participation"}
    ]
    if zero_claims and not evidence_ids:
        return False, f"指标 {zero_claims} 为 0 且没有任何证据支撑，疑似把缺失写成了 0"
    return True, f"指标 {len(metrics)} 项，证据 {len(evidence_ids)} 条"


def frame_retry_policy(failed: int, total: int) -> tuple[bool, str]:
    """观测者的帧级重试策略。

    一帧失败往往是模型偶发输出非 JSON，重试一次比直接丢掉这帧更划算；
    但如果**所有帧都失败**，那就不是偶发，重试只会白烧一次模型调用。
    """

    if failed == 0:
        return False, "全部帧观察成功"
    if failed >= total:
        return False, f"{total} 帧全部失败，不重试（属系统性问题，重试只会重复失败）"
    return True, f"{failed}/{total} 帧失败，重试一次失败帧"


class AgentLoop(ABC):
    """一个角色 = 一个循环 + 一套工具 + 一条停止条件。"""

    role = "agent"
    max_rounds = 2

    def __init__(self, *, decide_with_model: Callable[[str], str] | None = None) -> None:
        #: 传入的是一次「提示词 → 模型原文」的调用；为 None 时退化为确定性策略，
        #: 并在 trace 里标明 `decided_by=policy`，不伪装成模型决策。
        self._decide_with_model = decide_with_model

    # ------------------------------------------------------------------ 循环
    def run(self, goal: str, context: dict[str, Any]) -> AgentOutcome:
        history: list[Round] = []
        last_payload: Any = None
        for index in range(1, self.max_rounds + 1):
            raw = self._decide_with_model(goal) if self._decide_with_model else ""
            try:
                decision = self.decide(goal, context, history, raw)
            except DecisionRejected as exc:
                history.append(Round(index, "决策非法", "rejected", False, str(exc)))
                # 非法决策不重试同一轮：重试只会得到同一种错误。
                return AgentOutcome(self.role, history, "rejected", last_payload)

            try:
                payload = self.act(decision, context)
            except Exception as exc:  # noqa: BLE001 - 工具失败是循环要处理的事，不是崩溃
                history.append(
                    Round(index, decision.why, decision.action, False, f"工具失败：{exc}")
                )
                context = {**context, "last_error": str(exc)}
                continue

            last_payload = payload
            ok, note = self.reflect(payload, context)
            history.append(Round(index, decision.why, decision.action, ok, note))
            if ok:
                return AgentOutcome(self.role, history, "satisfied", payload)
            # 自检不过：把原因喂回下一轮的决策上下文。
            context = {**context, "self_check": note, "previous": payload}

        return AgentOutcome(self.role, history, "budget", last_payload)

    # ------------------------------------------------------- 子类的三个钩子
    @abstractmethod
    def decide(
        self,
        goal: str,
        context: dict[str, Any],
        history: Sequence[Round],
        raw: str,
    ) -> Decision:
        ...

    @abstractmethod
    def act(self, decision: Decision, context: dict[str, Any]) -> Any:
        ...

    @abstractmethod
    def reflect(self, payload: Any, context: dict[str, Any]) -> tuple[bool, str]:
        ...


@dataclass
class Decision:
    action: str
    args: dict[str, Any]
    why: str = ""


def parse_decision(raw: str, *, allowed_actions: Sequence[str]) -> dict[str, Any]:
    """从模型原文里取出 JSON 决策。取不到就抛 `DecisionRejected`，不猜。"""

    if not raw or not raw.strip():
        raise DecisionRejected("模型没有给出决策（空响应）")
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise DecisionRejected("模型响应里没有 JSON 决策")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise DecisionRejected(f"决策不是合法 JSON：{exc}") from exc
    action = str(data.get("action", ""))
    if action not in allowed_actions:
        raise DecisionRejected(f"工具越权：{action!r} 不在 {list(allowed_actions)}")
    args = data.get("args") or {}
    if not isinstance(args, dict):
        raise DecisionRejected("args 必须是对象")
    return {"action": action, "args": args, "why": str(data.get("why", ""))[:120]}


# --------------------------------------------------------------------------- #
# 观测者
# --------------------------------------------------------------------------- #
class ObserverAgent(AgentLoop):
    """看素材、出观察。可以调视觉模型，但不能写数字。"""

    role = "observer"
    max_rounds = 2

    #: 给模型一个「合法填空样例」。
    #:
    #: 契约要求六类标签**各出现一次**（min_length=max_length=6），`evidence` 至少一条
    #: 非空文字。实测模型最容易犯的错是把区域名塞进 `evidence`（得到空字符串列表），
    #: 所以样例里把两者写清楚：`regions` 是枚举，`evidence` 是「你看到了什么」。
    #: 这是改提示，不是放宽契约——六个标签、null 语义、evidence 必填一条都没动。
    SHAPE_EXAMPLE = (
        '{"visible_person_count": 28, "labels": ['
        '{"label": "raise_hand", "count": 3, "regions": ["front"], "confidence": 0.5,'
        ' "evidence": ["three students in the front rows have a hand up"]},'
        '{"label": "standing", "count": null, "regions": [], "confidence": null,'
        ' "evidence": ["no student is standing in this frame"]},'
        '{"label": "reading_or_writing_visible", "count": 20, '
        '"regions": ["middle"], "confidence": 0.5,'
        ' "evidence": ["most students are looking down at books or notebooks"]},'
        '{"label": "group_discussion_visible", "count": null, "regions": [], "confidence": null,'
        ' "evidence": ["students sit individually, no group discussion visible"]},'
        '{"label": "teacher_at_podium", "count": null, "regions": [], "confidence": null,'
        ' "evidence": ["the podium area is out of the frame"]},'
        '{"label": "teacher_patrolling_visible", "count": null, "regions": [], "confidence": null,'
        ' "evidence": ["no teacher walking between desks is visible"]}'
        '], "limitations": ["back rows are partially occluded"]}'
    )

    #: 两个字段最容易被写反，单独点名一次。
    FIELD_RULES = (
        "Rules: `regions` must be a subset of [front, middle, back, teacher_zone]; "
        "`evidence` must contain at least one sentence describing what you actually saw "
        "(never empty, never a region name). If you cannot count a behaviour, set count to null "
        "but still write one evidence sentence explaining why."
    )

    def __init__(
        self,
        observe: Callable[[ObserveFramesRequest], ObserveFramesResult],
        *,
        decide_with_model: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(decide_with_model=decide_with_model)
        self._observe = observe

    def decide(self, goal, context, history, raw) -> Decision:
        frames: list[tuple[str, int]] = list(context.get("frames") or [])
        if not frames:
            raise DecisionRejected("没有可用帧")
        feedback = str(context.get("self_check") or "").strip()
        if feedback and history:
            # 第二轮：把上一轮被拒的具体原因告诉模型，并要求它照样例填。
            instruction = (
                f"Your previous output was rejected: {feedback}. "
                "Fix it and return strict JSON again. "
                + self.FIELD_RULES
                + " Shape to follow: "
                + self.SHAPE_EXAMPLE
            )
            return Decision(
                "observe_frames",
                {"frame_limit": len(frames), "instruction": instruction},
                "按拒绝原因修正输出",
            )
        instruction = (
            "Observe this classroom frame and count the six observable behaviours. "
            "Return strict JSON with all six labels, each exactly once. "
            + self.FIELD_RULES
            + " Shape to follow: "
            + self.SHAPE_EXAMPLE
        )
        return Decision(
            "observe_frames",
            {"frame_limit": len(frames), "instruction": instruction},
            "首轮全量观察",
        )

    def act(self, decision: Decision, context: dict[str, Any]) -> ObserveFramesResult:
        frames = list(context.get("frames") or [])[: int(decision.args.get("frame_limit") or 0)]
        request = ObserveFramesRequest(
            workspace_id=str(context.get("workspace_id") or ""),
            frames=frames,
            instruction=str(decision.args.get("instruction") or ""),
        )
        return self._observe(request)

    def reflect(self, payload: ObserveFramesResult, context: dict[str, Any]) -> tuple[bool, str]:
        if not payload.observed:
            # 把后端给的具体原因带出去：只说「没观察到」的话，下一轮模型不知道要改什么。
            reason = (payload.limitations or ["后端没有产出任何观察"])[0]
            return False, f"没有产出可用观察：{reason}"
        observations = payload.observations
        if not observations:
            return False, "观察列表为空"
        usable = 0
        for record in observations:
            counts = {k: v for k, v in (record.label_counts or {}).items() if v is not None}
            visible = record.visible_person_count
            if visible is not None and counts and sum(counts.values()) > visible:
                return False, f"{record.asset_ref} 分项计数之和超过可见人数，观测不自洽"
            if counts:
                usable += 1
        if usable == 0:
            return False, "所有帧的行为计数都是空（模型数不清），需要只数人后重试"
        return True, f"{usable}/{len(observations)} 帧有可用计数"


# --------------------------------------------------------------------------- #
# 计算者
# --------------------------------------------------------------------------- #
class CalculatorAgent(AgentLoop):
    """只算指标：模型决定「算哪些、怎么聚合」，数字由确定性代码产生。"""

    role = "calculator"
    max_rounds = 2

    def __init__(
        self,
        compute: Callable[[ComputeMetricsRequest], Any],
        *,
        decide_with_model: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(decide_with_model=decide_with_model)
        self._compute = compute

    def decide(self, goal, context, history, raw) -> Decision:
        if raw:
            data = parse_decision(raw, allowed_actions=("compute_metrics",))
            args = data["args"]
            metrics = args.get("metrics") or list(CALCULABLE_METRICS)
            if not isinstance(metrics, list) or not all(isinstance(m, str) for m in metrics):
                raise DecisionRejected("metrics 必须是字符串列表")
            unknown = [m for m in metrics if m not in CALCULABLE_METRICS]
            if unknown:
                raise DecisionRejected(f"指标名不在枚举内：{unknown}")
            # 核心约束：模型可以选指标与聚合方式，但不能带数值。
            for key, value in args.items():
                if key == "metrics":
                    continue
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    raise DecisionRejected(f"计算者不能提供数值：{key}={value}")
            return Decision("compute_metrics", {"metrics": metrics}, data["why"])
        return Decision(
            "compute_metrics", {"metrics": list(CALCULABLE_METRICS)}, "策略：算全部可算指标"
        )

    def act(self, decision: Decision, context: dict[str, Any]) -> Any:
        payload = context.get("structured_payload")
        if payload is None:
            raise ValueError("没有结构化输入，拒绝在空数据上算指标（不能把缺失算成 0）")
        return self._compute(ComputeMetricsRequest(
            workspace_id=str(context.get("workspace_id") or ""),
            structured_payload=payload,
        ))

    def reflect(self, payload: Any, context: dict[str, Any]) -> tuple[bool, str]:
        if not getattr(payload, "payload_supplied", False):
            return False, "引擎没有拿到结构化输入"
        result = getattr(payload, "result", None) or {}
        return metrics_self_check(result, list(getattr(payload, "evidence_ids", []) or []))


def _find_metrics(result: Mapping[str, Any]) -> dict[str, Any]:
    """找指标块。引擎把它放在 summary.metrics，旧结构可能在顶层 metrics。"""

    summary = result.get("summary")
    if isinstance(summary, Mapping):
        nested = summary.get("metrics")
        if isinstance(nested, Mapping):
            return dict(nested)
    for key in ("metrics", "descriptive_metrics", "indicators"):
        value = result.get(key)
        if isinstance(value, Mapping):
            return dict(value)
    return {}


# --------------------------------------------------------------------------- #
# 表述者
# --------------------------------------------------------------------------- #
class NarratorAgent(AgentLoop):
    """把结果写成话：模型可以改写文字，不可以改数字。"""

    role = "narrator"
    max_rounds = 2

    def __init__(
        self,
        narrate: Callable[[NarrateReportRequest], Any],
        *,
        decide_with_model: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(decide_with_model=decide_with_model)
        self._narrate = narrate

    def decide(self, goal, context, history, raw) -> Decision:
        if context.get("self_check"):
            instruction = (
                "上一版草稿里出现了无法溯源的数字。请重写：只使用给定指标与证据里的数字，"
                "没有出处的数字直接不写；不要新增因果或推断。"
            )
        else:
            instruction = goal or "用中文写三到五句描述性结论，每个数字都必须来自给定指标或证据。"
        return Decision("narrate_report", {"instruction": instruction}, "按自检反馈写草稿")

    def act(self, decision: Decision, context: dict[str, Any]) -> Any:
        request = NarrateReportRequest(
            workspace_id=str(context.get("workspace_id") or ""),
            mode=str(context.get("mode") or "image"),
            analysis_result=context.get("analysis_result"),
            evidence_ids=list(context.get("evidence_ids") or []),
            instruction=str(decision.args.get("instruction") or ""),
        )
        return self._narrate(request)

    def reflect(self, payload: Any, context: dict[str, Any]) -> tuple[bool, str]:
        draft = getattr(payload, "draft", None)
        if not getattr(payload, "drafted", False) or not draft:
            return False, "没有产出草稿"
        allowed = _numbers_in(_collect_text(context))
        orphans = [n for n in _NUMBER_RE.findall(draft) if n not in allowed]
        if orphans:
            return False, f"草稿里有无法溯源的数字：{sorted(set(orphans))[:5]}"
        return True, f"草稿 {len(draft)} 字，数字均可溯源"


def _collect_text(context: Mapping[str, Any]) -> str:
    parts = [json.dumps(context.get("analysis_result") or {}, ensure_ascii=False, default=str)]
    parts.extend(str(item) for item in (context.get("evidence_texts") or []))
    return "\n".join(parts)


def _numbers_in(text: str) -> set[str]:
    return set(_NUMBER_RE.findall(text or ""))


# --------------------------------------------------------------------------- #
# 组装
# --------------------------------------------------------------------------- #
def observation_payload(records: Sequence[ObservationRecord], *, mode: str) -> dict[str, Any]:
    """把观察记录整理成确定性引擎认识的输入。

    这里**不做任何统计**：只做词表转换（六标签 → 引擎的学生/教师字段），
    缺失保持 `None`。聚合是计算者的工作，而且必须是代码，不是这一层的隐式把戏。

    转换复用 `label_bridge.to_engine_frame`：`focused` / `distracted` 没有对应的
    可观察标签，因此恒为 `None`——不是 0。这条边界已经在桥接层的文档里写明，
    这里不再另写一份，避免两处分头维护。
    """

    frames: list[dict[str, Any]] = []
    for record in records:
        frame = to_engine_frame(record)
        # EngineFrame 是模型对象，引擎要的是普通 dict；两种形态都兼容，
        # 免得以后改回 dataclass 时这里静默传进去一个不可序列化的东西。
        as_dict = (
            frame.model_dump() if hasattr(frame, "model_dump") else dict(vars(frame))
        )
        # 引擎要求每帧带 evidence：这里只列「模型报了什么计数」。
        # 模型的 limitations 不是事实证据，放进 evidence 会被台账当成一条独立观察
        # （「后排被遮挡」变成 E-xxx），所以它只留在 payload 的 limitations 里。
        counts = dict(record.label_counts or {})
        evidence = [f"{label}={value}" for label, value in counts.items()]
        if not evidence:
            evidence = ["no countable behaviour observed in this frame"]
        as_dict["evidence"] = evidence
        # 时间轴：引擎按 HH:MM:SS 解析 frame["time"]（只认两个冒号），
        # 给 "mm:ss" 会被判成无法解析并静默变 None——台账时间列就空了。
        seconds = int(round(record.timestamp_ms / 1000))
        as_dict["time"] = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
        as_dict["timestamp_ms"] = record.timestamp_ms
        # 帧级限制单独放，不再混进 evidence（否则每条限制都会变成一个 E-xxx 事实）。
        if record.limitations:
            as_dict["limitations"] = [str(item) for item in record.limitations]
        frames.append(as_dict)

    # image 模式只接受一帧；班级人数用该帧的可见人数，多帧（视频抽样）不冒充全班人数。
    student_count = records[0].visible_person_count if len(records) == 1 else None
    return {
        # 引擎的顶层字段是 camelCase（与 skill 的 analysis_data.json 一致），
        # 而帧内部是 snake_case（metrics.frame_metrics 直接读这些键）。
        # 两套命名并存是现状，这里按各自的口径写，不强行统一——统一要改引擎。
        "analysisMode": mode,
        "frames": frames,
        "courseInfo": {"studentCount": student_count},
        "limitations": summarize_gaps(list(records)),
    }
