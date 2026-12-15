"""模型目录的行为契约。

目录是全系统「有哪些模型可用」的唯一事实来源：前端下拉、后端校验、网关装配
都读它。因此它出错的方式很具体——不是崩，而是**悄悄选错模型**：
把纯文本模型配到视觉链路、把已下线的模型列在界面上冒充可用。
这些用例锁住的正是这两类。
"""

from __future__ import annotations

import pytest

from packages.model_gateway.catalog import (
    DEFAULT_TEXT_MODEL,
    DEFAULT_VISION_MODEL,
    TEXT,
    VISION,
    catalog,
    default_for,
    is_free,
    public_view,
    require_selection,
    selectable,
    spec_for,
)


def test_default_models_are_free_and_available():
    """默认模型必须是免费档里真实存在的条目。

    默认值是用户第一次打开界面就会用到的配置，它一旦指向付费模型，
    就等于替用户做了一个他没做过的花钱决定。
    """

    text = default_for(TEXT)
    vision = default_for(VISION)

    assert text.id == DEFAULT_TEXT_MODEL
    assert vision.id == DEFAULT_VISION_MODEL
    assert text.free is True
    assert vision.free is True
    # 默认值必须能在自己的能力下被选出来。
    assert text in selectable(TEXT)
    assert vision in selectable(VISION)


def test_only_free_models_are_selectable():
    """产品约束：**只能用免费模型**。

    这条约束的实现方式是「目录里根本没有付费条目」，而不是一句提示——用户在
    结构上就无法选到会计费的模型。因此这里同时验证两件事：可选的都是免费的，
    以及已知的付费模型 ID 会被拒绝。
    """

    for capability in (TEXT, VISION):
        for spec in selectable(capability):
            assert spec.free is True, f"{spec.id} 出现在可选列表里但不是免费模型"
            assert spec.billing_hint == "", f"免费模型 {spec.id} 不该带计价说明"

    for capability, paid in (
        (TEXT, "glm-4.7"),
        (TEXT, "glm-4.6"),
        (TEXT, "glm-4.5"),
        (VISION, "glm-4.6v"),
        (VISION, "glm-4.5v"),
    ):
        with pytest.raises(ValueError):
            require_selection(capability, paid)


def test_models_that_failed_the_live_probe_are_not_offered():
    """实测不可用的模型不进目录——文档写着免费，不代表真的能用。

    * ``glm-4.5-flash``：平台已官宣下线，实测直接读超时；
    * ``glm-4.1v-thinking-flash``：能把思考块混进正文，且单次约 10 秒。

    把它们留在选择器里，用户会选中一个注定失败或慢到不可用的模型，
    而失败原因来自 Provider，很难一眼看出是「这个模型本身就不该选」。
    """

    for model_id in ("glm-4.5-flash", "glm-4.1v-thinking-flash"):
        assert spec_for(model_id) is None, f"{model_id} 不该出现在目录里"


def test_vision_default_respects_the_probed_max_tokens_cap():
    """视觉默认模型的 ``max_output_tokens`` 必须是实测出来的硬上限。

    实测 ``glm-4v-flash`` 的 ``max_tokens`` 只接受 ``[1, 1024]``，超了直接 400
    （错误码 1210）。这个值会被适配器用来**夹紧**请求，写大了会让整条视觉链路
    因为一个纯参数问题全线失败；写小了会平白截断模型的话。
    """

    spec = default_for(VISION)
    assert spec.max_output_tokens == 1_024


def test_free_text_and_vision_models_are_registered():
    """用户点名要接入的免费模型都在目录里且标为免费。"""

    for model_id in ("glm-4-flash-250414", "glm-4.7-flash"):
        spec = spec_for(model_id, TEXT)
        assert spec is not None, f"{model_id} 不在目录里"
        assert spec.free is True

    for model_id in ("glm-4v-flash", "glm-4.6v-flash"):
        spec = spec_for(model_id, VISION)
        assert spec is not None, f"{model_id} 不在目录里"
        assert spec.free is True


def test_text_models_are_never_offered_as_vision_models():
    """能力必须隔离：纯文本模型不能出现在视觉模型候选里。

    这是最容易犯也最致命的配置错误——它不会在配置时失败，只会在跑任务时
    由 Provider 报「模型不支持该输入」，排查时很难立刻定位到是选错了。
    """

    vision_ids = {item.id for item in selectable(VISION)}
    for text_only in ("glm-4-flash-250414", "glm-4.7-flash"):
        assert text_only not in vision_ids


def test_selecting_a_text_model_for_vision_is_rejected_with_an_actionable_message():
    """选错能力时要报错，且错误信息必须说清「该选什么」。"""

    with pytest.raises(ValueError) as excinfo:
        require_selection(VISION, "glm-4.7-flash")

    message = str(excinfo.value)
    assert "glm-4.7-flash" in message
    assert "视觉" in message
    # 必须给出可执行的下一步，而不是只抛一个类型名。
    assert "glm-4.6v-flash" in message


def test_unknown_model_is_rejected_before_it_reaches_the_provider():
    """手写的模型 ID 要在本地就被拦下。

    否则它会被原样发给 Provider，报错信息是「模型不存在」——排查时完全看不出
    问题出在我们自己的配置上。
    """

    with pytest.raises(ValueError) as excinfo:
        require_selection(TEXT, "glm-99-turbo")
    assert "glm-99-turbo" in str(excinfo.value)


def test_empty_selection_falls_back_to_the_default():
    """未选择（None/空串）回落到默认值，而不是把 None 传下去。"""

    assert require_selection(TEXT, None).id == default_for(TEXT).id
    assert require_selection(TEXT, "").id == default_for(TEXT).id
    assert require_selection(VISION, "   ").id == default_for(VISION).id


def test_local_and_offline_models_are_not_external_but_glm_is():
    """出境判定必须与 egress.py 的白名单一致。

    本地 Qwen 与确定性占位都在本进程内完成推理，数据不出机器；GLM 是公网 API，
    必须走授权。这个属性直接决定课堂影像会不会被发出去，因此钉死。
    """

    assert spec_for("glm-4.7-flash", TEXT).is_external is True
    assert spec_for("glm-4.6v-flash", VISION).is_external is True
    assert spec_for("local-qwen", TEXT).is_external is False
    assert spec_for("offline-deterministic", VISION).is_external is False


def test_every_advertised_free_model_is_consistent_with_its_billing_hint():
    """免费条目不该带付费文案，付费条目必须给出计价提示。"""

    for spec in catalog():
        if spec.free:
            assert spec.billing_hint == "", f"{spec.id} 是免费的不该有计价说明"
        else:
            assert spec.billing_hint, f"{spec.id} 是付费的，必须写明计费口径"


def test_ids_are_unique_per_capability():
    """同一能力下 ID 不能重复——重复会让选择看起来生效了、实际可能选到另一条。"""

    seen: set[tuple[str, str]] = set()
    for spec in catalog():
        key = (spec.capability, spec.id)
        assert key not in seen, f"重复条目：{key}"
        seen.add(key)


def test_public_view_exposes_what_the_picker_needs_and_nothing_private():
    """交给前端的字段必须够用（费用、能力、上下文），且不泄露实现细节。"""

    rows = public_view(VISION)
    assert rows, "视觉模型列表不能为空"
    row = next(item for item in rows if item["id"] == DEFAULT_VISION_MODEL)

    assert set(row) == {
        "id",
        "label",
        "provider",
        "capability",
        "free",
        "external",
        "context_window",
        "max_output_tokens",
        "summary",
        "advisory_concurrency",
        "deprecated",
        "superseded_by",
        "billing_hint",
        "requires_api_key",
        # 自建端点条目的来源标记。它只是「这条来自我填的那个地址」，
        # 不是连接信息——base_url 与 api_key 永远不进入这个对象。
        "endpoint_id",
    }
    # 内置条目不来自任何自建端点，这里必须是 None（而不是空串或某个 UUID）。
    assert row["endpoint_id"] is None
    assert "api_key" not in row
    assert "base_url" not in row
    assert row["free"] is True
    assert row["capability"] == VISION
    assert row["external"] is True


def test_is_free_does_not_promise_free_for_unknown_models():
    """未知 ID 不能返回 True。替一个没核实过的模型承诺免费是危险的。"""

    assert is_free("glm-4.7-flash") is True
    assert is_free("glm-4.7") is False
    assert is_free("some-unknown-model") is False
