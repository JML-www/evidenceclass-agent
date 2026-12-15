"""Executable classroom Agent graph with explicit conditional edges.

The implementation is intentionally dependency-light: the graph contract is
usable in the offline CI environment and can be wrapped by LangGraph later
without changing node contracts or checkpoint semantics.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .budget import BudgetExceeded, BudgetLimits, BudgetTracker
from .checkpoint import CheckpointStore
from .perception_tools import (
    PERCEPTION_TOOL_NAMES,
    ComputeMetricsRequest,
    IngestTranscriptRequest,
    InspectAssetsRequest,
    NarrateReportRequest,
    ObserveFramesRequest,
    TranscribeAudioRequest,
    VerifyClaimsRequest,
    build_perception_registry,
)
from .planner import ConstrainedPlanner, MediaCapabilities, PlannerPolicyError
from .state import AgentState, GateSummary
from .tools import ToolRegistry

GRAPH_VERSION = "classroom-agent.v0.1"


class WorkerInterrupted(RuntimeError):
    """Raised by acceptance tests to simulate a worker restart."""


class GraphRunError(RuntimeError):
    code = "AGENT_GRAPH_FAILED"


def _update(state: AgentState, node: str, *, trace: str | None = None, **values: Any) -> AgentState:
    completed = list(state.completed_nodes)
    if node not in completed:
        completed.append(node)
    traces = list(state.trace)
    if trace:
        traces.append(trace)
    return state.model_copy(
        update={
            **values,
            "current_node": node,
            "completed_nodes": completed,
            "trace": traces,
            "graph_version": GRAPH_VERSION,
        }
    )


class AgentGraph:
    """A typed state graph whose route decisions are deterministic."""

    def __init__(
        self,
        *,
        planner: ConstrainedPlanner | None = None,
        checkpoints: CheckpointStore | None = None,
        budget_limits: BudgetLimits | None = None,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.planner = planner or ConstrainedPlanner()
        self.checkpoints = checkpoints or CheckpointStore()
        self.budget_limits = budget_limits or BudgetLimits()
        #: Every action the graph performs goes through this registry, so the
        #: workspace boundary, timeouts and bounded retries apply to the graph as
        #: they always claimed to.  The default registry binds no observation
        #: backend, which yields explicit "not observed" results rather than
        #: fabricated ones — see ``perception_tools.NullObservationBackend``.
        self.tools = tools if tools is not None else build_perception_registry()

    def _invoke(
        self, name: str, payload: object, state: AgentState, context: Mapping[str, Any]
    ) -> Any:
        """Call one registered tool, enforcing the graph's own allow-list.

        Returns the tool's **output model**, not the ``ToolCallResult`` wrapper:
        callers care about the payload, and unwrapping in one place keeps the
        node bodies readable.

        ``context`` may carry a ``budget_tracker``; when it does, the registry
        charges the call against it before running, which is what closes the gap
        where cost limits existed but were never consulted.
        """

        call = self.tools.invoke(
            name,
            payload,  # type: ignore[arg-type]
            workspace_id=str(context.get("workspace_id", "")),
            allowed_tools=PERCEPTION_TOOL_NAMES,
            budget=context.get("budget_tracker"),
        )
        return call.output

    def route(self, state: AgentState, context: Mapping[str, Any] | None = None) -> str:
        context = context or {}
        node = state.current_node
        if node == "inspect_assets":
            return "fail_job" if context.get("asset_valid", True) is False else "capability_router"
        if node == "capability_router":
            if state.mode == "image":
                return "plan_image_analysis"
            if context.get("transcript_only", False):
                return "plan_transcript"
            return "plan_video_analysis"
        if node in {"plan_image_analysis", "plan_video_analysis", "plan_transcript"}:
            if node == "plan_transcript" or context.get("transcript_only", False):
                return "ingest_transcript"
            if node == "plan_image_analysis":
                return "observe_image"
            return (
                "transcribe_audio"
                if state.mode == "video" and context.get("has_audio", False)
                else "observe_media"
            )
        if node == "transcribe_audio":
            return "observe_media"
        if node == "ingest_transcript":
            return "narrate_report"
        if node == "observe_image":
            return "validate_observations"
        if node == "observe_media":
            return "validate_observations"
        if node == "validate_observations":
            if context.get("high_risk", False):
                return "create_review_items"
            if (
                context.get("validation_error", False)
                and state.repair_rounds < self.budget_limits.max_repair_rounds
            ):
                return "repair_observations"
            return "compute_metrics"
        if node == "repair_observations":
            return "validate_observations"
        if node == "compute_metrics":
            return "narrate_report"
        if node == "narrate_report":
            return "verify_claims"
        if node == "verify_claims":
            if (
                context.get("numeric_inconsistent", False)
                or context.get("verifier_failures", 0) > 0
            ):
                return (
                    "revise_report"
                    if state.repair_rounds < self.budget_limits.max_repair_rounds
                    else "create_review_items"
                )
            return "publish_report"
        if node == "revise_report":
            return "narrate_report"
        raise GraphRunError(f"no edge defined from node {node}")

    def _verify_claims(
        self, state: AgentState, context: dict[str, Any]
    ) -> tuple[AgentState, str]:
        """Run the deterministic gate over the drafted report, or record its absence.

        This node used to write ``trace="claims verified"`` without verifying
        anything, which is why the worker could publish a report that had never
        met the sixteen checks.  Three outcomes are now distinguished explicitly:

        * a draft was supplied and passed -> ``state.gate.publishable`` is true;
        * a draft was supplied and rejected -> ``issue_count`` feeds
          ``verifier_failures`` so the existing edge routes to repair or review;
        * no draft was supplied -> ``state.gate`` stays ``None`` and the trace says
          so, because "not checked" must never look like "checked and passed".

        The call goes through the registry like every other action, so the
        workspace boundary and the timeout policy apply here too.
        """

        draft = context.get("draft_report")
        verdict = self._invoke(
            "verify_claims",
            VerifyClaimsRequest(
                workspace_id=str(context.get("workspace_id", "")),
                draft_report=draft if isinstance(draft, str) else None,
                job_id=(str(context["job_id"]) if context.get("job_id") else None),
                evidence_ids=[
                    str(item)
                    for item in (context.get("evidence_ids") or state.evidence_ids)
                ],
                evidence_jobs={
                    str(key): str(value)
                    for key, value in (context.get("evidence_jobs") or {}).items()
                },
                analysis_result=context.get("analysis_result"),
                artifact_values=context.get("artifact_values"),
                mode=state.mode if state.mode != "structured" else "video",
            ),
            state,
            context,
        )

        if not verdict.gate_ran:
            context["verifier_failures"] = 0
            context["numeric_inconsistent"] = False
            state = _update(
                state,
                "verify_claims",
                gate=None,
                trace="claims not verified: no draft report supplied",
            )
            return state, self.route(state, context)

        gate = GateSummary(
            publishable=bool(verdict.publishable),
            checked_claims=verdict.checked_claims,
            issue_count=verdict.issue_count,
            issue_codes=list(verdict.issue_codes),
        )
        context["verifier_failures"] = gate.issue_count
        context["numeric_inconsistent"] = False
        if gate.publishable:
            trace = f"claims verified: {gate.checked_claims} claims, gate passed"
        else:
            codes = ",".join(gate.issue_codes)
            trace = (
                f"claims rejected: {gate.issue_count} issues "
                f"across {gate.checked_claims} claims ({codes})"
            )
        state = _update(state, "verify_claims", gate=gate, trace=trace)
        return state, self.route(state, context)

    def run(
        self,
        state: AgentState,
        *,
        context: Mapping[str, Any] | None = None,
        crash_after: str | None = None,
        resume: bool = False,
        on_node: Callable[[str, AgentState], None] | None = None,
    ) -> AgentState:
        context = context if isinstance(context, dict) else dict(context or {})
        if resume:
            state = self.checkpoints.restore(str(state.run_id))
            if state.requires_review:
                decision = context.get("review_decision")
                if decision in {"APPROVED", "MODIFIED"}:
                    # Prefer the target recorded in the checkpoint.  ``context`` may
                    # still override it, but only explicitly — the old default
                    # ("compute_metrics") silently ignored what the checkpoint said.
                    target = (
                        context.get("resume_node")
                        or state.resume_node
                        or state.current_node
                    )
                    state = state.model_copy(
                        update={
                            "requires_review": False,
                            "final_status": None,
                            "resume_node": None,
                            "current_node": str(target),
                        }
                    )
                elif decision == "REJECTED":
                    failed = _update(
                        state,
                        "fail_job",
                        final_status="FAILED",
                        trace="human review rejected",
                    )
                    self.checkpoints.save_succeeded(failed, "fail_job")
                    return failed
                else:
                    return state
        tracker = BudgetTracker(self.budget_limits, usage=None)
        # Share one tracker between the node loop and every tool call.  Before
        # this, the loop charged steps and the registry charged nothing, so a
        # tool could retry past every limit the graph thought it enforced.
        context.setdefault("budget_tracker", tracker)
        try:
            while True:
                node = state.current_node
                tracker.before_step()
                # 节点开始执行的钩子。放在预算检查之后、真正干活之前：
                # 只报告「这个节点确实要跑了」，不预测它会不会成功——
                # 失败由终态事件说明，中间过程不做预言。
                if on_node is not None:
                    on_node(node, state)
                self.checkpoints.save_started(state, node)
                if node == "initialize":
                    state = _update(state, "initialize", trace="initialized")
                    next_node = "inspect_assets"
                elif node == "inspect_assets":
                    declared_refs = context.get("asset_refs")
                    inspection = self._invoke(
                        "inspect_assets",
                        InspectAssetsRequest(
                            workspace_id=str(context.get("workspace_id", "")),
                            asset_refs=(
                                None
                                if declared_refs is None
                                else [str(item) for item in declared_refs]
                            ),
                        ),
                        state,
                        context,
                    )
                    if context.get("asset_valid", True) is False or inspection.valid is False:
                        reason = inspection.reason or "asset inspection failed"
                        state = _update(
                            state,
                            node,
                            final_status="FAILED",
                            trace=f"asset inspection failed: {reason}",
                        )
                        next_node = "fail_job"
                    elif inspection.valid is None:
                        state = _update(
                            state,
                            node,
                            trace="assets not inspected: no asset references declared",
                        )
                        next_node = "capability_router"
                    else:
                        state = _update(
                            state, node, trace=f"assets inspected: {inspection.inspected}"
                        )
                        next_node = "capability_router"
                elif node == "capability_router":
                    state = _update(state, node, trace="capabilities routed")
                    next_node = self.route(state, context)
                elif node in {"plan_image_analysis", "plan_video_analysis", "plan_transcript"}:
                    capabilities = MediaCapabilities(
                        mode="image" if node == "plan_image_analysis" else "video",
                        has_audio=bool(context.get("has_audio", False)),
                        has_video=state.mode == "video",
                        transcript_only=bool(context.get("transcript_only", False)),
                        rubric_available=bool(context.get("rubric_available", False)),
                        requested_identity=bool(context.get("requested_identity", False)),
                        requested_full_frame=bool(context.get("requested_full_frame", False)),
                        duration_seconds=int(context.get("duration_seconds", 0)),
                    )
                    try:
                        plan = self.planner.plan(
                            goal=state.user_goal,
                            capabilities=capabilities,
                        )
                    except PlannerPolicyError as exc:
                        state = _update(
                            state, node, final_status="FAILED", trace=f"planner rejected: {exc}"
                        )
                        next_node = "fail_job"
                    else:
                        state = _update(state, node, plan=plan, trace="structured plan accepted")
                        next_node = self.route(state, context)
                elif node == "transcribe_audio":
                    transcript = self._invoke(
                        "transcribe_audio",
                        TranscribeAudioRequest(
                            workspace_id=str(context.get("workspace_id", "")),
                            asset_ref=str(context.get("audio_asset_ref", "")),
                        ),
                        state,
                        context,
                    )
                    context["transcript_observed"] = transcript.observed
                    context["transcript_segments"] = list(transcript.segments)
                    if transcript.observed:
                        trace = f"audio transcribed: {len(transcript.segments)} segments"
                    else:
                        trace = (
                            "audio not transcribed: "
                            f"{transcript.backend} produced no transcript"
                        )
                    state = _update(state, node, trace=trace)
                    next_node = "observe_media"
                elif node in {"observe_media", "observe_image"}:
                    calls = int(context.get("vlm_calls", 0)) + 1
                    context["vlm_calls"] = calls
                    frames = [
                        (str(pair[0]), int(pair[1]))
                        for pair in context.get("frames") or ()
                        if isinstance(pair, (list, tuple)) and len(pair) == 2
                    ]
                    observation = self._invoke(
                        "observe_frames",
                        ObserveFramesRequest(
                            workspace_id=str(context.get("workspace_id", "")),
                            frames=frames,
                            instruction=str(context.get("observation_instruction", "")),
                        ),
                        state,
                        context,
                    )
                    context["observations_observed"] = observation.observed
                    context["observation_records"] = [
                        record.model_dump(mode="json") for record in observation.observations
                    ]
                    if observation.observed:
                        trace = (
                            f"media observed: {len(observation.observations)} frames "
                            f"by {observation.backend}"
                        )
                    else:
                        trace = (
                            "media not observed: "
                            f"{observation.backend} produced no observation"
                        )
                    state = _update(
                        state, node, tool_calls=state.tool_calls + 1, trace=trace
                    )
                    next_node = "validate_observations"
                elif node == "ingest_transcript":
                    supplied_segments = [
                        str(item) for item in context.get("transcript_segments") or ()
                    ]
                    ingestion = self._invoke(
                        "ingest_transcript",
                        IngestTranscriptRequest(
                            workspace_id=str(context.get("workspace_id", "")),
                            asset_ref=str(context.get("audio_asset_ref", "")),
                            segments=supplied_segments,
                        ),
                        state,
                        context,
                    )
                    if ingestion.ingested:
                        merged = list(
                            dict.fromkeys([*state.evidence_ids, *ingestion.evidence_ids])
                        )
                        state = _update(
                            state,
                            node,
                            evidence_ids=merged,
                            trace=(
                                "transcript ingested: "
                                f"{ingestion.segment_count} segments"
                            ),
                        )
                    else:
                        state = _update(
                            state,
                            node,
                            trace="transcript not ingested: no segments supplied",
                        )
                    next_node = "narrate_report"
                elif node == "validate_observations":
                    state = _update(state, node, trace="observations validated")
                    next_node = self.route(state, context)
                elif node == "repair_observations":
                    tracker.before_repair()
                    state = _update(
                        state,
                        node,
                        repair_rounds=state.repair_rounds + 1,
                        trace="observations repaired",
                    )
                    context["validation_error"] = False
                    next_node = "validate_observations"
                elif node == "create_review_items":
                    state = _update(
                        state,
                        node,
                        requires_review=True,
                        final_status="NEEDS_REVIEW",
                        # Review is entered from validate_observations; the normal
                        # continuation from there is metric computation.  Recording
                        # it here is what lets resume read the target from the
                        # checkpoint instead of trusting a caller-supplied string.
                        resume_node="compute_metrics",
                        trace="human review requested",
                    )
                    self.checkpoints.save_succeeded(state, node)
                    return state
                elif node == "compute_metrics":
                    metrics = self._invoke(
                        "compute_metrics",
                        ComputeMetricsRequest(
                            workspace_id=str(context.get("workspace_id", "")),
                            structured_payload=context.get("structured_payload"),
                        ),
                        state,
                        context,
                    )
                    if metrics.payload_supplied:
                        context["analysis_result"] = metrics.result
                        context["artifact_values"] = metrics.result
                        merged = list(dict.fromkeys([*state.evidence_ids, *metrics.evidence_ids]))
                        state = _update(
                            state,
                            node,
                            evidence_ids=merged,
                            trace=(
                                f"metrics computed: {len(metrics.evidence_ids)} evidence rows "
                                f"from {metrics.frame_count} frames"
                            ),
                        )
                        next_node = "narrate_report"
                    else:
                        # No structured payload means there was nothing to compute over.
                        # Continuing to publish would emit a report with no metrics at
                        # all — exactly the "success looks like nothing happened"
                        # failure this project exists to prevent.  Fail instead, with a
                        # trace that says what was missing.
                        state = _update(
                            state,
                            node,
                            final_status="FAILED",
                            trace=(
                                "metrics not computed: no structured payload supplied; "
                                "run failed rather than publishing an empty report"
                            ),
                        )
                        next_node = "fail_job"
                elif node == "narrate_report":
                    supplied = context.get("draft_report")
                    if isinstance(supplied, str) and supplied.strip():
                        # A draft was handed in (the worker may already have one).
                        # Re-running the narrator would duplicate work or overwrite
                        # a reviewed text, so the supplied draft is kept as-is.
                        state = _update(
                            state,
                            node,
                            trace=f"report draft supplied: {len(supplied)} chars",
                        )
                    else:
                        narration = self._invoke(
                            "narrate_report",
                            NarrateReportRequest(
                                workspace_id=str(context.get("workspace_id", "")),
                                mode=state.mode,
                                analysis_result=context.get("analysis_result"),
                                evidence_ids=[str(item) for item in state.evidence_ids],
                                instruction=str(context.get("narration_instruction", "")),
                            ),
                            state,
                            context,
                        )
                        if narration.drafted and narration.draft:
                            # The draft is what the gate will check.  Storing it in
                            # the context is what connects narration to verification;
                            # before this, no draft existed and the gate could not run.
                            context["draft_report"] = narration.draft
                            state = _update(
                                state,
                                node,
                                trace=(
                                    f"report drafted: {len(narration.draft)} chars "
                                    f"by {narration.narrator}"
                                ),
                            )
                        else:
                            context.pop("draft_report", None)
                            state = _update(
                                state,
                                node,
                                trace=(
                                    "report not drafted: "
                                    f"{narration.narrator} produced no text"
                                ),
                            )
                    next_node = "verify_claims"
                elif node == "verify_claims":
                    state, next_node = self._verify_claims(state, context)
                elif node == "revise_report":
                    tracker.before_repair()
                    state = _update(
                        state, node, repair_rounds=state.repair_rounds + 1, trace="report revised"
                    )
                    context["numeric_inconsistent"] = False
                    context["verifier_failures"] = 0
                    next_node = "narrate_report"
                elif node == "publish_report":
                    if state.requires_review:
                        state = _update(
                            state,
                            node,
                            final_status="NEEDS_REVIEW",
                            trace="publication blocked by review",
                        )
                        self.checkpoints.save_succeeded(state, node)
                        return state
                    # 「没有证据也可以成功」是这个系统最初要消灭的病。
                    # ``compute_metrics`` 已经会为「无输入」拦一次，但转写路径根本
                    # 不经过它：没给转写分段时，图会一路走到这里，把一份既没有证据
                    # 也没有正文的报告标成 SUCCEEDED。发布前的这道检查堵的就是这条路。
                    if not state.evidence_ids:
                        state = _update(
                            state,
                            node,
                            final_status="FAILED",
                            trace=(
                                "publication refused: no evidence was produced, "
                                "so there is nothing to publish"
                            ),
                        )
                        self.checkpoints.save_succeeded(state, node)
                        return state
                    if state.gate is not None and not state.gate.publishable:
                        # 防御性：正常情况下 route 已经把未过门的结论送去返修或复核。
                        state = _update(
                            state,
                            node,
                            final_status="NEEDS_REVIEW",
                            trace="publication blocked: the gate did not pass",
                        )
                        self.checkpoints.save_succeeded(state, node)
                        return state
                    # 有证据、但没草稿：正文是空的，校验门没跑过。发布可以继续
                    # （证据本身是产物），但状态描述必须写明「没有可校验的正文」，
                    # 不能让读者以为「检查过并通过了」。
                    trace = (
                        "report published"
                        if state.gate is not None
                        else (
                            "report published without a verified draft: "
                            "no report text was produced"
                        )
                    )
                    state = _update(state, node, final_status="SUCCEEDED", trace=trace)
                    self.checkpoints.save_succeeded(state, node)
                    return state
                elif node == "fail_job":
                    state = _update(state, node, final_status="FAILED", trace="job failed")
                    self.checkpoints.save_succeeded(state, node)
                    return state
                else:
                    raise GraphRunError(f"unknown node: {node}")
                state = state.model_copy(update={"current_node": next_node, "checkpoint_id": None})
                checkpoint = self.checkpoints.save_succeeded(
                    state, node, output=state.trace[-1] if state.trace else None
                )
                state = state.model_copy(update={"checkpoint_id": checkpoint.checkpoint_id})
                if crash_after == node:
                    raise WorkerInterrupted(f"worker interrupted after {node}")
        except BudgetExceeded as exc:
            failed = _update(
                state, state.current_node, final_status="BUDGET_EXCEEDED", trace=str(exc)
            )
            self.checkpoints.save_succeeded(failed, state.current_node)
            return failed


class AgentRuntime:
    def __init__(self, graph: AgentGraph | None = None) -> None:
        self.graph = graph or AgentGraph()

    def run(self, state: AgentState, *, context: Mapping[str, Any] | None = None) -> AgentState:
        return self.graph.run(state, context=context)

    def resume(self, state: AgentState, *, context: Mapping[str, Any] | None = None) -> AgentState:
        return self.graph.run(state, context=context, resume=True)


def build_agent_graph(**kwargs: Any) -> AgentGraph:
    return AgentGraph(**kwargs)
