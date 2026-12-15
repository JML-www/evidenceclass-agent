"""Perception actions as registered tools, so the graph can be governed.

Background
----------
``ToolRegistry`` had every policy the graph needed — schema validation, workspace
boundary checks, timeouts, bounded retries, idempotency — but nothing in ``apps/``
ever registered a tool.  The graph meanwhile called nothing at all, so the
policies were dead code and the "tool call" in the state was a counter bump.

This module registers the actions the graph actually performs, so that:

* the workspace boundary is checked by the registry, not by convention;
* a timed-out observation is retried by the registry, not by a bare ``try``;
* ``state.tool_calls`` reflects real invocations;
* an unbound capability fails loudly instead of returning fabricated observations.

The last point is the reason ``NullObservationBackend`` returns *explicitly
empty* observations (``observed=False``) rather than plausible filler: an empty
result says "nothing was observed", which is true, while a fabricated result
would say "this is what I saw", which is not.

``publish_report`` is deliberately **not** a tool here.  Writing the five
artifacts needs the object store and the job row, both of which the worker owns;
pretending otherwise would put storage credentials inside the graph.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from packages.evidence_engine.service import EvidenceEngineService

from .publication_gate import summarize, verify_draft_report
from .tools import ToolRegistry

#: Inline media arrives as ``data:image/png;base64,<kilobytes>``.  Echoing that
#: into a record or a message writes an entire image into the database as text —
#: a 12 KB frame becomes a ~16 KB column per mention.  Every backend therefore
#: reduces references through this one function, so the redaction rule has a
#: single definition instead of one copy per adapter.
_MAX_REF_CHARS = 96


def display_media_ref(reference: str) -> str:
    """Return a short, stable, non-sensitive stand-in for a media reference."""

    if reference.startswith("data:"):
        header, _, payload = reference.partition(",")
        mime = header[5:].split(";", 1)[0] or "application/octet-stream"
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
        return f"inline:{mime}:{digest}"
    if len(reference) <= _MAX_REF_CHARS:
        return reference
    return f"{reference[:_MAX_REF_CHARS]}…({len(reference)} chars)"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


# --------------------------------------------------------------------------- #
# inspect_assets
# --------------------------------------------------------------------------- #
class InspectAssetsRequest(_Strict):
    workspace_id: str = ""
    #: ``None`` means the caller did not declare any asset references, which is
    #: different from declaring an empty list.  None is "unknown", [] is "none".
    asset_refs: list[str] | None = None


class InspectAssetsResult(_Strict):
    #: Three-valued on purpose: ``None`` = the caller declared nothing to inspect,
    #: ``True`` = references present, ``False`` = explicitly empty (a real fault).
    valid: bool | None
    inspected: int
    reason: str | None = None


# --------------------------------------------------------------------------- #
# observe_frames
# --------------------------------------------------------------------------- #
class ObserveFramesRequest(_Strict):
    workspace_id: str = ""
    #: Frame references as ``(asset_ref, timestamp_ms)`` pairs.  The backend turns
    #: them into images; the tool only carries the provenance.
    frames: list[tuple[str, int]] = Field(default_factory=list)
    instruction: str = ""


class ObservationRecord(_Strict):
    asset_ref: str
    timestamp_ms: int
    labels: list[str] = Field(default_factory=list)
    visible_person_count: int | None = None
    limitations: list[str] = Field(default_factory=list)
    #: Per-label counts.  ``labels`` alone records *which* behaviours were seen but
    #: not how many people showed them, and the cross-channel check needs the
    #: number: a detector saying 3 hands raised versus a VLM saying 8 is exactly
    #: the disagreement the comparison is looking for.
    label_counts: dict[str, int] = Field(default_factory=dict)


class ObserveFramesResult(_Strict):
    #: ``False`` means "no observation was produced".  It never means "observed
    #: nothing happening": that distinction is the whole evidence argument.
    observed: bool
    backend: str
    observations: list[ObservationRecord] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# transcribe_audio
# --------------------------------------------------------------------------- #
class TranscribeAudioRequest(_Strict):
    workspace_id: str = ""
    asset_ref: str = ""


class TranscribeAudioResult(_Strict):
    observed: bool
    backend: str
    segments: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# compute_metrics
# --------------------------------------------------------------------------- #
class ComputeMetricsRequest(_Strict):
    workspace_id: str = ""
    #: The structured observation payload handed to the deterministic engine.
    #: ``None`` means the caller had no observations to compute over.
    structured_payload: dict[str, Any] | None = None


class ComputeMetricsResult(_Strict):
    payload_supplied: bool
    task_id: str | None = None
    analysis_mode: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    frame_count: int = 0
    action_count: int = 0
    result_sha256: str | None = None
    result: dict[str, Any] | None = None


# --------------------------------------------------------------------------- #
# verify_claims
# --------------------------------------------------------------------------- #
class VerifyClaimsRequest(_Strict):
    workspace_id: str = ""
    draft_report: str | None = None
    job_id: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    evidence_jobs: dict[str, str] = Field(default_factory=dict)
    analysis_result: dict[str, Any] | None = None
    artifact_values: dict[str, Any] | None = None
    mode: str = "video"


class VerifyClaimsResult(_Strict):
    #: ``None`` means the gate did not run (no draft).  Not a passing verdict.
    publishable: bool | None = None
    checked_claims: int = 0
    issue_count: int = 0
    issue_codes: list[str] = Field(default_factory=list)
    gate_ran: bool = False


# --------------------------------------------------------------------------- #
# ingest_transcript
# --------------------------------------------------------------------------- #
class IngestTranscriptRequest(_Strict):
    workspace_id: str = ""
    asset_ref: str = ""
    segments: list[str] = Field(default_factory=list)


class IngestTranscriptResult(_Strict):
    ingested: bool
    segment_count: int = 0
    #: Content-addressed identifiers, so the same transcript yields the same ids
    #: on every run.  Random ids would make the evidence ledger unreproducible.
    evidence_ids: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# narrate_report
# --------------------------------------------------------------------------- #
class NarrateReportRequest(_Strict):
    workspace_id: str = ""
    mode: str = "video"
    analysis_result: dict[str, Any] | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    instruction: str = ""


class NarrateReportResult(_Strict):
    #: ``False`` means no draft was produced.  The gate treats a missing draft as
    #: "not verified", so an unbound narrator can never look like a passing one.
    drafted: bool
    narrator: str
    draft: str | None = None
    limitations: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# backends
# --------------------------------------------------------------------------- #
class ObservationBackend(Protocol):
    """What a model-backed observer must provide.

    Implementations own the vision/ASR client.  Keeping the protocol this small
    is what lets offline tests run the graph without pretending a model exists.
    """

    name: str

    def observe_frames(self, request: ObserveFramesRequest) -> ObserveFramesResult: ...

    def transcribe_audio(self, request: TranscribeAudioRequest) -> TranscribeAudioResult: ...


class ReportNarrator(Protocol):
    """What the constrained narrator must provide.

    The narrator writes prose only.  It receives already-computed numbers and
    the evidence ids, and it must not introduce new ones — the gate checks that
    afterwards, but a narrator that understands the contract produces far fewer
    rejections than one that does not.
    """

    name: str

    def narrate(self, request: NarrateReportRequest) -> NarrateReportResult: ...


class NullNarrator:
    """Explicit "no narrator bound" implementation: produces no draft at all.

    Returning an empty draft is the only safe default.  A placeholder sentence
    would be published as a real conclusion, and the gate would happily verify
    it against evidence it does not actually describe.
    """

    name = "unbound"

    def narrate(self, request: NarrateReportRequest) -> NarrateReportResult:
        return NarrateReportResult(
            drafted=False,
            narrator=self.name,
            draft=None,
            limitations=[
                "no report narrator is bound; supply a ReportNarrator to draft "
                "a conclusion"
            ],
        )


class NullObservationBackend:
    """Explicit "no backend bound" implementation.

    Returns empty results with a stated limitation instead of failing the run.
    The reason is practical: routing, checkpointing and the metric layer must
    still be exercisable without a model.  The reason it is safe: nothing here
    looks like data — ``observed=False`` and a limitation string travel with the
    result, so a caller cannot mistake it for an observation.
    """

    name = "unbound"

    def observe_frames(self, request: ObserveFramesRequest) -> ObserveFramesResult:
        return ObserveFramesResult(
            observed=False,
            backend=self.name,
            observations=[],
            limitations=[
                "no observation backend is bound; supply an "
                "ObservationBackend to produce evidence"
            ],
        )

    def transcribe_audio(self, request: TranscribeAudioRequest) -> TranscribeAudioResult:
        return TranscribeAudioResult(
            observed=False,
            backend=self.name,
            segments=[],
            limitations=["no ASR backend is bound; no transcript was produced"],
        )


# --------------------------------------------------------------------------- #
# registry assembly
# --------------------------------------------------------------------------- #
def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_perception_registry(
    backend: ObservationBackend | None = None,
    *,
    narrator: ReportNarrator | None = None,
    engine: EvidenceEngineService | None = None,
    observation_timeout_seconds: int = 180,
    metric_timeout_seconds: int = 60,
) -> ToolRegistry:
    """Register the graph's actions as governed tools.

    Timeouts are per action rather than uniform: one VLM frame legitimately takes
    far longer than a deterministic metric computation, and a single 30s default
    would either abort valid observations or let a stuck metric call hang.
    """

    observer = backend or NullObservationBackend()
    metrics_engine = engine or EvidenceEngineService()
    report_narrator = narrator or NullNarrator()

    registry = ToolRegistry()

    def _inspect_assets(request: InspectAssetsRequest) -> InspectAssetsResult:
        if request.asset_refs is None:
            return InspectAssetsResult(
                valid=None,
                inspected=0,
                reason="asset references were not declared by the caller",
            )
        if not request.asset_refs:
            return InspectAssetsResult(
                valid=False,
                inspected=0,
                reason="an empty asset list was declared",
            )
        return InspectAssetsResult(valid=True, inspected=len(request.asset_refs))

    registry.register(
        name="inspect_assets",
        version="1.0.0",
        input_model=InspectAssetsRequest,
        output_model=InspectAssetsResult,
        timeout_seconds=10,
        handler=_inspect_assets,
    )

    registry.register(
        name="observe_frames",
        version="1.0.0",
        input_model=ObserveFramesRequest,
        output_model=ObserveFramesResult,
        timeout_seconds=observation_timeout_seconds,
        handler=observer.observe_frames,
    )

    registry.register(
        name="transcribe_audio",
        version="1.0.0",
        input_model=TranscribeAudioRequest,
        output_model=TranscribeAudioResult,
        timeout_seconds=observation_timeout_seconds,
        handler=observer.transcribe_audio,
    )

    def _compute_metrics(request: ComputeMetricsRequest) -> ComputeMetricsResult:
        if request.structured_payload is None:
            return ComputeMetricsResult(payload_supplied=False)
        result = metrics_engine.analyze_payload(request.structured_payload)
        evidence_ids = [
            str(item.get("evidence_id"))
            for item in result.get("evidence") or []
            if item.get("evidence_id")
        ]
        return ComputeMetricsResult(
            payload_supplied=True,
            task_id=result.get("taskId"),
            analysis_mode=result.get("analysisMode"),
            evidence_ids=evidence_ids,
            frame_count=len(result.get("frames") or []),
            action_count=len(result.get("actions") or []),
            result_sha256=_digest(result),
            result=result,
        )

    registry.register(
        name="compute_metrics",
        version="1.0.0",
        input_model=ComputeMetricsRequest,
        output_model=ComputeMetricsResult,
        timeout_seconds=metric_timeout_seconds,
        handler=_compute_metrics,
    )

    def _ingest_transcript(request: IngestTranscriptRequest) -> IngestTranscriptResult:
        segments = [segment for segment in request.segments if segment.strip()]
        if not segments:
            return IngestTranscriptResult(
                ingested=False,
                segment_count=0,
                limitations=["no non-empty transcript segment was supplied"],
            )
        return IngestTranscriptResult(
            ingested=True,
            segment_count=len(segments),
            evidence_ids=[f"T-{_digest(segment)[:16]}" for segment in segments],
        )

    registry.register(
        name="ingest_transcript",
        version="1.0.0",
        input_model=IngestTranscriptRequest,
        output_model=IngestTranscriptResult,
        timeout_seconds=metric_timeout_seconds,
        handler=_ingest_transcript,
    )

    registry.register(
        name="narrate_report",
        version="1.0.0",
        input_model=NarrateReportRequest,
        output_model=NarrateReportResult,
        timeout_seconds=observation_timeout_seconds,
        handler=report_narrator.narrate,
    )

    def _verify_claims(request: VerifyClaimsRequest) -> VerifyClaimsResult:
        verdict = verify_draft_report(
            request.draft_report,
            workspace_id=request.workspace_id,
            evidence_ids=request.evidence_ids,
            evidence_jobs=request.evidence_jobs or None,
            job_id=request.job_id,
            analysis_result=request.analysis_result,
            artifact_values=request.artifact_values,
            mode=request.mode,
        )
        summary = summarize(verdict)
        if summary is None:
            return VerifyClaimsResult(gate_ran=False)
        return VerifyClaimsResult(gate_ran=True, **summary)

    registry.register(
        name="verify_claims",
        version="1.0.0",
        input_model=VerifyClaimsRequest,
        output_model=VerifyClaimsResult,
        timeout_seconds=metric_timeout_seconds,
        handler=_verify_claims,
    )

    return registry


#: The actions the graph is allowed to invoke.  Kept as a constant so the
#: workspace policy can be expressed as "this set", not as an ad-hoc check.
PERCEPTION_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "inspect_assets",
        "observe_frames",
        "transcribe_audio",
        "compute_metrics",
        "ingest_transcript",
        "narrate_report",
        "verify_claims",
    }
)
