"""三个智能体的循环契约。

这里测的不是「能不能跑」，而是三条不许越的线：
* 观测者：计数不可用时要收窄任务重试，而不是把空计数当通过；
* 计算者：可以选指标，**不能带数值**；没有输入时不许在空数据上算；
* 表述者：草稿里出现无法溯源的数字要重写；重写不过就停下来交给门。

全部用假实现驱动，不联网、不读素材。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.agent_runtime.agents import (
    CalculatorAgent,
    NarratorAgent,
    ObserverAgent,
    frame_retry_policy,
    metrics_self_check,
    observation_payload,
)
from packages.agent_runtime.perception_tools import (
    NarrateReportResult,
    ObservationRecord,
    ObserveFramesResult,
)


def _result(answered: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        payload_supplied=True,
        evidence_ids=["E-001"] if answered else [],
        result={"metrics": {"participation": 13.3, "interaction": 13.3}} if answered else {},
    )


# --------------------------------------------------------------------------- #
# 观测者
# --------------------------------------------------------------------------- #
def test_observer_retries_with_narrower_task_when_counts_are_unusable():
    instructions: list[str] = []

    def observe(request):
        instructions.append(request.instruction)
        if len(instructions) == 1:
            # 第一轮：模型只肯给人数，不肯给分类计数
            return ObserveFramesResult(
                observed=True,
                backend="fake",
                observations=[
                    ObservationRecord(
                        asset_ref="frame-0",
                        timestamp_ms=0,
                        visible_person_count=30,
                        label_counts={},
                    )
                ],
            )
        return ObserveFramesResult(
            observed=True,
            backend="fake",
            observations=[
                ObservationRecord(
                    asset_ref="frame-0",
                    timestamp_ms=0,
                    visible_person_count=30,
                    label_counts={"raise_hand": 4},
                )
            ],
        )

    agent = ObserverAgent(observe)
    outcome = agent.run("观察课堂", {"frames": [("frame-0", 0)], "workspace_id": "w"})

    assert outcome.stop_reason == "satisfied"
    assert len(outcome.rounds) == 2
    assert outcome.rounds[0].ok is False
    # 第二轮必须真的换了任务：既要把上一轮被拒的原因带上，也要给合法形状。
    # （提示词本身用英文——视觉模型对英文 schema 更稳，这里断言行为而不是语言。）
    assert "previous output was rejected" in instructions[1]
    assert "六个标签各出现一次" not in instructions[1]
    assert instructions[0] != instructions[1]


def test_observer_rejects_inconsistent_counts():
    def observe(_request):
        return ObserveFramesResult(
            observed=True,
            backend="fake",
            observations=[
                ObservationRecord(
                    asset_ref="frame-0",
                    timestamp_ms=0,
                    # 可见 10 人，却报了 12 只手 —— 自相矛盾，不能当通过
                    visible_person_count=10,
                    label_counts={"raise_hand": 12},
                )
            ],
        )

    outcome = ObserverAgent(observe).run("观察", {"frames": [("frame-0", 0)]})
    assert outcome.stop_reason == "budget"
    assert any("超过可见人数" in round_.note for round_ in outcome.rounds)


def test_observer_never_treats_missing_observation_as_success():
    def observe(_request):
        return ObserveFramesResult(observed=False, backend="fake", observations=[])

    outcome = ObserverAgent(observe).run("观察", {"frames": [("frame-0", 0)]})
    assert outcome.stop_reason == "budget"
    assert all(not round_.ok for round_ in outcome.rounds)


# --------------------------------------------------------------------------- #
# 计算者
# --------------------------------------------------------------------------- #
def test_calculator_is_rejected_when_the_model_smuggles_a_number():
    called: list[object] = []

    def compute(request):
        called.append(request)
        return _result()

    agent = CalculatorAgent(
        compute,
        decide_with_model=lambda _prompt: (
            '{"action":"compute_metrics","args":{"metrics":["participation"],"denominator":30}}'
        ),
    )
    outcome = agent.run("算指标", {"structured_payload": {"frames": []}})

    assert outcome.stop_reason == "rejected"
    # 关键：数字被拒时，工具根本没被调用。
    assert called == []
    assert "不能提供数值" in outcome.rounds[0].note


def test_calculator_is_rejected_for_unknown_metric_names():
    agent = CalculatorAgent(
        lambda request: _result(),
        decide_with_model=lambda _prompt: (
            '{"action":"compute_metrics","args":{"metrics":["focus"]}}'
        ),
    )
    outcome = agent.run("算指标", {"structured_payload": {"frames": []}})
    assert outcome.stop_reason == "rejected"
    assert "枚举" in outcome.rounds[0].note


def test_calculator_refuses_to_compute_without_input():
    agent = CalculatorAgent(lambda request: _result())
    outcome = agent.run("算指标", {})
    assert outcome.stop_reason == "budget"
    assert any("没有结构化输入" in round_.note for round_ in outcome.rounds)


def test_calculator_accepts_a_legal_plan_and_stops():
    def compute(request):
        assert request.structured_payload is not None
        return _result()

    agent = CalculatorAgent(
        compute,
        decide_with_model=lambda _prompt: (
            '{"action":"compute_metrics","args":{"metrics":["participation","interaction"]},'
            '"why":"六标签只能支撑覆盖下界"}'
        ),
    )
    outcome = agent.run("算指标", {"structured_payload": {"frames": [{"frame_id": "f"}]}})
    assert outcome.stop_reason == "satisfied"
    assert outcome.rounds[0].why == "六标签只能支撑覆盖下界"


# --------------------------------------------------------------------------- #
# 表述者
# --------------------------------------------------------------------------- #
def test_narrator_rewrites_when_draft_has_untraceable_numbers():
    drafts = iter(["全班 87% 的学生在专注听讲。", "观察到 4 人举手，占 13.3%。"])

    def narrate(request):
        return NarrateReportResult(drafted=True, narrator="fake", draft=next(drafts))

    agent = NarratorAgent(narrate)
    outcome = agent.run(
        "写结论",
        {
            "analysis_result": {"metrics": {"interaction": 13.3}},
            "evidence_texts": ["观察到 4 人举手"],
        },
    )

    assert outcome.stop_reason == "satisfied"
    assert len(outcome.rounds) == 2
    assert "无法溯源" in outcome.rounds[0].note


def test_narrator_stops_and_defers_to_the_gate_when_rewrite_also_fails():
    def narrate(_request):
        return NarrateReportResult(drafted=True, narrator="fake", draft="参与度高达 91%。")

    agent = NarratorAgent(narrate)
    outcome = agent.run("写结论", {"analysis_result": {"metrics": {}}, "evidence_texts": []})

    # 它不会为了“通过”而删掉自己的判断，也不会假装通过；停下来交给门。
    assert outcome.stop_reason == "budget"
    assert all(not round_.ok for round_ in outcome.rounds)


# --------------------------------------------------------------------------- #
# 输入整理
# --------------------------------------------------------------------------- #
def test_payload_keeps_focus_as_unknown_not_zero():
    payload = observation_payload(
        [
            ObservationRecord(
                asset_ref="f0",
                timestamp_ms=0,
                visible_person_count=30,
                label_counts={"raise_hand": 4, "reading_or_writing_visible": 20},
            )
        ],
        mode="image",
    )

    frame = payload["frames"][0]
    assert frame["student_behaviors"]["hand_raised"] == 4
    assert frame["student_behaviors"]["head_down_reading_or_writing"] == 20
    # 六标签里没有「专注」，所以必须是未知；写 0 会变成「测了，没人专注」。
    assert frame["student_behaviors"]["focused"] is None


@pytest.mark.parametrize("missing", ["frames"])
def test_payload_without_frames_is_empty(missing):
    payload = observation_payload([], mode="video")
    assert payload[missing] == []

# --------------------------------------------------------------------------- #
# 生产链路共用的策略函数
# --------------------------------------------------------------------------- #
def test_frame_retry_policy_retries_partial_failure_once():
    should, note = frame_retry_policy(failed=2, total=5)
    assert should is True
    assert "2/5" in note


def test_frame_retry_policy_does_not_retry_total_failure():
    """全失败是系统性问题：重试只会白烧一次模型调用，还会掩盖真实原因。"""

    should, note = frame_retry_policy(failed=3, total=3)
    assert should is False
    assert "全部失败" in note


def test_frame_retry_policy_is_noop_when_nothing_failed():
    should, _note = frame_retry_policy(failed=0, total=3)
    assert should is False


def test_metrics_self_check_flags_zero_without_evidence():
    ok, note = metrics_self_check(
        {"summary": {"metrics": {"participation": 0, "interaction": None}}}, []
    )
    assert ok is False
    assert "疑似把缺失写成了 0" in note


def test_metrics_self_check_accepts_metrics_with_evidence():
    ok, note = metrics_self_check(
        {"summary": {"metrics": {"participation": 71.4}}}, ["E-1"]
    )
    assert ok is True
    assert "证据 1 条" in note