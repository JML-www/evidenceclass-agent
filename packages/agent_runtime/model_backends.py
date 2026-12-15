"""Concrete backends that bind the free GLM models to the two graph seams.

Two seams were left open on purpose (see ``docs/planning/08-interfaces-to-fill.md``):
``ObservationBackend`` for perception and ``ReportNarrator`` for prose.  This
module fills both with the project's existing ``GlmAdapter``, so the graph can
run against a real model without changing any node.

Design notes
------------
* **The observer reuses ``LimitedFrameObserver``** instead of calling the vision
  model directly.  That class already enforces the six-label closed vocabulary
  and the system-owned frame provenance; bypassing it here would create a second
  definition of "a valid observation".
* **The narrator is constrained at the prompt level, not trusted.**  It receives
  only the numbers the deterministic engine produced and is told not to introduce
  new ones.  The publication gate still checks the output afterwards — the prompt
  lowers the rejection rate, it does not replace the check.
* **A failed frame is a limitation, not a silent skip.**  Partial observation is
  normal with a free tier that rate-limits; the report has to say which frames
  produced nothing.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from packages.media_pipeline.sampling import SampledFrame
from packages.media_pipeline.vision import (
    VISION_POLICY_VERSION,
    LimitedFrameObserver,
)
from packages.model_gateway.contracts import (
    ChatMessage,
    ChatRequest,
    InvocationContext,
)

from .perception_tools import (
    NarrateReportRequest,
    NarrateReportResult,
    ObservationRecord,
    ObserveFramesRequest,
    ObserveFramesResult,
    TranscribeAudioRequest,
    TranscribeAudioResult,
    display_media_ref,
)

NARRATOR_PROMPT_VERSION = "narrator.v0.1"
SAMPLING_POLICY_VERSION = "sampling.uniform.v1"

#: Keys of the engine result the narrator is allowed to see.  Passing the whole
#: result would invite it to quote intermediate values that the gate checks
#: against a different scope, turning a formatting task into a verification
#: failure.
NARRATOR_VIEW_KEYS: tuple[str, ...] = (
    "summary",
    "distributions",
    "methodology",
    "analysisMode",
)


def _ref_digest(reference: str) -> str:
    return hashlib.sha256(reference.encode("utf-8")).hexdigest()


class ModelVisionBackend:
    """``ObservationBackend`` backed by a structured-vision model.

    ``name`` is surfaced in the trace, so the report can say which model actually
    looked at the frames.  That matters when the operator switches from a local
    model to a cloud one and wants to know which run used which.
    """

    def __init__(
        self,
        model: Any,
        *,
        name: str | None = None,
        camera_id: str = "cam-1",
        timeout_seconds: float = 60.0,
        max_output_tokens: int = 1024,
    ) -> None:
        self._observer = LimitedFrameObserver(model)
        self.name = name or f"vision:{getattr(model, 'model_id', 'unknown')}"
        self._camera_id = camera_id
        self._context = InvocationContext(
            prompt_version=VISION_POLICY_VERSION,
            config_version=VISION_POLICY_VERSION,
            timeout_seconds=timeout_seconds,
            max_output_tokens=max_output_tokens,
        )

    def observe_frames(self, request: ObserveFramesRequest) -> ObserveFramesResult:
        records: list[ObservationRecord] = []
        limitations: list[str] = []

        for asset_ref, timestamp_ms in request.frames:
            label = display_media_ref(asset_ref)
            frame = SampledFrame(
                frame_id=f"{_ref_digest(asset_ref)[:12]}-{timestamp_ms}",
                asset_id=label,
                camera_id=self._camera_id,
                local_timestamp_ms=timestamp_ms,
                global_timestamp_ms=timestamp_ms,
                sha256=_ref_digest(f"{asset_ref}@{timestamp_ms}"),
                object_ref=asset_ref,
                sampling_policy_version=SAMPLING_POLICY_VERSION,
            )
            try:
                observation = self._observer.observe(
                    frame,
                    context=self._context,
                    extra_instruction=request.instruction,
                )
            except Exception as exc:  # noqa: BLE001 - one bad frame must not void the run
                limitations.append(f"{label}@{timestamp_ms}: {type(exc).__name__}: {exc}")
                continue

            inference = observation.inference
            records.append(
                ObservationRecord(
                    asset_ref=label,
                    timestamp_ms=timestamp_ms,
                    # A label with count null was not observable in this frame; it
                    # is dropped from the label list rather than recorded as zero.
                    labels=[item.label for item in inference.labels if item.count],
                    # 计数必须一起带出去：只留标签名会让下游的覆盖下界全是 null，
                    # 报告就成了「看了但什么都没算出」——那不是诚实，是丢数据。
                    label_counts={
                        item.label: int(item.count)
                        for item in inference.labels
                        if item.count is not None
                    },
                    visible_person_count=inference.visible_person_count,
                    limitations=list(inference.limitations),
                )
            )

        return ObserveFramesResult(
            observed=bool(records),
            backend=self.name,
            observations=records,
            limitations=limitations,
        )

    def transcribe_audio(self, request: TranscribeAudioRequest) -> TranscribeAudioResult:
        # ASR is a separate capability with its own adapter.  This backend does not
        # own one, and pretending to transcribe would produce a transcript that no
        # model ever heard.
        return TranscribeAudioResult(
            observed=False,
            backend=self.name,
            segments=[],
            limitations=[
                "this backend has no ASR model bound; wire an ASR adapter to "
                "produce transcripts"
            ],
        )


def _narrator_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"conclusion": {"type": "string"}},
        "required": ["conclusion"],
        "additionalProperties": False,
    }


_NARRATOR_INSTRUCTION = (
    "你是一个受约束的课堂观察表述器。给定若干已经由确定性代码算出的数字与证据标识，"
    "请写一段 2-4 句的中文课堂观察结论。硬性要求："
    "① 只能引用输入里出现过的数字，不得引入任何新数字、不得做四则运算；"
    "② 每句话都必须能落到给定的证据标识上；"
    "③ 不得推断学生或教师的情绪、注意力、动机、能力、身份、纪律；"
    "④ 不得写因果结论（不要出现「因为…所以…」「导致」「说明」这类判断）；"
    "⑤ 不得把单帧观察说成整节课的情况；"
    "⑥ 允许正面描述已经给出的数字，例如「可见参与覆盖下界为 71.4%」，"
    "但必须说明这是下界而不是实际比例；指标为 null 的项直接不提，不要解释成 0。"
    "如果输入里既有数字又有证据原句，就写具体的观察；只有确实一个数字都没有时，"
    "才输出「当前证据不足以形成结论」。"
)


class ChatReportNarrator:
    """``ReportNarrator`` backed by a chat model, constrained by prompt + gate."""

    def __init__(
        self,
        model: Any,
        *,
        name: str | None = None,
        timeout_seconds: float = 60.0,
        max_output_tokens: int = 1024,
    ) -> None:
        self._model = model
        self.name = name or f"narrator:{getattr(model, 'model_id', 'unknown')}"
        self._context = InvocationContext(
            prompt_version=NARRATOR_PROMPT_VERSION,
            config_version=NARRATOR_PROMPT_VERSION,
            timeout_seconds=timeout_seconds,
            max_output_tokens=max_output_tokens,
        )

    def narrate(self, request: NarrateReportRequest) -> NarrateReportResult:
        if not request.analysis_result:
            return NarrateReportResult(
                drafted=False,
                narrator=self.name,
                draft=None,
                limitations=["no analysis result supplied; nothing to narrate"],
            )

        view = {
            key: request.analysis_result[key]
            for key in NARRATOR_VIEW_KEYS
            if key in request.analysis_result
        }
        # 只给「证据编号」而不给证据原句，模型无法把任何一句话落到具体事实上，
        # 只能退化成「当前证据不足以形成结论」。这里把 fact 一并带上，
        # 仍然只给已算出的事实，不加任何新内容。
        evidence_facts = [
            {
                "id": str(item.get("evidence_id") or ""),
                "fact": str(item.get("fact") or ""),
            }
            for item in (request.analysis_result.get("evidence") or [])[:16]
            if isinstance(item, dict) and str(item.get("fact") or "").strip()
        ]
        payload = {
            "mode": request.mode,
            "metrics": view,
            "evidence_ids": request.evidence_ids,
            "evidence_facts": evidence_facts,
        }

        chat = self._model.chat(
            ChatRequest(
                messages=[
                    ChatMessage(role="system", content=_NARRATOR_INSTRUCTION),
                    ChatMessage(
                        role="user",
                        content=(
                            "以下是系统算出的结果，请据此写结论。\n"
                            + json.dumps(payload, ensure_ascii=False, sort_keys=True)
                        ),
                    ),
                ],
                context=self._context,
                response_schema=_narrator_schema(),
                schema_name="classroom_conclusion_v1",
            )
        )

        text = (chat.parsed.text or "").strip()
        structured = chat.parsed.structured or {}
        conclusion = str(structured.get("conclusion") or text).strip()
        if not conclusion:
            return NarrateReportResult(
                drafted=False,
                narrator=self.name,
                draft=None,
                limitations=["the narrator returned an empty conclusion"],
            )
        return NarrateReportResult(
            drafted=True,
            narrator=self.name,
            draft=conclusion,
        )
