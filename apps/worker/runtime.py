"""Durable Agent-run executor used by both Celery and the local test queue."""

from __future__ import annotations

import base64
import json
import logging
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from packages.agent_runtime import AgentGraph, AgentState, CapabilitySnapshot, RetryBudget

# 角色级的自检与重试策略：脚本（scripts/run-agents.py）与生产链路共用同一份，
# 避免出现「演示时守规矩、线上不守」的两套标准。
from packages.agent_runtime.agents import frame_retry_policy, metrics_self_check
from packages.agent_runtime.node_labels import NODE_LABELS, NODE_ROLES
from packages.agent_runtime.state import GateSummary
from packages.evidence_engine import EvidenceEngineService
from packages.evidence_engine.renderers import (
    render_actions_csv,
    render_evidence_csv,
    render_html,
    render_json,
    render_markdown,
)
from packages.evidence_engine.service import EngineInputError
from packages.media_pipeline.audio import AsrPipeline, AudioExtractor, EnergyVadChunker
from packages.media_pipeline.ocr import OcrPipeline
from packages.media_pipeline.probe import SafeMediaProbe
from packages.media_pipeline.sampling import ReproducibleFrameSampler, SamplingPolicy
from packages.model_gateway.contracts import InvocationContext, VisionRequest
from packages.model_gateway.egress import (
    MEDIA_CHANNEL,
    EgressDenied,
    egress_policy_scope,
    guard_external_call,
    is_external_provider,
)
from packages.model_gateway.interfaces import AsrModel, OcrModel, VisionModel
from packages.object_storage import ObjectStorageService
from packages.observability import (
    ReliabilityVerdict,
    StageTimeline,
    bind,
    classify_infrastructure_error,
    emit_event,
    record_media_processing,
    record_model_call,
    record_review_duration,
    record_tool_call,
    record_tool_retry,
    set_review_backlog,
    set_worker_active,
    spec_verdict,
)
from packages.observability import metrics as metrics_registry
from packages.observability.model_ledger import InvocationRecord, try_write_invocations
from packages.observability.tracing import TRACER as _tracer
from packages.persistence.agent_runtime import SqlCheckpointStore, SqlReviewService
from packages.persistence.events import JobEventService
from packages.persistence.models import (
    AgentRun,
    AnalysisJob,
    EvidenceItem,
    MediaAsset,
    Observation,
    ReviewItem,
)
from packages.persistence.policies import resolve_egress_policy

from .publication_guard import ReportBlocked, compose_report_text, guard_report

logger = logging.getLogger(__name__)


def _elapsed_ms_since(moment: datetime | None) -> float | None:
    """Milliseconds between a stored timestamp and now; ``None`` if unknown."""

    if moment is None:
        return None
    reference = moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - reference).total_seconds() * 1000.0)


def _revision_or_none(model_name: str | None) -> str | None:
    """把「模型名」收敛成可以写进 ``model_revision`` 的值。

    ``"unknown"`` 是流程里的占位串，不是模型版本。把它写进证据等于给这条证据
    编了一个不存在的来源——将来按模型分组统计时，「unknown」会聚成一个假的模型。
    宁可留空（NULL），让缺失可见。
    """

    if not model_name:
        return None
    cleaned = str(model_name).strip()
    if not cleaned or cleaned.lower() in {"unknown", "none", "null", "-"}:
        return None
    return cleaned


#: Map each graph node to the tool and model call it performs.  ``provider``/``model``
#: are placeholders under the offline deterministic adapter; a real model gateway
#: would supply the actual provider/model and token counts.  This is the single
#: source of truth for the node/tool/model spans emitted by the worker.
_NODE_OPERATIONS: dict[str, tuple[str | None, tuple[str, str] | None]] = {
    "inspect_assets": ("inspect_media", None),
    "observe_media": ("observe_media", ("deterministic-vlm", "qwen2.5-vl")),
    "observe_image": ("observe_media", ("deterministic-vlm", "qwen2.5-vl")),
    "transcribe_audio": ("transcribe_audio", None),
    "validate_observations": (None, None),
    "repair_observations": ("observe_media", None),
    "compute_metrics": (None, ("deterministic-llm", "qwen3.5")),
    "narrate_report": (None, ("deterministic-llm", "qwen3.5")),
    "verify_claims": ("verify_claims", ("deterministic-llm", "qwen3.5")),
    "revise_report": (None, ("deterministic-llm", "qwen3.5")),
    "publish_report": (None, None),
}

#: Nodes whose re-execution implies a tool retry (drives the retry-rate metric).
_NODE_RETRY_TOOL: dict[str, str] = {
    "repair_observations": "observe_media",
    "revise_report": "verify_claims",
}

#: 节点 → 角色。表在 packages.agent_runtime.node_labels —— API 下发步骤、worker 发事件
#: 用同一份，否则「轨迹里分得出谁干的、步骤详情分不出」迟早出现。
_NODE_ROLE = NODE_ROLES

#: 节点 → 界面文案。表在 packages.agent_runtime.node_labels —— API 返回步骤时也用同一份，
#: 否则「运行轨迹中文、步骤详情英文」迟早出现。
_NODE_LABEL = NODE_LABELS

#: 节点 → 进度百分比。只用来给用户一个"到哪了"的粗刻度，不参与任何判定。
_NODE_PROGRESS: dict[str, int] = {
    "initialize": 8,
    "inspect_assets": 12,
    "capability_router": 16,
    "transcribe_audio": 30,
    "observe_media": 45,
    "observe_image": 45,
    "validate_observations": 52,
    "repair_observations": 48,
    "ingest_transcript": 68,
    "compute_metrics": 72,
    "narrate_report": 82,
    "verify_claims": 90,
    "create_review_items": 95,
    "publish_report": 96,
    "fail_job": 96,
}


#: Instruction handed to the vision model when observing a classroom image. Kept
#: deliberately narrow: only what is visible, never identity/emotion/ability.
#:
#: 观察文本要求用简体中文：这是中文课堂的产品，证据要直接进中文报告与论文；
#: 输出英文会迫使读者在证据层做一次翻译，而翻译不是证据的一部分。
PROMPT_VERSION = "perception.v0.2"

PERCEPTION_INSTRUCTION = (
    "Observe this single classroom image and report only facts that are actually "
    "visible in it. Never infer student identity, emotion, attention level, ability, "
    "diagnosis, discipline, or whole-lesson quality. "
    "Fill visible_student_count with the total number of students you can see, then "
    "distribute those students into exactly these five behaviour markers: "
    "focused (looking at the board or teacher, or listening), "
    "head_down_reading_or_writing (reading or writing with head down), "
    "hand_raised (raising a hand), "
    "discussion (talking with neighbours or in groups), "
    "distracted (using a phone, sleeping, leaving the seat, or clearly not attending). "
    "Count a marker as an integer only when you can genuinely see it; write null for "
    "any marker you cannot determine. Never write 0 just because you are unsure ? 0 "
    "means you are certain that nobody shows that behaviour. The markers you do count "
    "must not sum to more than visible_student_count. Also fill the teacher posture "
    "markers you can genuinely see, and list the limitations of drawing conclusions "
    "from one frame. "
    "Write every evidence sentence and limitation in Simplified Chinese (简体中文)，"
    "描述的必须是这张图里看得见的东西，不要写猜测。"
    # 只讲规则不给形状时，免费视觉模型会返回散文或半截 JSON（实测报
    # `SchemaParseError: provider response was not valid JSON`）。给一个完整合法样例
    # 是最有效的修法——这是改提示，schema 与 null 语义一个字都没放宽。
    " Return ONLY this JSON object, no prose, no code fence:\n"
    '{"observation": {"frame_id": "frame-1", "visible_student_count": 28,'
    ' "focused": 5, "head_down_reading_or_writing": 20, "hand_raised": 3,'
    ' "discussion": null, "distracted": null,'
    ' "teacher": {"teaching": true, "blackboard_writing": false, "patrolling": false,'
    ' "questioning": null, "organizing_discussion": null, "guiding_students": false,'
    ' "using_slides": true},'
    ' "evidence": ["前排有三名学生举手", "多数学生低头书写"],'
    ' "limitations": ["后排部分被遮挡，无法判断"], "confidence": 0.5},'
    ' "regions": []}'
    " If a behaviour cannot be counted, set it to null and still explain why in limitations."
)

#: 视频抽帧的密度控制。0.8B 小模型逐帧推理约 20-30 秒/帧，帧数直接决定
#: 任务耗时，所以按**时长**决定帧数而不是一刀切：
#:   - 短片段（<1 分钟）仍取 3 帧：起点/中点/终点；
#:   - 之后每增长约 2 分钟补 1 帧（90 秒/帧的稀疏化）；
#:   - 上限 MAX_VIDEO_FRAME_SAMPLE_COUNT，防止一节 45 分钟的课抽 30 帧
#:     把一次分析拖成半小时。
MIN_VIDEO_FRAME_SAMPLE_COUNT = 3
MAX_VIDEO_FRAME_SAMPLE_COUNT = 10
VIDEO_FRAME_SAMPLE_SECONDS_PER_FRAME = 90.0


def _adaptive_frame_count(duration_seconds: float) -> int:
    """按时长算抽帧数；采样器只认 sample_count，密度策略在这一层决定。"""

    if duration_seconds <= 0:
        return MIN_VIDEO_FRAME_SAMPLE_COUNT
    count = int(duration_seconds / VIDEO_FRAME_SAMPLE_SECONDS_PER_FRAME) + 1
    return max(MIN_VIDEO_FRAME_SAMPLE_COUNT, min(MAX_VIDEO_FRAME_SAMPLE_COUNT, count))

#: OCR 置信度阈值与选择依据。OcrPipeline 会保留低置信度信号，阈值只决定
#: 一条识别结果是否作为结论使用；依据必须显式写出来，否则在弱光课堂画面里
#: 容易把误识别当成板书文字。
OCR_CONFIDENCE_THRESHOLD = 0.6
OCR_THRESHOLD_NOTE = "按教室板书与投影文字的可读性人工抽样确定的初始阈值"


def _data_uri(mime: str, raw: bytes) -> str:
    """把字节编码成模型可直接消费的 data URI。"""

    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


class _InMemoryFrameSink:
    """把抽出的帧留在内存里。

    视觉模型要的是 base64 图片数据，没必要为几帧 PNG 先落盘再读回来。
    """

    def __init__(self) -> None:
        self.frames: dict[str, bytes] = {}

    def put(
        self,
        *,
        asset_id: str,
        camera_id: str,
        global_timestamp_ms: int,
        sha256: str,
        data: bytes,
    ) -> str:
        key = f"{asset_id}:{camera_id}:{global_timestamp_ms}:{sha256[:16]}"
        self.frames[key] = data
        return key


@dataclass(frozen=True)
class _PerceptionBundle:
    """一次观察的原料：引擎负载、模型原话，以及发布阶段需要的事实。

    刻意**不含引擎结果**：引擎是确定性计算，属于编排图里的 `compute_metrics`，
    放在这里就等于绕过图再算一遍。
    """

    workspace_id: UUID
    payload: dict[str, Any]
    report_text: str
    observed_count: int
    model_name: str
    started_at: float
    asset_ref: str

    def to_snapshot(self) -> dict[str, Any]:
        """可落库的形态。``started_at`` 是本次进程的计时起点，没有跨进程意义，不存。"""

        return {
            "workspace_id": str(self.workspace_id),
            "payload": self.payload,
            "report_text": self.report_text,
            "observed_count": self.observed_count,
            "model_name": self.model_name,
            "asset_ref": self.asset_ref,
        }

    @classmethod
    def from_snapshot(cls, data: Mapping[str, Any] | None) -> _PerceptionBundle | None:
        """从库里的快照还原。字段不全就返回 None，让调用方退回重新观察。"""

        if not isinstance(data, Mapping):
            return None
        try:
            return cls(
                workspace_id=UUID(str(data["workspace_id"])),
                payload=dict(data["payload"]),
                report_text=str(data.get("report_text") or ""),
                observed_count=int(data.get("observed_count") or 0),
                model_name=str(data.get("model_name") or "unknown"),
                # 快照是上一次运行的观察，计时从读取这一刻重新开始。
                started_at=perf_counter(),
                asset_ref=str(data.get("asset_ref") or ""),
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class _GateVerdict:
    """校验门的结论，只保留发布阶段用得到的四个事实。"""

    checked: bool
    publishable: bool
    checked_claims: int
    issue_codes: tuple[str, ...]


def _verdict_from_gate(gate: GateSummary | None) -> _GateVerdict:
    """把图里的校验门结论翻译成发布阶段的判定。

    ``gate is None`` 表示**根本没跑校验门**（没有草稿）。这时 ``checked=False``
    而不是 ``publishable=True``——「没校验」和「校验通过」必须是两件事，
    发布阶段据此发 ``job.claims.unchecked`` 事件，而不是当成通过。
    """

    if gate is None:
        return _GateVerdict(checked=False, publishable=True, checked_claims=0, issue_codes=())
    return _GateVerdict(
        checked=gate.checked_claims > 0,
        publishable=gate.publishable,
        checked_claims=gate.checked_claims,
        issue_codes=tuple(gate.issue_codes),
    )


def _analysis_result_for(
    bundle: _PerceptionBundle, provided: dict[str, Any] | None
) -> dict[str, Any]:
    """拿到本次的引擎结果。

    图已经算过就直接复用——否则同一份 payload 会被算两遍，指标虽然确定性一致，
    但「谁算的」这件事会变得说不清：报告到底来自图的 compute_metrics，
    还是来自发布阶段另起的一次调用？只有一处算，才能说清。
    """

    if provided is not None:
        return provided
    return EvidenceEngineService().analyze_payload(bundle.payload)


def _unsupported_focus_note(observation: Any) -> str | None:
    """Flag a focus count that no behaviour breakdown supports.

    Measured pattern (2026-11-12, local 0.8B model): a frame showing only a
    teacher at the podium came back as ``visible_student_count=10, focused=10``
    with every other student behaviour ``null``.  The engine therefore published
    ``注意力 100`` — a fabricated conclusion, and worse than showing nothing,
    because it looks like a measurement.

    The signature is the giveaway: ``focused`` is either all or none of the
    visible students *and* nothing else was classified.  A model that actually
    looked would have produced at least one non-zero complement (someone reading,
    someone in discussion) or left ``focused`` null as well.

    This does not change the number; it attaches a limitation so the report says
    what the number rests on.  Silently rewriting it to null would hide the
    model's behaviour instead of describing it.
    """

    total = getattr(observation, "visible_student_count", None)
    focused = getattr(observation, "focused", None)
    if not isinstance(total, int) or total <= 0 or focused is None:
        return None

    complements = (
        "head_down_reading_or_writing",
        "hand_raised",
        "discussion",
        "distracted",
    )
    if any(getattr(observation, key, None) is not None for key in complements):
        return None
    if focused not in (0, total):
        return None

    return (
        f"focused={focused} 与 visible_student_count={total} 完全一致，"
        "且其余学生行为计数全为 null；该模式与「默认所有人专注/无人专注」不可区分，"
        "专注率应视为模型自评而非实测结果"
    )


def _perception_payload(
    *,
    mode: str,
    course_name: str,
    asset_name: str,
    observations: list[tuple[Any, float | None]],
    regions: list[Any],
) -> dict[str, Any]:
    """Shape vision observations into the deterministic Evidence Engine payload.

    The engine's image/video input is exactly the structure used by
    ``fixtures/structured/image-demo.json``. Producing that structure here lets a
    real observation reuse the very same evidence, metric and renderer code path
    that the structured mode already exercises.

    ``observations`` is a list of ``(observation, seconds)`` pairs — one entry per
    sampled frame. Each frame carries its own timestamp so every evidence item
    stays locatable on the video timeline. The old single-frame shape turned every
    ``time`` into the label ``"current image"``, which the engine (correctly)
    mapped to ``None`` — evidence existed but pointed nowhere in the video.
    """

    duration_sec = max(
        (seconds for _, seconds in observations if seconds is not None), default=None
    )
    lesson_time = (
        "whole clip" if duration_sec is not None and duration_sec > 0 else "current image"
    )
    frames = []
    for observation, seconds in observations:
        teacher = observation.teacher
        camera = getattr(observation, "camera_id", None)
        global_ms = getattr(observation, "global_timestamp_ms", None)
        sampling_policy = getattr(observation, "sampling_policy_version", None)
        model_revision = getattr(observation, "model_revision", None)
        frames.append(
            {
                "frame_id": observation.frame_id,
                # 引擎的 time_to_seconds 只接受数值秒或 HH:MM:SS；字符串标签一律
                # 变成 None 时间戳，证据就无法定位到视频位置。视频帧必须传秒数。
                "time": seconds if seconds is not None else "current image",
                # 全局毫秒时间轴是「帧级可导航」的无损形式：秒是浮点，毫秒是整数，
                # 界面据此可以精确解出源帧号，不产生取整漂移。
                "timestamp_ms": (
                    int(global_ms)
                    if global_ms is not None
                    else (int(round(seconds * 1000)) if seconds is not None else None)
                ),
                "camera_id": camera,
                "sampling_policy_version": sampling_policy,
                "model_revision": model_revision,
                "visible_person_count": observation.visible_student_count,
                "visible_student_count": observation.visible_student_count,
                "student_behaviors": {
                    "focused": observation.focused,
                    "head_down_reading_or_writing": observation.head_down_reading_or_writing,
                    "hand_raised": observation.hand_raised,
                    "discussion": observation.discussion,
                    "distracted": observation.distracted,
                },
                "teacher_behaviors": {
                    "teaching": teacher.teaching,
                    "blackboard_writing": teacher.blackboard_writing,
                    "patrolling": teacher.patrolling,
                    "questioning": teacher.questioning,
                    "organizing_discussion": teacher.organizing_discussion,
                    "guiding_students": teacher.guiding_students,
                    "using_slides": teacher.using_slides,
                },
                "classroom_stage": lesson_time,
                "evidence": list(observation.evidence),
                "limitations": list(observation.limitations)
                + ([note] if (note := _unsupported_focus_note(observation)) else []),
                "confidence": observation.confidence,
            }
        )
    payload: dict[str, Any] = {
        "analysisMode": mode,
        "courseInfo": {
            "courseName": course_name,
            "className": "未提供",
            "chapter": "未提供",
            "lessonTime": lesson_time,
            "studentCount": max(
                (obs.visible_student_count or 0 for obs, _ in observations), default=0
            ),
        },
        "observationGoal": PERCEPTION_INSTRUCTION,
        "sourceFiles": [
            {"name": asset_name, "type": "image" if mode == "image" else "video"}
        ],
        "frames": frames,
    }
    if regions:
        payload["regionHeatmap"] = {
            region.region_id: {
                "visibility": region.visibility,
                "focus": region.focus,
                "interaction": region.interaction,
            }
            for region in regions
        }
    return payload


class RuntimeWorker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        storage: ObjectStorageService | None = None,
        vision_model: VisionModel | None = None,
        asr_model: AsrModel | None = None,
        ocr_model: OcrModel | None = None,
        *,
        vision_model_resolver: Callable[[UUID], VisionModel | None] | None = None,
        max_attempts: int = 1,
        retry_base_delay_seconds: float = 2.0,
        retry_max_delay_seconds: float = 30.0,
        tool_retries: int = 2,
        model_retries: int = 1,
    ) -> None:
        self._sessions = session_factory
        self._events = JobEventService(session_factory)
        self._storage = storage
        # 感知链路要读图并调用模型；未装配时 image/video 只能跑编排、不产出证据。
        self._vision = vision_model
        # 每个工作区可以选不同的视觉模型，因此「用哪个模型」要在拿到
        # workspace_id 之后才能定。注入 resolver 时优先用它；未注入则沿用
        # 固定的 ``vision_model``——保持既有调用方与新调用方都能工作。
        self._vision_resolver = vision_model_resolver
        # 语音链路同理：未装配 ASR 时只产出画面证据，不伪造转写结果。
        self._asr = asr_model
        # 画面文字识别（纯本地 onnx）；未装配时跳过，不写空证据。
        self._ocr = ocr_model
        # —— 重试策略 ——
        # max_attempts == 1 即关闭自动重试（默认关闭，由 create_app 按配置打开）。
        self._max_attempts = max(1, int(max_attempts))
        self._retry_base_delay = max(0.0, float(retry_base_delay_seconds))
        self._retry_max_delay = max(0.0, float(retry_max_delay_seconds))
        self._tool_retries = max(0, int(tool_retries))
        self._model_retries = max(0, int(model_retries))
        #: 排下一次尝试的回调，签名 ``(run_id, delay_seconds) -> None``。
        #: 由应用层注入（它持有任务队列）。未注入时不做自动重试——没有队列就
        #: 没有东西能把新尝试跑起来，此时把任务留在 QUEUED 只会让它永远卡住。
        self._retry_scheduler: Callable[[UUID, float], None] | None = None

    def set_retry_scheduler(
        self, scheduler: Callable[[UUID, float], None] | None
    ) -> None:
        """注入「排下一次尝试」的回调（应用层在队列构造完成后调用）。"""

        self._retry_scheduler = scheduler

    def run(self, run_id: UUID | str) -> dict[str, Any]:
        run_uuid = UUID(str(run_id))
        claimed = self._claim(run_uuid)
        if claimed is None:
            return {"run_id": str(run_uuid), "status": "SKIPPED"}
        job_id, mode, goal, request, created_at = claimed
        workspace_id = self._workspace_of(job_id)
        timeline = StageTimeline()
        queue_wait_ms = _elapsed_ms_since(created_at)
        if queue_wait_ms is not None:
            timeline.record("queue_wait_ms", queue_wait_ms)
        self._events.append(
            job_id=job_id,
            run_id=run_uuid,
            event_type="agent.run.started",
            stage="initialize",
            progress=5,
            message="Agent run started",
        )
        set_worker_active(1.0)
        try:
            with bind(
                request_id=str(run_uuid),
                workspace_id=str(workspace_id) if workspace_id is not None else None,
                job_id=str(job_id),
                run_id=str(run_uuid),
            ), _tracer.span(
                "worker.run",
                "worker",
                attributes={"run_id": str(run_uuid), "mode": mode},
            ):
                emit_event("agent.run.started", job_id=str(job_id), mode=mode)
                metrics_registry().increment(
                    "evidenceclass_agent_runs_total",
                    labels={"outcome": "started"},
                    help="Agent runs grouped by terminal or started outcome",
                )
                try:
                    state = self._initial_state(run_uuid, job_id, mode, goal)
                    # 观察**先于**编排图：图拿不到 payload 时，compute_metrics 只会
                    # 记一句 "metrics not computed"，节点等于空转（P0-2）。
                    # 观察涉及对象存储与模型凭据，只能留在 worker；算指标与过校验门
                    # 属于图。这条分界线就是这次改动的全部意义。
                    bundle = self._bundle_for(job_id, run_uuid, mode)
                    if bundle is not None:
                        # 存快照：人工复核通过后续跑直接读它，不再调模型。
                        self._save_snapshot(run_uuid, bundle)
                    context = self._context(job_id, request)
                    if bundle is not None:
                        context.update(self._graph_context_for(bundle))
                    graph = AgentGraph(checkpoints=SqlCheckpointStore(self._sessions))
                    result = timeline.measure(
                        "agent_overhead_ms",
                        graph.run,
                        state,
                        context=context,
                        on_node=self._node_event_callback(job_id, run_uuid),
                    )
                    self._record_trace(job_id, run_uuid, result)
                    self._emit_graph_spans(run_uuid, result, timeline)
                    self._record_media_metrics(run_uuid, request, timeline)
                    if result.final_status == "SUCCEEDED":
                        timeline.measure(
                            "artifact_ms",
                            self._publish_result,
                            job_id,
                            run_uuid,
                            mode,
                            bundle,
                            # 指标与校验门都取图的结果：发布阶段不再自己算一遍。
                            context.get("analysis_result"),
                            result.gate,
                        )
                    return self._finish(run_uuid, result, timeline=timeline)
                except Exception as exc:  # noqa: BLE001 - worker must persist a stable failure
                    return self._fail_from_exception(
                        run_uuid, exc, stage="agent_graph", timeline=timeline
                    )
        finally:
            set_worker_active(-1.0)

    def resume(self, run_id: UUID | str, decision: str) -> dict[str, Any]:
        """Continue from the latest successful checkpoint after human review."""

        run_uuid = UUID(str(run_id))
        with self._sessions() as session:
            run = session.get(AgentRun, run_uuid)
            if run is None:
                return {"run_id": str(run_uuid), "status": "MISSING"}
            job = session.get(AnalysisJob, run.job_id)
            if job is None:
                return {"run_id": str(run_uuid), "status": "MISSING_JOB"}
            if run.status != "EXECUTING" or job.status != "RUNNING":
                return {"run_id": str(run_uuid), "status": "SKIPPED"}
            job_id = job.id
            workspace_id = job.workspace_id
            job_mode = job.mode
        timeline = StageTimeline()
        self._events.append(
            job_id=job_id,
            run_id=run_uuid,
            event_type="agent.run.resumed",
            stage="human_review",
            progress=82,
            message="Agent run resumed after human review",
            payload={"decision": decision},
        )
        with bind(
            request_id=str(run_uuid),
            workspace_id=str(workspace_id),
            job_id=str(job_id),
            run_id=str(run_uuid),
        ):
            emit_event("agent.run.resumed", job_id=str(job_id), decision=decision)
            try:
                checkpoints = SqlCheckpointStore(self._sessions)
                state = checkpoints.restore(str(run_uuid))
                graph = AgentGraph(checkpoints=checkpoints)
                result = timeline.measure(
                    "agent_overhead_ms",
                    graph.run,
                    state,
                    # ``resume_node`` is deliberately not passed: the graph reads the
                    # continuation target from the checkpoint it just restored.  A
                    # caller-supplied constant used to override that and could restart
                    # the run at the wrong node.  The budget tracker is created inside
                    # the graph and shared with every tool call, so it is not injected
                    # here either.
                    context={"review_decision": decision},
                    resume=True,
                )
                self._record_trace(job_id, run_uuid, result)
                # Resume used to stop at _finish, so an approved review produced a
                # SUCCEEDED run with no artifacts at all.  Publication has to happen
                # on this path too, or "approved" would mean "nothing written".
                if result.final_status == "SUCCEEDED":
                    # 复用首次运行的观察快照：不再调模型，发布的内容与复核的内容
                    # 保持一致。老运行没有快照时 bundle 为 None，发布那边会退回
                    # 重新观察——那是已知的降级路径，会记一条事件。
                    bundle = self._load_snapshot(run_uuid)
                    if bundle is None and job_mode in {"image", "video", "structured"}:
                        self._events.append(
                            job_id=job_id,
                            run_id=run_uuid,
                            event_type="job.snapshot.missing",
                            stage="human_review",
                            progress=85,
                            message=(
                                "本次运行没有输入快照，续跑将重新读取素材；"
                                "若使用付费模型会产生二次费用"
                            ),
                            payload={"mode": job_mode},
                        )
                    timeline.measure(
                        "artifact_ms",
                        self._publish_result,
                        job_id,
                        run_uuid,
                        job_mode,
                        bundle,
                    )
                return self._finish(run_uuid, result, timeline=timeline)
            except Exception as exc:  # noqa: BLE001 - persist a stable worker failure
                return self._fail_from_exception(
                    run_uuid, exc, stage="resume", timeline=timeline
                )

    def _workspace_of(self, job_id: UUID) -> UUID | None:
        with self._sessions() as session:
            job = session.get(AnalysisJob, job_id)
            return job.workspace_id if job is not None else None

    def _publish_result(
        self,
        job_id: UUID,
        run_id: UUID,
        mode: str,
        bundle: _PerceptionBundle | None = None,
        analysis_result: dict[str, Any] | None = None,
        gate: GateSummary | None = None,
    ) -> None:
        """Publish evidence and report artifacts for a finished run.

        三种模式共用一条发布路径：差别只在「输入从哪来」（`_bundle_for`），
        而不是各写一套写产物与写证据行的代码——那正是双轨的来源。
        """

        self._publish_perception_result(job_id, run_id, mode, bundle, analysis_result, gate)

    def _publish_speech_evidence(
        self,
        *,
        job_id: UUID,
        run_id: UUID,
        workspace_id: UUID,
        asset_id: UUID,
        raw: bytes,
        asset_mime: str,
    ) -> int:
        """把素材里的语音转成证据。

        链路：抽出 16k 单声道音轨（ffmpeg）→ 能量 VAD 分段 → ASR 转写 → 逐段写证据。
        未装配 ASR、素材没有音轨、或 VAD 判定为静音时返回 0——
        宁可少一条证据，也不伪造转写结果。
        """

        if self._asr is None:
            return 0

        self._assert_egress_allowed(
            workspace_id=workspace_id, detail="课堂语音转写", model=self._asr
        )

        suffix = "." + (asset_mime.split("/", 1)[-1].split(";", 1)[0] or "mp4")
        with tempfile.TemporaryDirectory(prefix="ecclass-asr-") as workspace:
            source = Path(workspace) / f"source{suffix}"
            source.write_bytes(raw)

            probe = SafeMediaProbe().inspect(source)
            if not probe.audio_streams:
                return 0

            extracted = AudioExtractor(output_root=Path(workspace) / "audio").extract(
                source, probe=probe, asset_id=str(asset_id)
            )
            if extracted is None:
                return 0

            chunks = EnergyVadChunker(output_root=Path(workspace) / "chunks").chunk(extracted)
            if not chunks:
                return 0

            document = AsrPipeline(self._asr).transcribe(chunks, language="zh")

        segments = [segment for segment in document.segments if segment.text.strip()]
        if not segments:
            return 0

        written = 0
        with self._sessions() as session, session.begin():
            existing = set(
                session.scalars(
                    select(EvidenceItem.evidence_id).where(EvidenceItem.job_id == job_id)
                ).all()
            )
            for index, segment in enumerate(segments, start=1):
                evidence_id = f"ASR-{index:03d}"
                if evidence_id in existing:
                    continue
                session.add(
                    EvidenceItem(
                        job_id=job_id,
                        evidence_id=evidence_id,
                        # 时间范围让人能回到原音轨核对，而不是只看一句话。
                        source_ref=(
                            f"语音 {segment.start_ms / 1000:.1f}s–{segment.end_ms / 1000:.1f}s"
                        ),
                        fact=segment.text.strip(),
                        limitations=["仅依据语音内容转写；不含说话人身份与情绪判断"],
                        source_type="asr_transcript",
                        timestamp_start_sec=segment.start_ms / 1000,
                        timestamp_end_sec=segment.end_ms / 1000,
                        schema_version="transcript.v1",
                    )
                )
                written += 1

        if written:
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="job.speech.transcribed",
                stage="observe_speech",
                progress=55,
                message=f"语音转写完成，新增 {written} 条语音证据",
                payload={"segment_count": written, "language": document.language},
            )
        return written

    def _assert_egress_allowed(
        self, *, workspace_id: UUID, detail: str, model: Any = None
    ) -> None:
        """按**生效的**出境策略校验这次模型调用是否允许外发。

        ``resolve_egress_policy`` 给的是三层解析后的结果（工作区显式配置 >
        部署默认环境变量 > local_only），因此这里与适配器内部那道兜底读到的
        是同一个值——两层不会各按各的策略判断。

        适配器内部那道兜底仍然保留：它负责挡住绕过 worker 的调用方。
        本地模型直接返回，不产生额外开销。

        ``model`` 省略时按视觉链路处理；语音链路会显式传入 ASR 模型。
        """

        # 视觉模型现在按工作区解析，因此预检也必须用解析后的那一个：
        # 用 ``self._vision``（celery 模式下是 None、inline 模式下是启动时的旧值）
        # 会得到一个与实际调用对象不符的判断。
        target = self._vision_for(workspace_id) if model is None else model
        # 明确声明自己跑在回环地址上的模型（例如本机 FunASR）不产生数据出境。
        if getattr(target, "is_local_endpoint", False):
            return
        provider = str(getattr(target, "provider", "unknown"))
        if not is_external_provider(provider):
            return
        with self._sessions() as session:
            policy = resolve_egress_policy(session, workspace_id)
        guard_external_call(MEDIA_CHANNEL, policy=policy, provider=provider, detail=detail)

    @staticmethod
    def _sample_frames(
        *, raw: bytes, asset_mime: str, asset_id: UUID
    ) -> tuple[list[Any], _InMemoryFrameSink, int]:
        """抽出可复用的视频帧。

        返回 ``(帧列表, 帧数据 sink, 主帧索引)``；图片素材返回空列表。
        视觉观察与 OCR 共用同一批帧，避免为同一段视频解码两次。

        帧数按视频时长自适应（见 _adaptive_frame_count），并把实际策略
        写进日志——采样密度是证据可信度的一部分，论文与复核都要能查。
        """

        if not asset_mime.startswith("video/"):
            return [], _InMemoryFrameSink(), 0

        suffix = "." + (asset_mime.split("/", 1)[-1].split(";", 1)[0] or "mp4")
        with tempfile.TemporaryDirectory(prefix="ecclass-frames-") as workspace:
            source = Path(workspace) / f"source{suffix}"
            source.write_bytes(raw)

            probe = SafeMediaProbe().inspect(source)
            sample_count = _adaptive_frame_count(probe.duration_ms / 1000.0)
            emit_event(
                "video.frames.sampled",
                fields={
                    "duration_seconds": round(probe.duration_ms / 1000.0, 1),
                    "frame_count": sample_count,
                    "policy": "uniform",
                },
            )
            sink = _InMemoryFrameSink()
            sampler = ReproducibleFrameSampler(sink=sink)
            frames = sampler.sample(
                source,
                probe=probe,
                asset_id=str(asset_id),
                camera_id="source",
                policy=SamplingPolicy(mode="uniform", sample_count=sample_count),
            )
            if not frames:
                raise ValueError("视频没有抽到任何可观察的帧")
            # 主帧取中间一帧： OCR 与结构化输入需要一个代表帧，中点最不易误导。
            return list(frames), sink, len(frames) // 2

    @staticmethod
    def _source_frames(
        *, raw: bytes, asset_mime: str, asset_id: UUID
    ) -> tuple[list[str], int]:
        """把上传素材变成视觉模型能接受的图片引用。

        视觉模型只接受图片（http(s) URL、本地路径或 base64）。图片直接转 data
        URI；**视频必须先抽帧**——把 ``data:video/mp4;base64,...`` 交给
        transformers 的图片处理器会被直接拒绝，任务会带着一个看不出原因的
        ``ValueError`` 失败。

        返回 ``(图片引用列表, 用于代表本次观察的时间戳毫秒)``。
        抽帧复用 packages/media_pipeline 的采样器；ffmpeg 缺失时会抛出带有
        修复指引的 ``MediaToolUnavailableError``。
        """

        if not asset_mime.startswith("video/"):
            return [_data_uri(asset_mime, raw)], 0

        frames, sink, primary_index = RuntimeWorker._sample_frames(
            raw=raw, asset_mime=asset_mime, asset_id=asset_id
        )
        refs = [_data_uri("image/png", sink.frames[frame.object_ref]) for frame in frames]
        return refs, frames[primary_index].local_timestamp_ms

    def _publish_text_evidence(
        self,
        *,
        job_id: UUID,
        run_id: UUID,
        frames: list[Any],
        sink: _InMemoryFrameSink,
    ) -> int:
        """对抽出的帧做 OCR，把画面里的文字（板书、投影）变成证据。

        OCR 是纯本地的 onnx 推理，不产生数据出境。识别不到文字时返回 0，
        不写入空证据。
        """

        if not frames or self._ocr is None:
            return 0

        # OCR 适配器按**文件路径**解析图片（不认内存里的 key），
        # 因此先把帧写成 PNG，再让管线识别；临时目录用完即删。
        with tempfile.TemporaryDirectory(prefix="ecclass-ocr-") as workspace:
            root = Path(workspace)
            on_disk = []
            for index, frame in enumerate(frames):
                target = root / f"frame-{index:03d}.png"
                target.write_bytes(sink.frames[frame.object_ref])
                on_disk.append(frame.model_copy(update={"object_ref": str(target)}))

            pipeline = OcrPipeline(
                self._ocr,
                confidence_threshold=OCR_CONFIDENCE_THRESHOLD,
                threshold_selection_note=OCR_THRESHOLD_NOTE,
            )
            batch = pipeline.recognize(on_disk)
            # OcrEvidenceItem 用 raw_text 承载识别原文；filtered_text 只有在
            # 达到置信度阈值时才有值，因此这里按 raw_text 判断是否有内容。
            # 同一段板书会在多帧里反复出现，按文字去重，避免证据被同一句话刷屏。
            seen_text: set[str] = set()
            items = []
            for item in batch.items:
                text = item.raw_text.strip()
                if not text or text in seen_text:
                    continue
                seen_text.add(text)
                items.append(item)

        if not items:
            return 0

        written = 0
        with self._sessions() as session, session.begin():
            existing = set(
                session.scalars(
                    select(EvidenceItem.evidence_id).where(EvidenceItem.job_id == job_id)
                ).all()
            )
            for index, item in enumerate(items, start=1):
                evidence_id = f"OCR-{index:03d}"
                if evidence_id in existing:
                    continue
                seconds = item.global_timestamp_ms / 1000
                session.add(
                    EvidenceItem(
                        job_id=job_id,
                        evidence_id=evidence_id,
                        source_ref=f"画面文字 · {seconds:.1f}s",
                        fact=item.raw_text.strip(),
                        limitations=["仅识别画面中的可见文字；不解释含义、不做身份归属"],
                        source_type="ocr_text",
                        confidence=float(item.confidence),
                        timestamp_start_sec=seconds,
                        timestamp_end_sec=seconds,
                        schema_version="ocr-frame-text.v1",
                    )
                )
                written += 1

        if written:
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="job.frames.recognized",
                stage="recognize_text",
                progress=58,
                message=f"画面文字识别完成，新增 {written} 条文字证据",
                payload={"item_count": written, "frame_count": len(frames)},
            )
        return written

    def _run_optional_stage(
        self,
        *,
        job_id: UUID,
        run_id: UUID | None,
        event_type: str,
        stage: str,
        progress: int,
        label: str,
        action: Callable[[], Any],
    ) -> None:
        """执行可选的增强步骤（语音转写、画面文字识别）。

        这两步失败不该让整段素材白跑：ASR 服务可能还在加载（返回 503）、
        OCR 依赖可能缺失。失败时记录一条事件后继续。

        唯一的例外是**出境策略被违反**——那是硬约束，必须照常抛出，
        不能被降级成「跳过」。
        """

        try:
            action()
        except EgressDenied:
            raise
        except Exception as exc:  # noqa: BLE001
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type=event_type,
                stage=stage,
                progress=progress,
                message=f"{label}跳过（{type(exc).__name__}），本次不产出该项证据",
                payload={"reason": str(exc)[:200]},
            )

    def _vision_for(self, workspace_id: UUID) -> VisionModel | None:
        """该工作区本次运行应当使用的视觉模型。

        解析失败（例如目录里没有所选模型）时返回 ``None`` 而不是抛异常：
        感知链路本来就有「没有模型就不产证据」的既有语义，让这里失败得更晚
        只会把问题伪装成「模型输出不可用」，反而更难排查。
        """

        if self._vision_resolver is not None:
            return self._vision_resolver(workspace_id)
        return self._vision

    def _collect_perception(
        self, job_id: UUID, run_id: UUID, mode: str
    ) -> _PerceptionBundle | None:
        """观察素材并构造引擎负载。**不跑引擎、不写任何产物。**

        这一步与发布拆开，是为了让生产链路能在跑编排图之前先拿到真实上下文：
        否则图只能收到空 context，节点全部走「没有输入」分支，等于空转（P0-2）。

        返回 ``None`` 表示这条链路没有可用的对象存储或视觉模型——调用方必须保持
        「什么都不发布」，而不是拿空观察去凑一份报告。
        """

        if self._storage is None:
            return None
        with self._sessions() as session:
            job = session.get(AnalysisJob, job_id)
            asset = session.scalar(
                select(MediaAsset)
                .where(MediaAsset.job_id == job_id, MediaAsset.role == "source")
                .order_by(MediaAsset.created_at.asc())
                .limit(1)
            )
            if job is None or asset is None:
                raise EngineInputError(f"{mode} analysis requires one uploaded source asset")
            workspace_id = job.workspace_id
            asset_id = asset.id
            asset_mime = asset.mime
            # 建任务时前端把标题放在 metadata.title，goal 是兜底。
            request_json = job.request_json if isinstance(job.request_json, dict) else {}
            request_meta = request_json.get("metadata")
            request_meta = request_meta if isinstance(request_meta, dict) else {}
            course_name = str(
                request_meta.get("title") or request_json.get("goal") or "课堂分析"
            )

        vision_model = self._vision_for(workspace_id)
        if vision_model is None:
            return None

        # 该工作区的出境策略只读一次，供上面的预检与下面的适配器作用域共用。
        with self._sessions() as session:
            workspace_egress_policy = resolve_egress_policy(session, workspace_id)
        self._assert_egress_allowed(
            workspace_id=workspace_id, detail="课堂影像观察", model=vision_model
        )

        raw = self._storage.read_asset(workspace_id=workspace_id, asset_id=asset_id)
        # 先处理语音：视频的音轨里的教师讲授往往比单帧画面更直接。
        # 图片没有音轨，这一步会在内部自动跳过并返回 0。
        #
        # 语音是**增强项**：ASR 服务没起来（例如模型还在加载、返回 503）时必须
        # 跳过它继续分析，而不是让整段素材白跑。唯一例外是出境策略被违反——
        # 那是硬约束，必须直接抛出。
        self._run_optional_stage(
            job_id=job_id,
            run_id=run_id,
            event_type="job.speech.skipped",
            stage="observe_speech",
            progress=52,
            label="语音转写",
            action=lambda: self._publish_speech_evidence(
                job_id=job_id,
                run_id=run_id,
                workspace_id=workspace_id,
                asset_id=asset_id,
                raw=raw,
                asset_mime=asset_mime,
            ),
        )
        # 抽帧一次，视觉观察与 OCR 共用，避免同一段视频解码两遍。
        video_frames, frame_sink, _primary_index = self._sample_frames(
            raw=raw, asset_mime=asset_mime, asset_id=asset_id
        )
        if video_frames:
            frame_refs = [
                _data_uri("image/png", frame_sink.frames[frame.object_ref])
                for frame in video_frames
            ]
            # 帧列表与时间点列表一一对应，观察阶段据此给每条证据定位。
            frame_seconds_list = [
                frame.local_timestamp_ms / 1000.0 for frame in video_frames
            ]
        else:
            frame_refs = [_data_uri(asset_mime, raw)]
            frame_seconds_list = [0.0]

        # 画面文字（板书、投影）先落地为证据，再交给视觉模型做行为观察。
        # 与语音同理：OCR 也是增强项，失败时跳过而不是中断整个分析。
        self._run_optional_stage(
            job_id=job_id,
            run_id=run_id,
            event_type="job.text.skipped",
            stage="recognize_text",
            progress=58,
            label="画面文字识别",
            action=lambda: self._publish_text_evidence(
                job_id=job_id, run_id=run_id, frames=video_frames, sink=frame_sink
            ),
        )

        started = perf_counter()
        # 每一帧独立观察，并记住它自己的时间点——证据的可定位性全靠这里。
        # 帧与观察一一对应；某帧失败只丢那一帧，不让整段素材白跑。
        observed: list[tuple[Any, float]] = []  # (StructuredVisionOutput, seconds)
        model_name = "unknown"
        skipped_frames = 0
        # 每一次真实模型请求的台账（成功与失败都记），循环结束后一次性落库。
        invocations: list[InvocationRecord] = []
        # 记下每一帧的真实失败原因。上层日志会把异常脱敏成类名，
        # 排查时等于没有信息——而「模型输出不可用」与「模型根本没跑起来」
        # 是完全不同的两件事，必须能分辨。
        frame_failures: list[str] = []
        # 把工作区策略带进适配器内部的兜底校验。
        #
        # 上面 `_assert_egress_allowed` 已经按工作区策略放行过一次，但适配器内部
        # 还有一道基于**环境变量**的兜底。两者不一致时会出现「工作区明明允许，
        # 调用却被兜底拦下」——表现为一次莫名其妙的 EGRESS_DENIED。这里把同一份
        # 策略带进作用域，让两层用同一个判断依据。
        until_retry = list(zip(frame_refs, frame_seconds_list, strict=True))
        attempt = 0
        with egress_policy_scope(workspace_egress_policy):
            # 观测者的帧级循环：失败帧重试一次。
            #
            # 小模型偶发输出非 JSON 很常见，直接丢帧会让证据数凭运气；
            # 但「所有帧都失败」属系统性问题，重试只会白烧一次调用——是否重试
            # 由 `frame_retry_policy` 统一判断，脚本与生产用同一份标准。
            while until_retry and attempt < 2:
                attempt += 1
                retry_next: list[tuple[Any, float]] = []
                for frame_ref, frame_seconds in until_retry:
                    # 逐次计时：适配器返回的 latency_ms 只覆盖 HTTP 往返，
                    # 而重试时真正影响体验的是「这一帧从我发出到拿到结果」。
                    frame_started = perf_counter()
                    try:
                        result = vision_model.observe(
                            VisionRequest(
                                image_refs=[frame_ref],
                                instruction=PERCEPTION_INSTRUCTION,
                                context=InvocationContext(
                                    prompt_version=PROMPT_VERSION,
                                    config_version="worker.v0.2",
                                    timeout_seconds=180.0,
                                    max_output_tokens=1024,
                                ),
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        # 单帧失败不该让整段素材白跑：记下原因，进下一轮重试。
                        frame_failures.append(
                            f"第{attempt}次 {type(exc).__name__}: {exc}"
                        )
                        # 失败的调用同样要落账：没有这条记录，
                        # 「为什么这一帧没证据」就只剩一行日志，任务结束后无从复查。
                        invocations.append(
                            InvocationRecord(
                                provider="unknown",
                                model="unknown",
                                capability="vision",
                                status="FAILED",
                                latency_ms=int((perf_counter() - frame_started) * 1000),
                                error_code=type(exc).__name__,
                                attempt=attempt,
                            )
                        )
                        retry_next.append((frame_ref, frame_seconds))
                        continue
                    record_model_call(result.metadata.provider, result.metadata.model)
                    model_name = result.metadata.model
                    usage = result.metadata.usage
                    invocations.append(
                        InvocationRecord(
                            provider=result.metadata.provider,
                            model=result.metadata.model,
                            capability="vision",
                            status="SUCCEEDED",
                            latency_ms=int(result.metadata.latency_ms)
                            or int((perf_counter() - frame_started) * 1000),
                            input_tokens=usage.input_tokens,
                            output_tokens=usage.output_tokens,
                            # 免费档是已知的 0；付费档不掌握实时价格 → None（未知）。
                            cost=usage.cost_usd,
                            cost_known=usage.cost_usd is not None,
                            prompt_version=result.metadata.prompt_version,
                            config_version=result.metadata.config_version,
                            attempt=attempt,
                        )
                    )
                    observed.append((result.parsed, frame_seconds))

                should_retry, retry_reason = frame_retry_policy(
                    len(retry_next), len(until_retry)
                )
                if not should_retry:
                    skipped_frames = len(retry_next)
                    if retry_next:
                        frame_failures.append(f"不再重试：{retry_reason}")
                    break
                until_retry = retry_next

        # 记账放在抛错之前：整段素材全失败时，「调了几次、每次为什么失败」
        # 恰恰是最需要留下的信息，不能随异常一起丢掉。
        if invocations:
            try_write_invocations(self._sessions, job_id=job_id, records=invocations)

        if not observed:
            detail = "；".join(frame_failures[:3]) or "未记录到具体原因"
            raise ValueError(
                f"{len(frame_refs)} 帧的视觉观察全部失败，无法产出画面证据（{detail}）"
            )
        if skipped_frames:
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="job.frames.skipped",
                stage="observe_media",
                progress=50,
                message=f"{skipped_frames} 帧观察失败已跳过，使用其余 {len(observed)} 帧",
                payload={
                    "skipped": skipped_frames,
                    "used": len(observed),
                    "reasons": frame_failures[:3],
                },
            )

        # 每帧的观察都落库：时间轴上任何一点都可回溯当时看到了什么。
        # 旧行为只落「看得最全」的一帧，其余帧的观察直接丢弃——证据于是
        # 无法与视频位置对应。
        with self._sessions() as session, session.begin():
            for parsed, frame_seconds in observed:
                session.add(
                    Observation(
                        job_id=job_id,
                        asset_id=asset_id,
                        timestamp_ms=int(frame_seconds * 1000),
                        payload_json=parsed.observation.model_dump(mode="json"),
                        schema_version="classroom-observation.v1",
                    )
                )

        regions = [region for parsed, _ in observed for region in parsed.regions]
        asset_ref = f"{job_id}.{asset_mime.split('/')[-1]}"
        payload = _perception_payload(
            mode=mode,
            course_name=course_name,
            asset_name=asset_ref,
            observations=[(parsed.observation, seconds) for parsed, seconds in observed],
            regions=regions,
        )
        return _PerceptionBundle(
            workspace_id=workspace_id,
            payload=payload,
            # 模型写下的原话。校验门要检查的是这段文字，而不是引擎算出的数字。
            report_text=compose_report_text(parsed.observation for parsed, _ in observed),
            observed_count=len(observed),
            model_name=model_name,
            started_at=started,
            asset_ref=asset_ref,
        )

    def _collect_structured(self, job_id: UUID) -> _PerceptionBundle | None:
        """structured 模式的"观察"：素材本身就是一份 JSON 负载，直接读出来。

        与感知模式共用同一个 bundle 类型，后面就能走同一条计算与发布路径。
        这里不需要视觉模型，也不需要校验门——没有模型写的文字可以校验。
        """

        if self._storage is None:
            return None
        with self._sessions() as session:
            job = session.get(AnalysisJob, job_id)
            asset = session.scalar(
                select(MediaAsset)
                .where(MediaAsset.job_id == job_id, MediaAsset.role == "source")
                .order_by(MediaAsset.created_at.asc())
                .limit(1)
            )
            if job is None or asset is None:
                raise EngineInputError("structured analysis requires one uploaded source asset")
            workspace_id = job.workspace_id
            asset_id = asset.id
            asset_mime = asset.mime

        raw = self._storage.read_asset(workspace_id=workspace_id, asset_id=asset_id)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("structured analysis input must be a JSON object")
        return _PerceptionBundle(
            workspace_id=workspace_id,
            payload=payload,
            report_text="",
            observed_count=0,
            model_name="structured-input",
            started_at=perf_counter(),
            asset_ref=f"{job_id}.{(asset_mime or 'application/json').split('/')[-1]}",
        )

    def _bundle_for(
        self, job_id: UUID, run_id: UUID, mode: str
    ) -> _PerceptionBundle | None:
        """按模式取本次运行的输入。没有输入就是 None，调用方据此不发布。"""

        if mode in {"image", "video"}:
            return self._collect_perception(job_id, run_id, mode)
        if mode == "structured":
            return self._collect_structured(job_id)
        return None

    def _save_snapshot(self, run_id: UUID, bundle: _PerceptionBundle) -> None:
        """把本次运行的输入落库，供续跑复用。

        存库而不是存对象存储：续跑发生在新进程里，本地模式的对象存储是内存实现，
        重启就没了；而这一列跟着数据库一起活下来。
        """

        with self._sessions() as session, session.begin():
            run = session.get(AgentRun, run_id)
            if run is not None:
                run.input_snapshot_json = bundle.to_snapshot()

    def _load_snapshot(self, run_id: UUID) -> _PerceptionBundle | None:
        with self._sessions() as session:
            run = session.get(AgentRun, run_id)
            snapshot = run.input_snapshot_json if run is not None else None
        return _PerceptionBundle.from_snapshot(snapshot)

    def _publish_perception_result(
        self,
        job_id: UUID,
        run_id: UUID,
        mode: str,
        bundle: _PerceptionBundle | None = None,
        analysis_result: dict[str, Any] | None = None,
        gate: GateSummary | None = None,
    ) -> None:
        """把本次运行的输入发布成证据与报告（感知与 structured 共用）。

        指标与校验门都由图产出：``analysis_result`` 来自 ``compute_metrics``，
        ``gate`` 来自 ``verify_claims``。这里只做渲染与落库。

        只有两类情况才回退到本地计算：续跑等没有图结果的路径，
        以及续跑时找不到输入快照的老运行——否则「两套逻辑并存」会再次出现。
        """

        bundle = bundle or self._bundle_for(job_id, run_id, mode)
        if bundle is None:
            return
        engine_result = _analysis_result_for(bundle, analysis_result)
        # 计算者自检：指标块必须在，且不把「缺失」写成 0。
        # 不通过只记事件、不改发布判定——能不能发由校验门决定，两件事不能混。
        metrics_ok, metrics_note = metrics_self_check(
            engine_result,
            [str(item["evidence_id"]) for item in engine_result.get("evidence", [])],
        )
        if not metrics_ok:
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="job.metrics.self_check_failed",
                stage="compute_metrics",
                progress=72,
                message=f"计算者自检未通过：{metrics_note}",
                payload={"note": metrics_note},
            )
        # structured 输入里没有模型写的结论，也就没有可校验的断言。
        checks_claims = mode in {"image", "video"}

        # 校验门。有图结论就直接用，没跑过才在这里补一次（续跑路径）。
        #
        # 只检查**模型写的文字**（每条证据的 evidence 语句）。引擎算出的数字与比率
        # 不是"结论"，是对证据的算术，再校验一遍等于检查计算器而不是检查模型。
        if not checks_claims:
            guard = _verdict_from_gate(None)
        elif analysis_result is not None:
            guard = _verdict_from_gate(gate)
        else:
            guard = guard_report(
                bundle.report_text,
                workspace_id=str(bundle.workspace_id),
                job_id=str(job_id),
                evidence_ids=[str(item["evidence_id"]) for item in engine_result["evidence"]],
                analysis_result=engine_result,
                mode=mode,
            )
        if guard.checked and not guard.publishable:
            # 先记录再抛出：产物一件都不写，但事件里留下被拦的类型，
            # 否则用户只看到「需要人工复核」却不知道为什么。
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="job.claims.blocked",
                stage="verify_claims",
                progress=95,
                message="报告未通过结论校验门，已阻止发布",
                payload={
                    "checked_claims": guard.checked_claims,
                    "issue_codes": list(guard.issue_codes),
                },
            )
            raise ReportBlocked(
                "本次报告未通过结论校验门，因此不予发布。"
                f"共检查 {guard.checked_claims} 条结论，"
                f"拦截类型：{'、'.join(guard.issue_codes)}。",
                issue_codes=guard.issue_codes,
            )
        if not guard.checked:
            # 模型没有写出任何可核查的断言。这不是「通过」，如实记成未校验。
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="job.claims.unchecked",
                stage="verify_claims",
                progress=95,
                message="模型未产出可核查的结论文本，校验门未运行",
                payload={"reason": "no_claims"},
            )

        contents = {
            "dashboard": ("text/html", render_html(engine_result).encode("utf-8")),
            "report": ("text/markdown", render_markdown(engine_result).encode("utf-8")),
            "evidence": ("text/csv", render_evidence_csv(engine_result).encode("utf-8")),
            "actions": ("text/csv", render_actions_csv(engine_result).encode("utf-8")),
            "analysis_result": (
                "application/json",
                render_json(engine_result).encode("utf-8"),
            ),
        }
        self._storage.publish_artifacts(
            workspace_id=bundle.workspace_id,
            job_id=job_id,
            version=f"run-{run_id}",
            contents=contents,
        )
        with self._sessions() as session, session.begin():
            existing = set(
                session.scalars(
                    select(EvidenceItem.evidence_id).where(EvidenceItem.job_id == job_id)
                ).all()
            )
            for item in engine_result["evidence"]:
                if item["evidence_id"] not in existing:
                    # 置信度缺失必须保持 None。写成 `or 0` 会把「模型没给」
                    # 变成「模型确信度为 0」——界面上显示「置信度 0%」，
                    # 那是替模型编了一个它从未表达过的判断。
                    raw_confidence = item.get("confidence")
                    session.add(
                        EvidenceItem(
                            job_id=job_id,
                            evidence_id=item["evidence_id"],
                            source_ref=item["source_ref"],
                            fact=item["fact"],
                            limitations=item.get("limitations", []),
                            source_type=str(item.get("source_type") or "observation"),
                            confidence=(
                                float(raw_confidence) if raw_confidence is not None else None
                            ),
                            timestamp_start_sec=item.get("timestamp_start_sec"),
                            timestamp_end_sec=item.get("timestamp_end_sec"),
                            # 溯源字段随证据一并落库，校验门与界面据此把结论
                            # 精确定位回某一帧，而不是只凭一句文本。
                            timestamp_ms=item.get("timestamp_ms"),
                            camera_id=item.get("camera_id"),
                            region_id=item.get("region_id"),
                            label=item.get("label"),
                            visible_person_count=item.get("visible_person_count"),
                            sampling_policy_version=item.get("sampling_policy_version"),
                            observation_policy_version=item.get("observation_policy_version"),
                            # 引擎不产 model_revision；本次运行用哪个模型观测是既定事实，
                            # 由 bundle 带下来。留空会让「这条证据是谁看出来的」永久失传，
                            # 换了基底模型之后也无法区分新旧数据。
                            model_revision=item.get("model_revision")
                            or _revision_or_none(bundle.model_name),
                            content_hash=item.get("content_hash"),
                            schema_version=str(item.get("schema_version") or "contracts.v0.1"),
                        )
                    )
        self._events.append(
            job_id=job_id,
            run_id=run_id,
            event_type="job.artifacts.published",
            stage="publish_report",
            progress=98,
            message=(
                "Vision observation published as evidence and report artifacts"
                if mode in {"image", "video"}
                else "Structured input published as evidence and report artifacts"
            ),
            payload={
                "artifact_kinds": sorted(contents),
                "evidence_count": len(engine_result["evidence"]),
                "observed_frames": bundle.observed_count,
                "timed_evidence_count": sum(
                    1
                    for item in engine_result["evidence"]
                    if item.get("timestamp_start_sec") is not None
                ),
                "model": bundle.model_name,
                "latency_ms": round((perf_counter() - bundle.started_at) * 1000.0, 1),
            },
        )

    def _claim(self, run_id: UUID) -> tuple[UUID, str, str, dict[str, Any], datetime | None] | None:
        with self._sessions() as session, session.begin():
            run = session.scalar(select(AgentRun).where(AgentRun.id == run_id))
            if run is None or run.active_slot != "active":
                return None
            job = session.get(AnalysisJob, run.job_id)
            if job is None or job.status == "CANCELLED":
                run.status = "ERRORED"
                run.active_slot = None
                if job is not None:
                    job.status = "CANCELLED"
                return None
            if run.status != "INITIALIZING" or job.status != "QUEUED":
                return None
            run.status = "INSPECTING"
            job.status = "RUNNING"
            job.progress = 5
            return (
                job.id,
                job.mode,
                str(job.request_json.get("goal", "analyze classroom evidence")),
                dict(job.request_json),
                run.created_at,
            )

    def _initial_state(self, run_id: UUID, job_id: UUID, mode: str, goal: str) -> AgentState:
        return AgentState(
            run_id=run_id,
            job_id=job_id,
            user_goal=goal,
            mode=mode,
            capabilities=CapabilitySnapshot(
                available_tools=["inspect_media", "observe_media", "verify_claims"],
                network_allowed=False,
                max_model_calls=8,
            ),
            retry_budget=RetryBudget(
                remaining_tool_retries=self._tool_retries,
                remaining_model_retries=self._model_retries,
            ),
        )

    def _context(self, job_id: UUID, request: dict[str, Any]) -> dict[str, Any]:
        with self._sessions() as session:
            assets = session.scalars(select(MediaAsset).where(MediaAsset.job_id == job_id)).all()
        has_audio = any(asset.mime.startswith("audio/") for asset in assets)
        has_audio = has_audio or any(
            asset.mime == "video/mp4" and request.get("has_audio", False) for asset in assets
        )
        return {
            "asset_valid": True,
            "has_audio": has_audio,
            "high_risk": bool(request.get("high_risk", False)),
            "validation_error": bool(request.get("validation_error", False)),
            "numeric_inconsistent": bool(request.get("numeric_inconsistent", False)),
            "persistent_verifier_failure": bool(request.get("persistent_verifier_failure", False)),
            "requested_identity": bool(request.get("requested_identity", False)),
            "requested_full_frame": bool(request.get("requested_full_frame", False)),
            "duration_seconds": int(request.get("duration_seconds", 0)),
            "rubric_available": bool(request.get("rubric_available", False)),
        }

    def _graph_context_for(self, bundle: _PerceptionBundle) -> dict[str, Any]:
        """把观察结果翻译成编排图的输入。

        只给图它真正需要的东西：引擎负载、模型原话、素材引用。像素不传——图不
        需要看图，它需要的是**已经结构化好的观测**，这也让图的输入可以逐字节复现。
        """

        return {
            "workspace_id": str(bundle.workspace_id),
            "structured_payload": bundle.payload,
            # 空字符串会让人以为「有草稿但没内容」；没有就明确传 None，
            # 校验门据此记 "not verified" 而不是拿空文本判通过。
            "draft_report": bundle.report_text.strip() or None,
            "asset_refs": [bundle.asset_ref],
        }

    def _node_event_callback(
        self, job_id: UUID, run_id: UUID
    ) -> Callable[[str, AgentState], None]:
        """节点开始执行时发一条事件，让界面能显示三个智能体各自在做什么。

        只发「开始」，不发「成功」：节点成功与否由终态事件（``job.succeeded`` /
        ``job.needs_review`` / ``job.failed``）说明。中间过程做预言，一旦预言错了，
        用户看到的进度就和真实执行对不上——而这套系统的价值恰恰在于两者一致。
        """

        def _on_node(node: str, _state: AgentState) -> None:
            role = _NODE_ROLE.get(node, "observer")
            label = _NODE_LABEL.get(node, node)
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="agent.node.started",
                stage=role,
                progress=_NODE_PROGRESS.get(node, 50),
                message=label,
                payload={"node": node, "role": role, "label": label},
            )

        return _on_node

    def _emit_graph_spans(
        self, run_id: UUID, state: AgentState, timeline: StageTimeline
    ) -> None:
        """Emit node/tool/model spans for every node the graph actually executed.

        The spans are real: their parent is the live ``worker.run`` span and the
        node list comes from ``state.completed_nodes``.  Per-operation timing is
        approximated from the stage timeline because ``packages.agent_runtime`` does
        not yet expose per-node span hooks (documented as a known boundary).
        """

        completed = list(state.completed_nodes)
        if not completed:
            return
        for node in completed:
            tool, model = _NODE_OPERATIONS.get(node, (None, None))
            attributes: dict[str, object] = {"run_id": str(run_id), "node": node}
            if tool is not None:
                attributes["tool"] = tool
            if model is not None:
                attributes["provider"], attributes["model"] = model
            with _tracer.span(node, "node", attributes=attributes):
                if tool is not None:
                    with _tracer.span(
                        f"tool.{tool}", "tool", attributes={"tool": tool, "run_id": str(run_id)}
                    ):
                        record_tool_call(tool, status="ok")
                    if node in _NODE_RETRY_TOOL:
                        record_tool_retry(_NODE_RETRY_TOOL[node])
                if model is not None:
                    provider, model_name = model
                    with _tracer.span(
                        f"model.{model_name}",
                        "model",
                        attributes={"provider": provider, "model": model_name,
                                     "run_id": str(run_id)},
                    ):
                        # Offline deterministic adapter makes no provider call, so token
                        # and cost counters stay at zero; the call is still recorded so a
                        # real gateway can increment them without further wiring.
                        record_model_call(provider, model_name)

    def _record_media_metrics(
        self, run_id: UUID, request: Mapping[str, object], timeline: StageTimeline
    ) -> None:
        """Record media realtime factor and peak memory from the stage timeline."""

        stages = timeline.stages()
        duration_seconds = int(request.get("duration_seconds", 0) or 0)
        processing_ms = sum(
            stages.get(stage, 0.0)
            for stage in ("frame_extract_ms", "asr_ms", "ocr_ms", "vlm_ms")
        )
        peak = timeline.with_memory().get("peak_memory_mb")
        media_kind = "video" if request.get("has_audio") else str(request.get("mode", "media"))
        record_media_processing(
            media_kind=media_kind,
            duration_seconds=duration_seconds,
            processing_ms=processing_ms,
            peak_memory_mb=peak,
        )

    def _record_review_metrics(self, run_id: UUID) -> None:
        """Set the review-backlog gauge and record time-to-review for one run."""

        with self._sessions() as session:
            pending = (
                session.scalar(
                    select(func.count())
                    .select_from(ReviewItem)
                    .where(ReviewItem.status == "PENDING")
                )
                or 0
            )
            set_review_backlog(int(pending))
            run_row = session.get(AgentRun, run_id)
            if run_row is not None:
                elapsed = _elapsed_ms_since(run_row.created_at)
                if elapsed is not None:
                    record_review_duration(elapsed)

    def _record_trace(self, job_id: UUID, run_id: UUID, state: AgentState) -> None:
        completed = state.completed_nodes
        total = max(1, len(completed))
        for index, node in enumerate(completed, start=1):
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="agent.step.completed",
                stage=node,
                progress=min(95, 5 + int(index / total * 90)),
                message=f"Completed {node}",
                payload={"trace_index": index},
            )

    def _finalize_observability(self, outcome: str, timeline: StageTimeline | None) -> None:
        """Publish run metrics and one structured completion event."""

        registry = metrics_registry()
        labels = {"outcome": outcome.lower()}
        registry.increment(
            "evidenceclass_agent_runs_total",
            labels=labels,
            help="Agent runs grouped by terminal or started outcome",
        )
        stages: dict[str, float] = {}
        if timeline is not None:
            stages = timeline.finalize()
            for name, value in stages.items():
                registry.observe(
                    f"evidenceclass_stage_{name.removesuffix('_ms')}_milliseconds",
                    value,
                    labels=labels,
                    help="Per-stage duration of one analysis run",
                )
            registry.observe(
                "evidenceclass_agent_run_milliseconds",
                stages.get("end_to_end_ms", 0.0),
                labels=labels,
                help="End-to-end wall time of one agent run",
            )
        emit_event("agent.run.completed", outcome=outcome, stages=sorted(stages))

    def _finish(
        self, run_id: UUID, state: AgentState, *, timeline: StageTimeline | None = None
    ) -> dict[str, Any]:
        review_job_id: UUID | None = None
        with self._sessions() as session, session.begin():
            run = session.get(AgentRun, run_id)
            if run is None:
                return {"run_id": str(run_id), "status": "MISSING"}
            job = session.get(AnalysisJob, run.job_id)
            if job is None:
                return {"run_id": str(run_id), "status": "MISSING_JOB"}
            if job.status == "CANCELLED":
                run.status = "ERRORED"
                run.active_slot = None
                self._events.append(
                    job_id=job.id,
                    run_id=run.id,
                    event_type="job.cancelled",
                    stage=state.current_node,
                    progress=job.progress,
                    message="Cancelled run ignored late completion",
                )
                return {"run_id": str(run.id), "status": "CANCELLED"}
            if state.final_status == "SUCCEEDED":
                run.status = "COMPLETED"
                job.status = "SUCCEEDED"
                job.progress = 100
                event_type = "job.succeeded"
            elif state.final_status == "NEEDS_REVIEW" or state.requires_review:
                run.status = "WAITING_HUMAN"
                job.status = "NEEDS_REVIEW"
                job.progress = 80
                review_job_id = job.id
                event_type = "job.needs_review"
            else:
                run.status = "ERRORED"
                run.active_slot = None
                terminal_verdict = spec_verdict(
                    state.final_status or "AGENT_RUN_FAILED",
                    reason="graph reached a terminal failure state",
                )
                run.failure_code = terminal_verdict.code
                run.failure_category = terminal_verdict.category
                run.failure_retryable = terminal_verdict.retryable
                run.failure_stage = state.current_node
                job.status = "FAILED"
                job.progress = 100
                job.error_code = terminal_verdict.code
                job.error_message = "Agent run ended without a publishable result"
                job.error_category = terminal_verdict.category
                job.error_retryable = terminal_verdict.retryable
                job.error_action = terminal_verdict.user_action
                job.error_hint = terminal_verdict.hint
                job.failed_stage = state.current_node
                event_type = "job.failed"
            run.active_slot = None
            result = {"run_id": str(run.id), "status": run.status, "job_status": job.status}
            job_uuid = job.id
            run_uuid = run.id
            job_progress = job.progress
            job_status = job.status
            event_stage = state.current_node
        if job_status == "NEEDS_REVIEW":
            self._record_review_metrics(run_id)
        self._events.append(
            job_id=job_uuid,
            run_id=run_uuid,
            event_type=event_type,
            stage=event_stage,
            progress=job_progress,
            message=f"Run finished with {job_status}",
            # 带上终态本身：客户端的 SSE 处理器据此直接收敛状态，不必在收到
            # 结束事件后再补一次 GET /jobs/{id}——那会让每个任务结尾都多出
            # 一串几乎重复的请求日志。
            payload={"job_status": job_status, "status": job_status},
        )
        if review_job_id is not None:
            SqlReviewService(self._sessions).create(
                job_id=review_job_id,
                reason="Agent requested human review",
                risk="HIGH",
                observation={"run_id": str(run_id), "node": state.current_node},
            )
        self._finalize_observability(job_status, timeline)
        return result

    def _fail(
        self,
        run_id: UUID,
        code: str,
        message: str,
        *,
        timeline: StageTimeline | None = None,
        stage: str | None = None,
        verdict: ReliabilityVerdict | None = None,
    ) -> dict[str, Any]:
        """把一个失败落库。

        ``verdict`` 来自 :mod:`packages.observability.reliability` 的失败目录，带上
        类别、可重试性与**界面应当显示的动作**。缺省时按错误码反查目录，因此即
        使调用方只给了一个代码，界面也能拿到可渲染的处置方式，而不是自己去猜。
        """

        resolved = verdict or spec_verdict(code)
        with self._sessions() as session, session.begin():
            run = session.get(AgentRun, run_id)
            if run is None:
                return {"run_id": str(run_id), "status": "MISSING"}
            job = session.get(AnalysisJob, run.job_id)
            run.status = "ERRORED"
            run.active_slot = None
            # 失败结论随这次尝试一起留档：即使后面又重试，这一行也能回答
            # 「第 N 次为什么失败」。
            run.failure_code = resolved.code
            run.failure_category = resolved.category
            run.failure_retryable = resolved.retryable
            run.failure_stage = stage
            if job is not None and job.status != "CANCELLED":
                job.status = "FAILED"
                job.progress = 100
                job.error_code = resolved.code
                job.error_message = message[:1_000]
                job.error_category = resolved.category
                job.error_retryable = resolved.retryable
                job.error_action = resolved.user_action
                job.error_hint = resolved.hint
                job.failed_stage = stage
            job_id = job.id if job is not None else None
        if job_id is not None:
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="job.failed",
                stage=stage or "worker",
                progress=100,
                message="Worker failed; see job error fields",
                payload={
                    "code": resolved.code,
                    "category": resolved.category,
                    "retryable": resolved.retryable,
                    "resolution": resolved.resolution,
                    "user_action": resolved.user_action,
                    "stage": stage,
                },
            )
        emit_event("agent.run.failed", code=resolved.code, category=resolved.category)
        self._finalize_observability("ERRORED", timeline)
        return {
            "run_id": str(run_id),
            "status": "ERRORED",
            "error_code": resolved.code,
            "error_action": resolved.user_action,
            "error_retryable": resolved.retryable,
        }

    def _fail_from_exception(
        self,
        run_id: UUID,
        exc: BaseException,
        *,
        stage: str,
        timeline: StageTimeline | None = None,
    ) -> dict[str, Any]:
        """异常出口：统一在这里分类，必要时排下一次尝试。

        分类结果决定下一步：可重试且还有额度 → 自动排下一次尝试；否则落 FAILED
        等人工处理。过去这里用 ``type(exc).__name__`` 当错误码，于是
        ``OperationalError`` 这种 Python 类名进了用户可见字段，界面无从判断该做什么。
        """

        verdict = classify_infrastructure_error(exc)
        detail = str(exc) or type(exc).__name__
        logger.warning(
            "worker run %s failed at %s: %s (%s / %s)",
            run_id,
            stage,
            detail,
            verdict.code,
            verdict.user_action,
        )
        if self._should_retry(verdict):
            scheduled = self._schedule_retry(
                run_id, verdict, detail=detail, stage=stage, timeline=timeline
            )
            if scheduled is not None:
                return scheduled
        return self._fail(
            run_id,
            verdict.code,
            detail,
            timeline=timeline,
            stage=stage,
            verdict=verdict,
        )

    def _should_retry(self, verdict: ReliabilityVerdict) -> bool:
        """能否自动重试：失败本身可重试，且确实存在能把新尝试跑起来的队列。

        额度是否用尽由 :meth:`_schedule_retry` 在同一事务内判断——那里读得到
        当前尝试次数，避免这里先查一次、排程时再查一次造成竞态。
        """

        if not verdict.retryable:
            return False
        # 没有队列就没有东西能把新尝试跑起来，硬留在 QUEUED 只会卡住任务。
        return self._retry_scheduler is not None

    def _schedule_retry(
        self,
        run_id: UUID,
        verdict: ReliabilityVerdict,
        *,
        detail: str,
        stage: str,
        timeline: StageTimeline | None,
    ) -> dict[str, Any] | None:
        """把当前尝试归档，并排下一次尝试。返回 None 表示额度已用尽、应落 FAILED。"""

        with self._sessions() as session, session.begin():
            run = session.get(AgentRun, run_id)
            if run is None:
                return None
            job = session.get(AnalysisJob, run.job_id)
            current_attempt = int(run.attempt or 1)
            if current_attempt >= self._max_attempts:
                return None
            if job is not None and job.status == "CANCELLED":
                return None

            # 当前尝试归档：状态与失败结论都留在这一行上，供审计查看。
            run.status = "ERRORED"
            run.active_slot = None
            run.failure_code = verdict.code
            run.failure_category = verdict.category
            run.failure_retryable = verdict.retryable
            run.failure_stage = stage

            next_attempt = current_attempt + 1
            next_run = AgentRun(
                id=uuid4(),
                job_id=run.job_id,
                graph_version=run.graph_version,
                status="INITIALIZING",
                budget_json={},
                active_slot="active",
                attempt=next_attempt,
            )
            session.add(next_run)
            session.flush()

            job_id = job.id if job is not None else None
            next_run_id = next_run.id
            if job is not None:
                # 任务回到排队态：清掉失败展示字段，否则界面会一边说「排队中」
                # 一边显示上一条错误和它的处置按钮。失败已由旧 run 与事件留档。
                job.status = "QUEUED"
                job.progress = 0
                job.attempt = next_attempt
                job.error_code = None
                job.error_message = None
                job.error_category = None
                job.error_retryable = None
                job.error_action = None
                job.error_hint = None
                job.failed_stage = None

        delay = self._backoff_seconds(next_attempt)
        if job_id is not None:
            self._events.append(
                job_id=job_id,
                run_id=run_id,
                event_type="agent.run.retry_scheduled",
                stage=stage,
                progress=0,
                message=f"Retrying after {delay:.1f}s (attempt {next_attempt})",
                payload={
                    "code": verdict.code,
                    "category": verdict.category,
                    "attempt": next_attempt,
                    "max_attempts": self._max_attempts,
                    "delay_seconds": delay,
                    "next_run_id": str(next_run_id),
                },
            )
        emit_event(
            "agent.run.retry_scheduled",
            code=verdict.code,
            attempt=next_attempt,
            delay_seconds=delay,
        )
        assert self._retry_scheduler is not None
        self._retry_scheduler(next_run_id, delay)
        logger.info(
            "worker rescheduled run %s as %s (attempt %d/%d, in %.1fs, %s)",
            run_id,
            next_run_id,
            next_attempt,
            self._max_attempts,
            delay,
            verdict.code,
        )
        self._finalize_observability("RETRYING", timeline)
        return {
            "run_id": str(run_id),
            "status": "RETRYING",
            "error_code": verdict.code,
            "attempt": next_attempt,
            "next_run_id": str(next_run_id),
            "delay_seconds": delay,
        }

    def _backoff_seconds(self, attempt: int) -> float:
        """指数退避，用 retry_max_delay 封顶。"""

        delay = self._retry_base_delay * (2 ** max(0, attempt - 2))
        return min(delay, self._retry_max_delay)
