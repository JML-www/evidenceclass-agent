"""The publication gate must run inside the graph, not only at the API edge.

Before this wiring existed, ``verify_claims`` wrote ``trace="claims verified"``
and returned, so a worker-produced report reached ``publish_report`` without ever
meeting ``ClaimVerifier``.  These tests pin the three outcomes that matter:

* a contaminated draft is rejected and cannot be published;
* a clean draft is verified and records how many claims were checked;
* no draft at all leaves ``gate`` as ``None`` — "not checked" is not "passed".
"""

import json
from pathlib import Path
from uuid import uuid4

from packages.agent_runtime import AgentGraph, AgentState, CapabilitySnapshot, RetryBudget


def _state(mode: str = "video") -> AgentState:
    return AgentState(
        run_id=uuid4(),
        job_id=uuid4(),
        user_goal="observe classroom behaviour",
        mode=mode,
        capabilities=CapabilitySnapshot(available_tools=["vision", "asr"]),
        retry_budget=RetryBudget(remaining_tool_retries=2, remaining_model_retries=1),
    )


FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "structured" / "video-demo.json"


def _base_context(**overrides):
    """图现在**没有输入就失败**，所以这些只测校验门的用例也要带一份负载。

    负载用真实 fixture，分析结果由 compute_metrics 自己算出来——
    这样测的是「门拿到真实结果时怎么判」，而不是喂一份手写的假结果。
    """
    context = {
        "has_audio": False,
        "workspace_id": "ws-1",
        "job_id": "job-1",
        "evidence_ids": ["E-1", "E-2"],
        "structured_payload": json.loads(FIXTURE.read_text(encoding="utf-8")),
        "asset_refs": ["video-demo.json"],
    }
    context.update(overrides)
    return context


def test_contaminated_draft_is_blocked_and_never_published():
    """A report asserting a number the engine never computed must not publish."""

    draft = "本班学生的举手率达到了 96.4%。"
    state = _state()
    state = state.model_copy(update={"evidence_ids": ["E-1", "E-2"]})

    result = AgentGraph().run(state, context=_base_context(draft_report=draft))

    # The gate produced a real verdict, and it was a rejection.
    assert result.gate is not None
    assert result.gate.publishable is False
    assert result.gate.issue_count > 0
    assert "NUMBER_NOT_IN_RESULT" in result.gate.issue_codes
    # A persistent rejection escalates to human review instead of publishing.
    assert result.final_status == "NEEDS_REVIEW"
    assert "publish_report" not in result.completed_nodes


def test_clean_draft_is_verified_and_records_claim_count():
    """A report whose numbers come from the analysis result passes the gate."""

    draft = "本班学生的举手率为 12.5%。"
    state = _state()
    state = state.model_copy(update={"evidence_ids": ["E-1", "E-2"]})

    result = AgentGraph().run(state, context=_base_context(draft_report=draft))

    assert result.gate is not None
    assert result.gate.publishable is True
    assert result.gate.checked_claims >= 1
    assert result.gate.issue_codes == []
    assert result.final_status == "SUCCEEDED"
    assert "publish_report" in result.completed_nodes


def test_missing_draft_leaves_gate_absent_instead_of_passing():
    """With no draft there is nothing to verify, and the state must say so.

    This is the case the old code silently reported as "claims verified".
    """

    result = AgentGraph().run(_state(), context=_base_context())

    assert result.gate is None
    assert any("not verified" in line for line in result.trace)
    assert "claims verified" not in result.trace


def test_gate_rejects_evidence_owned_by_another_job():
    """Evidence that belongs to a different job must not support this report.

    ``claims_from_answer`` attaches only the identifiers the caller declared, so a
    foreign id cannot be smuggled in through the draft text.  The realistic path
    is a mismatched ownership map, which is what the worker passes when it reads
    evidence rows — and that is what this test exercises.
    """

    draft = "后排有三名学生站立。"
    state = _state()
    state = state.model_copy(update={"evidence_ids": ["E-1"]})

    result = AgentGraph().run(
        state,
        context=_base_context(
            draft_report=draft,
            evidence_ids=["E-1"],
            evidence_jobs={"E-1": "job-somebody-else"},
        ),
    )

    assert result.gate is not None
    assert result.gate.publishable is False
    assert "CROSS_JOB_EVIDENCE" in result.gate.issue_codes


# --- 表述器接缝：绑定后的草稿必须被校验门检查 ---------------------------------


class _StubNarrator:
    """Minimal ReportNarrator used to prove the narration->gate seam."""

    name = "stub-narrator"

    def __init__(self, text: str) -> None:
        self._text = text

    def narrate(self, request):  # noqa: ANN001 - protocol shape is enough here
        from packages.agent_runtime.perception_tools import NarrateReportResult

        return NarrateReportResult(drafted=True, narrator=self.name, draft=self._text)


def test_bound_narrator_draft_is_checked_by_the_gate():
    """A narrator's output must not bypass the gate just because no draft was passed in."""

    from packages.agent_runtime.perception_tools import build_perception_registry

    registry = build_perception_registry(
        narrator=_StubNarrator("本班学生的举手率达到了 96.4%。")
    )
    state = _state()
    state = state.model_copy(update={"evidence_ids": ["E-1", "E-2"]})

    result = AgentGraph(tools=registry).run(state, context=_base_context())

    assert result.gate is not None
    assert result.gate.publishable is False
    assert "NUMBER_NOT_IN_RESULT" in result.gate.issue_codes
    assert result.final_status == "NEEDS_REVIEW"


def test_unbound_narrator_produces_no_draft_and_no_gate_verdict():
    """With no narrator bound there is no draft, so the gate must report absence."""

    state = _state()
    state = state.model_copy(update={"evidence_ids": ["E-1"]})

    result = AgentGraph().run(state, context=_base_context())

    assert result.gate is None
    assert any("not drafted" in line for line in result.trace)
    assert any("not verified" in line for line in result.trace)
