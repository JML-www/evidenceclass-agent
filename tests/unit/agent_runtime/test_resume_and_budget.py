"""Resume semantics and budget sharing.

Two defects are pinned here:

* the resume target used to be hard-coded to ``"compute_metrics"`` in the caller,
  so a checkpoint that recorded a different continuation point was ignored;
* ``BudgetTracker`` was created per run and nothing charged tool calls to it, so
  a tool could retry past every ceiling the graph believed it enforced.

The tests are deliberately about *where* the value comes from, not just that a
run finishes: both bugs produced plausible-looking runs.
"""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from packages.agent_runtime import AgentGraph, AgentState, CapabilitySnapshot, RetryBudget
from packages.agent_runtime.budget import (
    BudgetExceeded,
    BudgetLimits,
    BudgetTracker,
    BudgetUsage,
)

FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "structured" / "video-demo.json"


def _context(**overrides):
    """带负载的上下文：图没有输入就会失败，续跑也不例外。"""
    context = {
        "workspace_id": "ws-1",
        "structured_payload": json.loads(FIXTURE.read_text(encoding="utf-8")),
        "asset_refs": ["video-demo.json"],
    }
    context.update(overrides)
    return context


def _state(mode: str = "video") -> AgentState:
    return AgentState(
        run_id=uuid4(),
        job_id=uuid4(),
        user_goal="observe classroom behaviour",
        mode=mode,
        capabilities=CapabilitySnapshot(available_tools=["vision"]),
        retry_budget=RetryBudget(remaining_tool_retries=2, remaining_model_retries=1),
    )


def test_review_records_its_own_resume_target():
    """The checkpoint must carry the continuation point, not the caller."""

    result = AgentGraph().run(_state(), context=_context(high_risk=True))

    assert result.final_status == "NEEDS_REVIEW"
    assert result.resume_node == "compute_metrics"
    assert result.current_node == "create_review_items"


def test_approved_review_resumes_from_the_recorded_node_and_clears_it():
    """Approval continues the run once and does not re-enter review."""

    graph = AgentGraph()
    state = _state()
    paused = graph.run(state, context=_context(high_risk=True))
    assert paused.resume_node == "compute_metrics"

    resumed = graph.run(state, context=_context(review_decision="APPROVED"), resume=True)

    assert resumed.final_status == "SUCCEEDED"
    assert resumed.requires_review is False
    # The marker is consumed, so a second resume cannot replay the same target.
    assert resumed.resume_node is None
    assert resumed.completed_nodes.count("create_review_items") == 1


def test_resume_node_from_context_is_still_honoured_when_explicit():
    """显式覆盖仍然生效，但它救不了一个没有证据的任务。

    跳过 ``compute_metrics`` 就等于没有证据，而发布前要求至少有一条证据
    （``publish_report`` 的检查）。所以这里断言的是「跳转被执行了，但拒绝发布」——
    这正是我们希望的行为：捷径不能绕过证据。
    """

    graph = AgentGraph()
    state = _state()
    graph.run(state, context={"high_risk": True})

    resumed = graph.run(
        state,
        context={"review_decision": "APPROVED", "resume_node": "narrate_report"},
        resume=True,
    )

    assert resumed.final_status == "FAILED"
    # Jumping straight to narration skips metric computation entirely.
    assert "compute_metrics" not in resumed.completed_nodes
    assert "narrate_report" in resumed.completed_nodes
    assert any("publication refused" in line for line in resumed.trace)


def test_budget_tracker_is_shared_with_tool_calls():
    """The graph must put its tracker in the context so tools are charged."""

    context: dict = {}
    AgentGraph().run(_state(), context=context)

    tracker = context.get("budget_tracker")
    assert isinstance(tracker, BudgetTracker)
    # Six steps ran, so the shared tracker saw them; a private one would read 0.
    assert tracker.usage.steps > 0


def test_exceeding_the_step_budget_stops_the_run():
    """A tiny step budget must surface as BUDGET_EXCEEDED, not a partial success."""

    graph = AgentGraph(budget_limits=BudgetLimits(max_steps=3))
    result = graph.run(_state(), context={})

    assert result.final_status == "BUDGET_EXCEEDED"


@pytest.mark.parametrize(
    ("usage_kwargs", "limits_kwargs", "reason"),
    [
        ({"steps": 2}, {"max_steps": 2}, "max_steps exceeded"),
        ({"model_calls": 1}, {"max_model_calls": 1}, "max_model_calls exceeded"),
        ({"tool_retries": 1}, {"max_tool_retries": 1}, "max_tool_retries exceeded"),
    ],
)
def test_check_available_rejects_at_the_boundary(usage_kwargs, limits_kwargs, reason):
    """At the limit the run can start no more work, so the pre-check must reject.

    The previous ``>`` comparison let exactly one extra call through at the
    ceiling — an off-by-one in the check whose whole job is to hold the ceiling.
    """

    tracker = BudgetTracker(
        BudgetLimits(**limits_kwargs),
        usage=BudgetUsage(**usage_kwargs),
    )

    with pytest.raises(BudgetExceeded, match=reason):
        tracker.check_available()
