"""三智能体装配必须可替换、可检查、不伪造。

这组测试守的是架构层面的三件事：

* 三个角色都必须在装配里出现，缺一个不能装作装好了（``sequence_guard``）；
* 换观测者/换表述者不改图、不改注册表——这是「可替换」的实际含义；
* 未提供组件时落到显式空实现，绝不用假数据填坑。
"""

import pytest

from packages.agent_runtime.architecture import (
    CALCULATOR,
    CONTRACTS,
    NARRATOR,
    OBSERVER,
    AgentStack,
    Conclusion,
    GeneratorNarrator,
    build_agent_stack,
    contract_for,
    sequence_guard,
)
from packages.agent_runtime.perception_tools import (
    NarrateReportRequest,
    NullNarrator,
    NullObservationBackend,
    ObserveFramesRequest,
)


# --------------------------------------------------------------------------- #
# 契约本身
# --------------------------------------------------------------------------- #
def test_every_contract_states_its_number_permissions():
    """权限边界必须显式写出来，否则「谁能写数字」只能靠读代码猜。"""

    for contract in CONTRACTS:
        assert contract.forbidden, f"{contract.name} must declare what it may not do"

    assert contract_for(OBSERVER).may_write_numbers is False
    assert contract_for(CALCULATOR).may_write_numbers is True
    assert contract_for(NARRATOR).may_write_numbers is False
    # 计算者是唯一不调模型的角色——这正是它可信的原因。
    assert contract_for(CALCULATOR).may_call_model is False


def test_unknown_role_is_rejected():
    with pytest.raises(KeyError):
        contract_for("orchestrator")


# --------------------------------------------------------------------------- #
# 装配
# --------------------------------------------------------------------------- #
def test_default_stack_binds_explicit_empty_implementations():
    stack = build_agent_stack()

    assert isinstance(stack.observer, NullObservationBackend)
    assert isinstance(stack.narrator, NullNarrator)
    # 空实现必须「什么都不产出」：观测返回 observed=False，表述不产草稿。
    observation = stack.observer.observe_frames(
        ObserveFramesRequest(frames=[("frame-1", 0)], instruction="")
    )
    assert observation.observed is False
    assert observation.observations == []


def test_stack_registers_every_agent_action_as_a_tool():
    stack = build_agent_stack()

    names = set(stack.tools.names())
    assert {"observe_frames", "compute_metrics", "narrate_report", "verify_claims"} <= names


def test_describe_reports_who_is_actually_wired():
    """装配快照要能回答「这次到底用了谁」，而不是复述文档。"""

    described = build_agent_stack().describe()

    roles = [item["role"] for item in described]
    assert roles == [OBSERVER, CALCULATOR, NARRATOR]
    assert all(item["implementation"] for item in described)


def test_sequence_guard_rejects_an_incomplete_stack():
    with pytest.raises(ValueError, match="missing roles"):
        sequence_guard([OBSERVER, CALCULATOR])


def test_sequence_guard_accepts_a_complete_stack():
    sequence_guard([OBSERVER, CALCULATOR, NARRATOR])


# --------------------------------------------------------------------------- #
# 扩展点：科研结论生成方法
# --------------------------------------------------------------------------- #
class _RecordingGenerator:
    name = "research-method"

    def __init__(self):
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        return Conclusion(
            text="后排有两名学生站立。",
            evidence_ids=[item.evidence_id for item in request.evidence],
            metric_keys=[],
            limitations=["样本为单帧"],
        )


def test_generator_is_reachable_through_the_narrator_protocol():
    """你的方法只实现一个 generate，其余全部复用现有链路。"""

    generator = _RecordingGenerator()
    narrator = GeneratorNarrator(generator)

    result = narrator.narrate(
        NarrateReportRequest(
            mode="video",
            analysis_result={"focus": None, "visible_person_count": 12.0},
            evidence_ids=["E-1"],
            instruction="写一段结论",
        )
    )

    assert result.drafted is True
    assert result.narrator == "generator:research-method"
    assert result.draft == "后排有两名学生站立。"
    # 只把标量指标交给表述者，嵌套结构不传——避免它引用口径不同的中间值。
    assert generator.requests[0].metrics == {"visible_person_count": 12.0}
    assert generator.requests[0].instruction == "写一段结论"
    assert result.limitations == ["样本为单帧"]


def test_empty_conclusion_is_reported_as_not_drafted():
    class _Empty:
        name = "empty"

        def generate(self, request):
            return Conclusion(text="")

    result = GeneratorNarrator(_Empty()).narrate(
        NarrateReportRequest(mode="image", analysis_result={"a": 1.0}, evidence_ids=[])
    )

    assert result.drafted is False
    assert result.draft is None


def test_generator_wins_over_an_explicit_narrator():
    """二选一时以 generator 为准，避免「传了两个」导致静默用错一个。"""

    class _N:
        name = "explicit-narrator"

        def narrate(self, request):  # pragma: no cover - must not be called
            raise AssertionError("explicit narrator should not win")

    stack = build_agent_stack(narrator=_N(), generator=_RecordingGenerator())

    assert isinstance(stack, AgentStack)
    assert stack.narrator.name == "generator:research-method"
