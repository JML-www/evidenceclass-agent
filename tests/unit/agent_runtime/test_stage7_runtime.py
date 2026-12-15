from __future__ import annotations

import json
from pathlib import Path
from time import sleep
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict

from packages.agent_runtime import (
    AgentClaim,
    AgentGraph,
    AgentState,
    CapabilitySnapshot,
    CheckpointStore,
    ClaimVerifier,
    ConstrainedPlanner,
    MediaCapabilities,
    PlannerPolicyError,
    RetryBudget,
    ReviewError,
    ReviewService,
    ToolRegistry,
    ToolRegistryError,
    ToolTimeoutError,
    WorkerInterrupted,
)

#: 一张能算出证据的确定性负载。**没有它图就必须失败**（见 `test_missing_payload_fails`），
#: 所以凡是断言「运行成功」的用例都要带上——这正是这条契约的意义。
FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "structured" / "video-demo.json"


def payload_context(**extra: object) -> dict[str, object]:
    context: dict[str, object] = {
        "workspace_id": "ws-test",
        "structured_payload": json.loads(FIXTURE.read_text(encoding="utf-8")),
        "asset_refs": ["video-demo.json"],
    }
    context.update(extra)
    return context


def make_state(mode: str = "video", tools: list[str] | None = None) -> AgentState:
    return AgentState(
        run_id=uuid4(),
        job_id=uuid4(),
        user_goal="analyze classroom evidence",
        mode=mode,
        capabilities=CapabilitySnapshot(
            available_tools=tools or ["inspect_media", "observe_media"]
        ),
        retry_budget=RetryBudget(remaining_tool_retries=2, remaining_model_retries=1),
    )


def test_graph_skips_asr_for_video_without_audio():
    state = make_state()
    result = AgentGraph().run(state, context=payload_context(has_audio=False))
    assert result.final_status == "SUCCEEDED"
    assert "transcribe_audio" not in result.completed_nodes


def test_graph_routes_image_without_video_tools():
    state = make_state("image", ["inspect_media", "observe_image"])
    result = AgentGraph().run(state, context=payload_context())
    assert result.final_status == "SUCCEEDED"
    assert "plan_image_analysis" in result.completed_nodes
    assert "transcribe_audio" not in result.completed_nodes


def test_graph_stops_for_high_risk_review():
    graph = AgentGraph()
    state = make_state()
    result = graph.run(state, context=payload_context(high_risk=True))
    assert result.final_status == "NEEDS_REVIEW"
    assert result.requires_review is True
    assert result.current_node == "create_review_items"
    resumed = graph.run(
        state,
        context=payload_context(review_decision="APPROVED"),
        resume=True,
    )
    assert resumed.final_status == "SUCCEEDED"
    assert resumed.requires_review is False


def test_missing_payload_fails_instead_of_publishing():
    """没有输入就不能装作分析成功。

    这条是「删掉图上一个节点，任务必须失败」的可执行版本：没有 payload 时
    `compute_metrics` 什么也算不出来，此时继续发布就是发一份没有指标的报告。
    """

    result = AgentGraph().run(make_state(), context={"workspace_id": "ws-test"})

    assert result.final_status == "FAILED"
    # fail_job 会把最后一句话改成 "job failed"，原因在它前面那一行。
    assert any("no structured payload" in line for line in result.trace)


def test_publish_refuses_when_no_evidence_was_produced():
    """转写路径不经过 compute_metrics，所以「无输入即失败」管不到它。

    曾经的表现：不给转写分段，图一路走到 ``publish_report``，把一份既没有证据
    也没有正文的报告标成 ``SUCCEEDED``。这条用例锁住发布前的最后一道检查。
    """

    result = AgentGraph().run(
        make_state("video"),
        context={"workspace_id": "ws-test", "transcript_only": True},
    )

    assert result.final_status == "FAILED"
    assert result.evidence_ids == []
    assert any("publication refused" in line for line in result.trace)


@pytest.mark.parametrize(
    ("mode", "context", "expected", "absent"),
    [
        ("video", {"has_audio": True}, "transcribe_audio", None),
        ("video", {"has_audio": False}, "observe_media", "transcribe_audio"),
        ("image", {}, "observe_image", "transcribe_audio"),
    ],
)
def test_graph_runs_three_conditioned_trajectories(mode, context, expected, absent):
    """原本由 LangGraph 试做版覆盖的三条路由，迁到 AgentGraph 上。"""

    result = AgentGraph().run(make_state(mode), context=payload_context(**context))

    assert result.final_status == "SUCCEEDED"
    assert expected in result.completed_nodes
    if absent:
        assert absent not in result.completed_nodes


def test_transcript_only_plan_skips_media_observation():
    result = AgentGraph().run(
        make_state("structured"),
        context=payload_context(
            transcript_only=True,
            # 转写路径不经过 compute_metrics，所以证据只能来自转写本身。
            # 不给分段的话这条路一个证据都没有，发布前会被拦下（见下一条用例）。
            transcript_segments=["教师：请看黑板。", "教师：第一题谁来做？"],
            audio_asset_ref="lesson.wav",
        ),
    )
    assert result.final_status == "SUCCEEDED"
    assert result.evidence_ids
    assert "ingest_transcript" in result.completed_nodes
    assert "observe_media" not in result.completed_nodes


def test_persistent_verifier_failure_stops_at_repair_budget():
    """一直被校验门拒绝时，修到上限就必须转人工，不能无限重试也不能放行。"""

    result = AgentGraph().run(
        make_state(),
        context=payload_context(
            # 心理推断：校验门一定会拦，且改写同样的草稿仍会被拦。
            draft_report="本班学生的注意力明显不集中。",
        ),
    )

    assert result.final_status == "NEEDS_REVIEW"
    assert result.repair_rounds == 2
    assert "create_review_items" in result.completed_nodes


def test_checkpoint_resume_does_not_repeat_observation():
    checkpoints = CheckpointStore()
    graph = AgentGraph(checkpoints=checkpoints)
    state = make_state()
    # 带负载：图没有输入就会失败，续跑也一样（否则「续跑」本身就绕过了新契约）。
    context = payload_context(has_audio=True)
    with pytest.raises(WorkerInterrupted):
        graph.run(state, context=context, crash_after="observe_media")
    assert context["vlm_calls"] == 1
    result = graph.run(state, context=context, resume=True)
    assert result.final_status == "SUCCEEDED"
    assert context["vlm_calls"] == 1
    assert (
        len(
            [
                r
                for r in checkpoints.records(str(state.run_id))
                if r.node == "observe_media" and r.status == "SUCCEEDED"
            ]
        )
        == 1
    )


def test_planner_policy_rejects_identity_and_long_full_frame():
    planner = ConstrainedPlanner()
    with pytest.raises(PlannerPolicyError):
        planner.plan(
            goal="identify students",
            capabilities=MediaCapabilities(mode="video", requested_identity=True),
        )
    with pytest.raises(PlannerPolicyError):
        planner.plan(
            goal="scan every frame",
            capabilities=MediaCapabilities(
                mode="video", requested_full_frame=True, duration_seconds=901
            ),
        )


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    workspace_id: str
    value: int


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    accepted: bool


def test_tool_registry_enforces_registration_schema_workspace_and_idempotency():
    calls = []
    registry = ToolRegistry()
    registry.register(
        name="safe_tool",
        version="1.0.0",
        input_model=Input,
        output_model=Output,
        handler=lambda payload: calls.append(payload.value) or {"accepted": True},
    )
    first = registry.invoke(
        "safe_tool", {"workspace_id": "A", "value": 1}, workspace_id="A", idempotency_key="k"
    )
    second = registry.invoke(
        "safe_tool", {"workspace_id": "A", "value": 1}, workspace_id="A", idempotency_key="k"
    )
    assert first.output.accepted and second.cached and calls == [1]
    with pytest.raises(ToolRegistryError, match="unregistered"):
        registry.invoke("shell", {}, workspace_id="A")
    with pytest.raises(ToolRegistryError, match="workspace"):
        registry.invoke("safe_tool", {"workspace_id": "B", "value": 1}, workspace_id="A")
    with pytest.raises(ToolRegistryError):
        registry.invoke(
            "safe_tool", {"workspace_id": "A", "value": 1, "path": ".."}, workspace_id="A"
        )


def test_tool_registry_enforces_timeout():
    registry = ToolRegistry()
    registry.register(
        name="slow_tool",
        version="1.0.0",
        input_model=Input,
        output_model=Output,
        timeout_seconds=1,
        handler=lambda _payload: sleep(1.1) or {"accepted": True},
    )
    with pytest.raises(ToolTimeoutError, match="timed out"):
        registry.invoke("slow_tool", {"workspace_id": "A", "value": 1}, workspace_id="A")


def test_review_service_requires_role_and_is_single_decision():
    service = ReviewService()
    item = service.create(job_id=uuid4(), reason="ambiguous", risk="HIGH", observation={"x": 1})
    with pytest.raises(ReviewError):
        service.decide(item.review_id, reviewer_id="u", role="viewer", decision="APPROVED")
    decided = service.decide(
        item.review_id,
        reviewer_id="u",
        role="reviewer",
        decision="MODIFIED",
        revised_observation={"x": 2},
    )
    assert decided.original_observation == {"x": 1}
    assert decided.revised_observation == {"x": 2}
    with pytest.raises(ReviewError):
        service.decide(item.review_id, reviewer_id="u", role="reviewer", decision="APPROVED")


def test_claim_verifier_rejects_contaminated_claims():
    claims = [
        AgentClaim(claim_id="missing", text="students focused", evidence_ids=["e2"]),
        AgentClaim(claim_id="number", text="focus 99%", evidence_ids=["e1"], numbers=[99]),
        AgentClaim(claim_id="causal", text="because the teacher caused focus", evidence_ids=["e1"]),
        AgentClaim(claim_id="psych", text="student motivation is low", evidence_ids=["e1"]),
        AgentClaim(claim_id="image", text="whole lesson", evidence_ids=["e1"], scope="lesson"),
    ]
    result = ClaimVerifier().verify(
        claims,
        workspace_id="w",
        evidence_ids={"e1"},
        analysis_result={"focus": 0.5},
        mode="image",
    )
    assert not result.publishable
    assert {issue.code for issue in result.issues} >= {
        "UNKNOWN_EVIDENCE",
        "NUMBER_NOT_IN_RESULT",
        "UNSUPPORTED_CAUSALITY",
        "PSYCHOLOGICAL_INFERENCE",
        "IMAGE_SCOPE_ESCALATION",
    }
