"""生产链路接线：观察结果必须成为编排图的输入（P0-2 阶段 2）。

这一组测试针对的是「图在生产环境空转」这个具体缺陷：图本身能干活，
但 worker 从来没把 ``structured_payload`` 交给它，于是 ``compute_metrics``
只能记一句 "metrics not computed"，整张图等于装饰。
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from apps.worker.runtime import RuntimeWorker, _PerceptionBundle
from packages.agent_runtime.graph import AgentGraph
from packages.agent_runtime.state import AgentState, CapabilitySnapshot, RetryBudget

_FIXTURE = (
    Path(__file__).resolve().parents[3] / "fixtures" / "structured" / "video-demo.json"
)


def _no_database():
    pytest.fail("构造上下文不该访问数据库")


def _bundle(payload: dict, report_text: str) -> _PerceptionBundle:
    return _PerceptionBundle(
        workspace_id=uuid4(),
        payload=payload,
        report_text=report_text,
        observed_count=1,
        model_name="fake-vision",
        started_at=0.0,
        asset_ref="job-under-test.png",
    )


def _state() -> AgentState:
    return AgentState(
        run_id=uuid4(),
        job_id=uuid4(),
        user_goal="观察课堂",
        mode="video",
        capabilities=CapabilitySnapshot(
            available_tools=["vision"], network_allowed=False, max_model_calls=8
        ),
        retry_budget=RetryBudget(remaining_tool_retries=2, remaining_model_retries=2),
    )


def test_graph_context_carries_payload_and_asset_ref():
    worker = RuntimeWorker(session_factory=_no_database)
    payload = {"taskId": "task-x"}

    context = worker._graph_context_for(_bundle(payload, "后排有学生站立。"))

    assert context["structured_payload"] is payload
    assert context["asset_refs"] == ["job-under-test.png"]
    assert context["draft_report"] == "后排有学生站立。"


def test_blank_draft_becomes_none_instead_of_empty_string():
    """空白草稿若传成空串，校验门会「检查了一个空文本」并可能判过。"""

    worker = RuntimeWorker(session_factory=_no_database)

    context = worker._graph_context_for(_bundle({"taskId": "task-x"}, "   \n  "))

    assert context["draft_report"] is None


def test_graph_computes_real_evidence_once_payload_is_supplied():
    """把 payload 交给图后，compute_metrics 必须真的产出证据并触发校验门。

    这是阶段 2 的验收点：没有 payload 时 ``state.evidence_ids`` 为空、
    ``state.gate`` 为 None——正是生产环境当时的实际状态。
    """

    payload = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    context = {
        "workspace_id": "ws-test",
        "structured_payload": payload,
        "asset_refs": ["video-demo.json"],
        "draft_report": "后排有学生站立。",
    }

    result = AgentGraph().run(_state(), context=context)

    assert result.evidence_ids, "compute_metrics 没有产出证据，说明图仍在空转"
    assert result.gate is not None, "verify_claims 没有真正调用校验门"
    assert result.final_status in {"SUCCEEDED", "NEEDS_REVIEW"}


# --------------------------------------------------------------------------- #
# 阶段 3：发布阶段复用图的结果，而不是自己再算一遍
# --------------------------------------------------------------------------- #
def test_provided_analysis_result_is_not_recomputed(monkeypatch):
    """图已经算过指标，发布阶段再算一遍会让「谁算的」说不清。"""

    from apps.worker import runtime as worker_runtime

    calls: list[object] = []

    def _record(_self, payload):  # noqa: ANN001
        calls.append(payload)
        return {"evidence": []}

    monkeypatch.setattr(worker_runtime.EvidenceEngineService, "analyze_payload", _record)
    provided = {"evidence": [{"evidence_id": "E-1"}]}

    result = worker_runtime._analysis_result_for(_bundle({"taskId": "t"}, ""), provided)

    assert result is provided
    assert calls == [], "有图结果时仍调用了引擎"


def test_missing_analysis_result_falls_back_to_the_engine(monkeypatch):
    """续跑等没有图结果的路径仍然要能发布，不能因为缺结果就不写产物。"""

    from apps.worker import runtime as worker_runtime

    calls: list[object] = []

    def _record(_self, payload):  # noqa: ANN001
        calls.append(payload)
        return {"evidence": []}

    monkeypatch.setattr(worker_runtime.EvidenceEngineService, "analyze_payload", _record)

    result = worker_runtime._analysis_result_for(_bundle({"taskId": "t"}, ""), None)

    assert result == {"evidence": []}
    assert len(calls) == 1


def test_gate_none_is_not_counted_as_checked():
    """没跑过校验门时不能显示成「已通过」——这两件事在界面上必须不同。"""

    from apps.worker.runtime import _verdict_from_gate

    verdict = _verdict_from_gate(None)

    assert verdict.checked is False
    assert verdict.checked_claims == 0
    # publishable=True 只是「没有理由阻止」，不等于「校验通过」，所以 checked 才是判据。
    assert verdict.publishable is True


def test_gate_rejection_keeps_issue_codes():
    from apps.worker.runtime import _verdict_from_gate
    from packages.agent_runtime.state import GateSummary

    gate = GateSummary(
        publishable=False,
        checked_claims=2,
        issue_count=1,
        issue_codes=["NUMBER_NOT_IN_RESULT"],
    )

    verdict = _verdict_from_gate(gate)

    assert verdict.checked is True
    assert verdict.publishable is False
    assert verdict.issue_codes == ("NUMBER_NOT_IN_RESULT",)
