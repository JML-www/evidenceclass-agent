"""GLM 适配器的方言、能力守卫与出境拦截。

这些用例**不发任何真实网络请求**：注入一个假的 Chat Completions 客户端，
断言的是「我们送出去的请求长什么样」。这一点很关键——智谱的接口与 OpenAI
不完全一致，而差异只有四条（见 packages/model_gateway/glm.py 的模块说明），
四条里任何一条写错都会让**每一次**调用失败。所以它们值得被逐条钉住。
"""

from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace

import pytest

from packages.model_gateway.contracts import (
    ChatMessage,
    ChatRequest,
    InvocationContext,
    VisionRequest,
)
from packages.model_gateway.egress import EgressDenied
from packages.model_gateway.errors import CapabilityUnavailableError
from packages.model_gateway.fake import FakeModelGateway
from packages.model_gateway.glm import (
    GlmAdapter,
    _strip_reasoning,
    free_pricing,
)
from packages.model_gateway.raw_responses import InMemoryRawResponseSink


@pytest.fixture(autouse=True)
def _allow_external_egress(monkeypatch):
    """本文件验证的是适配器与 Provider 的交互，不是出境策略。

    默认策略 local_only 会把调用全部拦下，因此显式放开；出境拦截本身由
    ``test_external_calls_are_blocked_under_local_only_policy`` 单独覆盖。
    """

    monkeypatch.setenv("EVIDENCECLASS_EGRESS_POLICY", "media_external_allowed")


class StubCompletions:
    def __init__(self, content: str) -> None:
        self.content = content
        self.kwargs: dict | None = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        message = SimpleNamespace(content=self.content, refusal=None, reasoning_content="思考中")
        choice = SimpleNamespace(message=message, finish_reason="stop")
        usage = SimpleNamespace(prompt_tokens=120, completion_tokens=40)
        return SimpleNamespace(
            choices=[choice],
            usage=usage,
            model="glm-echoed-revision",
            id="glm-request-1",
            model_dump_json=lambda: json.dumps({"id": "glm-request-1"}),
        )


def _adapter(
    content: str,
    *,
    capability: str = "text",
    model: str = "glm-4.7-flash",
    pricing=None,
    max_output_tokens: int | None = None,
):
    completions = StubCompletions(content)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    adapter = GlmAdapter(
        api_key="test-only",
        model=model,
        capability=capability,  # type: ignore[arg-type]
        raw_response_sink=InMemoryRawResponseSink(),
        client=client,
        pricing=pricing,
        max_output_tokens=max_output_tokens,
    )
    return adapter, completions


def _context(max_output_tokens: int = 256) -> InvocationContext:
    return InvocationContext(
        prompt_version="prompt.v1",
        config_version="config.v1",
        timeout_seconds=10.0,
        max_output_tokens=max_output_tokens,
    )


def _chat_request(schema: dict | None = None) -> ChatRequest:
    return ChatRequest(
        messages=[ChatMessage(role="user", content="这间教室发生了什么？")],
        response_schema=schema
        or {"type": "object", "properties": {"answer": {"type": "string"}}},
        context=_context(),
    )


def _chat_request_with_tokens(max_output_tokens: int) -> ChatRequest:
    """指定输出上限的问答请求，用来验证夹紧行为。"""

    return ChatRequest(
        messages=[ChatMessage(role="user", content="这间教室发生了什么？")],
        response_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
        context=_context(max_output_tokens),
    )


# --------------------------------------------------------------- 四条方言差异


def test_uses_max_tokens_not_max_completion_tokens():
    """差异 1：GLM 用 ``max_tokens``，不收 OpenAI 的 ``max_completion_tokens``。"""

    adapter, completions = _adapter('{"answer":"ok"}')
    adapter.chat(_chat_request())

    assert completions.kwargs is not None
    assert completions.kwargs["max_tokens"] == 256
    assert "max_completion_tokens" not in completions.kwargs


def test_uses_json_object_mode_and_puts_the_schema_in_the_prompt():
    """差异 2：GLM 只支持 ``json_object``，不替我们强制字段。

    因此 Schema 原文必须进提示词——这是「能拿到合法 JSON」的唯一保障，
    剩下的字段完整性由我们自己的 model_validate 兜底。
    """

    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    }
    adapter, completions = _adapter('{"answer":"ok"}')
    adapter.chat(_chat_request(schema))

    assert completions.kwargs is not None
    # 不能出现 OpenAI 的严格模式：GLM 收到它会直接 400。
    assert completions.kwargs["response_format"] == {"type": "json_object"}
    prompt = completions.kwargs["messages"][-1]["content"]
    assert "JSON Schema" in prompt
    assert '"required":["answer"]' in prompt.replace(" ", "")


def test_vision_omits_the_unsupported_detail_field():
    """差异 3：GLM 的图片对象不接受 ``detail``。"""

    vision_json = FakeModelGateway().observe(
        VisionRequest(
            image_refs=["data:image/png;base64,AA=="], instruction="observe", context=_context()
        )
    ).parsed.model_dump_json()
    adapter, completions = _adapter(vision_json, capability="vision", model="glm-4.6v-flash")

    adapter.observe(
        VisionRequest(
            image_refs=["data:image/png;base64,AA=="], instruction="observe", context=_context()
        )
    )

    assert completions.kwargs is not None
    image_part = completions.kwargs["messages"][1]["content"][1]
    assert image_part["type"] == "image_url"
    assert "detail" not in image_part["image_url"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<think>先分析一下画面</think>{\"a\":1}", '{"a":1}'),
        # 被 token 上限截断时思考块没有闭合标签，后面整段都是推理。
        ("<think>分析被截断", ""),
        ('<|begin_of_box|>{"a":1}<|end_of_box|>', '{"a":1}'),
        ("{\"a\":1}", '{"a":1}'),
    ],
)
def test_reasoning_markers_are_stripped_from_the_answer(raw: str, expected: str):
    """差异 4：GLM-4.7 强制思考，正文里可能夹带推理标记。

    不剥掉的话 ``json.loads`` 会失败，而失败原因看起来像「模型不守格式」，
    实际只是多了一段推理文本。
    """

    assert _strip_reasoning(raw) == expected


def test_reasoning_markers_are_stripped_before_json_parsing():
    """端到端：带思考块的响应仍然能被解析成结构化结果。"""

    adapter, _ = _adapter('<think>先想一下</think>{"answer":"观察到的内容"}')
    result = adapter.chat(_chat_request())

    assert result.parsed.structured == {"answer": "观察到的内容"}


# --------------------------------------------------------------- 能力守卫


def test_text_model_refuses_to_observe_frames():
    """纯文本模型被误配到视觉链路时，必须在本地就失败。

    这一类错误的代价很高：如果放行到 Provider，报错来自对方（「模型不支持该
    输入」），排查时很难立刻定位到是**我们的配置**选错了模型。
    """

    adapter, completions = _adapter('{"answer":"ok"}', capability="text")
    with pytest.raises(CapabilityUnavailableError) as excinfo:
        adapter.observe(
            VisionRequest(
                image_refs=["data:image/png;base64,AA=="],
                instruction="observe",
                context=_context(),
            )
        )

    # 关键：连请求都不该发出去。
    assert completions.kwargs is None
    assert "视觉模型" in str(excinfo.value)


def test_vision_model_can_still_answer_plain_text_questions():
    """视觉模型同样能做纯文本对话，不必因为选了它就失去问答能力。"""

    adapter, _ = _adapter('{"answer":"ok"}', capability="vision", model="glm-4.6v-flash")
    result = adapter.chat(_chat_request())
    assert result.parsed.structured == {"answer": "ok"}


# --------------------------------------------------------------- 出境与记账


def test_external_calls_are_blocked_under_local_only_policy(monkeypatch):
    """默认策略下 GLM 调用必须被拒绝——课堂影像不能默默发到公网。"""

    monkeypatch.setenv("EVIDENCECLASS_EGRESS_POLICY", "local_only")
    adapter, completions = _adapter('{"answer":"ok"}')

    with pytest.raises(EgressDenied):
        adapter.chat(_chat_request())
    # 被拦下时绝不能真的发出请求。
    assert completions.kwargs is None


def test_provider_is_reported_as_external_and_cost_is_known_zero_for_free_models():
    """Provider 名要能推出「属于出境」，免费档的费用是**已知的 0**。"""

    adapter, completions = _adapter('{"answer":"ok"}', pricing=free_pricing())
    result = adapter.chat(_chat_request())

    assert result.metadata.provider == "zhipu-glm"
    assert result.metadata.usage.cost_usd == 0.0
    assert result.metadata.model == "glm-4.7-flash"
    # 用真实的 Provider 回显作为 revision，便于日后再现同一次调用。
    assert result.metadata.model_revision == "glm-echoed-revision"
    assert result.metadata.provider_request_id == "glm-request-1"


def test_paid_model_reports_unknown_cost_instead_of_zero():
    """付费档不掌握实时价格时应报「未知」，不能报 0。

    把未知写成 0 会让成本报表看起来「免费」，而这个数字会直接影响选型决策。
    """

    adapter, _ = _adapter('{"answer":"ok"}', model="glm-4.7")
    result = adapter.chat(_chat_request())
    assert result.metadata.usage.cost_usd is None


# --------------------------------------------------------------- 压图


def test_large_frame_is_downscaled_before_it_is_sent():
    """1080p 的 PNG 帧必须压过再发：原图 base64 体积容易触到 Provider 上限。"""

    import math
    import random

    from PIL import Image

    width, height = 1920, 1080
    image = Image.new("RGB", (width, height))
    pixels = image.load()
    random.seed(11)
    for y in range(height):
        for x in range(0, width, 2):
            base = int(120 + 60 * math.sin(x / 180) + 40 * math.cos(y / 140))
            noise = random.randint(-14, 14)
            color = (
                max(0, min(255, base + noise)),
                max(0, min(255, base - 8 + noise)),
                max(0, min(255, base - 24 + noise)),
            )
            pixels[x, y] = color
            if x + 1 < width:
                pixels[x + 1, y] = color
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    original = buffer.getvalue()
    uri = "data:image/png;base64," + base64.b64encode(original).decode("ascii")

    vision_json = FakeModelGateway().observe(
        VisionRequest(image_refs=[uri], instruction="observe", context=_context())
    ).parsed.model_dump_json()
    adapter, completions = _adapter(vision_json, capability="vision", model="glm-4.6v-flash")
    adapter.observe(VisionRequest(image_refs=[uri], instruction="observe", context=_context()))

    assert completions.kwargs is not None
    sent = completions.kwargs["messages"][1]["content"][1]["image_url"]["url"]
    assert sent.startswith("data:image/jpeg;base64,"), "大图应当被重编码为 JPEG"
    assert len(sent) < len(uri) / 2, f"压缩不明显：{len(uri)} -> {len(sent)}"


def test_non_data_reference_is_passed_through_untouched():
    """http(s) 地址与坏数据不做任何处理——压图是优化，不是功能。"""

    from packages.model_gateway.glm import _downscale_data_uri

    assert (
        _downscale_data_uri("https://example.invalid/frame.png", 1280)
        == "https://example.invalid/frame.png"
    )
    broken = "data:image/png;base64,!!!not-base64!!!"
    assert _downscale_data_uri(broken, 1280) == broken


def test_vision_observation_contract_is_still_enforced():
    """GLM 不替我们强制 Schema，所以语义校验必须由我们自己扛住。

    GLM 的 ``json_object`` 模式只保证「是 JSON」，不保证字段符合契约。
    因此一条「行为计数超过可见人数」的观察必须在这里被拒——这是适配器与
    业务之间那道确定性边界，也是本平台区别于「让大模型随便说说」的地方。
    """

    from packages.model_gateway.errors import SemanticValidationError

    out_of_bounds = json.dumps(
        {
            "observation": {
                "frame_id": "f1",
                "visible_student_count": 1,
                "focused": 9,  # 只有 1 个可见学生，却有 9 个专注
                "head_down_reading_or_writing": 0,
                "hand_raised": 0,
                "discussion": 0,
                "distracted": 0,
                "teacher": {
                    "teaching": False,
                    "blackboard_writing": False,
                    "patrolling": False,
                    "questioning": False,
                    "organizing_discussion": False,
                    "guiding_students": False,
                    "using_slides": False,
                },
                "evidence": ["观察"],
                "limitations": ["单帧"],
            }
        },
        ensure_ascii=False,
    )

    adapter, _ = _adapter(out_of_bounds, capability="vision", model="glm-4v-flash")
    with pytest.raises(SemanticValidationError):
        adapter.observe(
            VisionRequest(
                image_refs=["data:image/png;base64,AA=="],
                instruction="observe",
                context=_context(),
            )
        )


# --------------------------------------------------------------- 实测得出的修正


def test_max_tokens_is_clamped_to_the_model_hard_limit():
    """请求的输出上限必须夹到模型允许的范围内。

    实测 ``glm-4v-flash`` 只接受 ``max_tokens`` 在 ``[1, 1024]``，超了直接 400
    （错误码 1210）。而调用方（worker）固定请求 1024~2048，只要有人把参数调大，
    整条视觉链路就会因为一个纯参数问题全线失败。
    """

    # 请求 2048（超过上限）-> 夹到 1024
    adapter, completions = _adapter(
        '{"answer":"ok"}', capability="vision", model="glm-4v-flash", max_output_tokens=1_024
    )
    adapter.chat(_chat_request_with_tokens(2_048))
    assert completions.kwargs is not None
    assert completions.kwargs["max_tokens"] == 1_024

    # 请求 256（低于上限）-> 原样保留。夹紧只往下，不放大。
    small, small_completions = _adapter(
        '{"answer":"ok"}', capability="vision", model="glm-4v-flash", max_output_tokens=1_024
    )
    small.chat(_chat_request_with_tokens(256))
    assert small_completions.kwargs is not None
    assert small_completions.kwargs["max_tokens"] == 256


def test_unknown_limit_forwards_the_requested_value_unchanged():
    """上限未知时不要凭猜测砍输出。

    砍多了会把模型的话截断在句子中间，而那看起来像「模型输出不完整」，
    与真实原因（我们自己传了个过小的值）完全对不上。
    """

    adapter, completions = _adapter('{"answer":"ok"}')
    adapter.chat(_chat_request())
    assert completions.kwargs is not None
    assert completions.kwargs["max_tokens"] == 256


def test_schema_is_inlined_before_it_reaches_the_model():
    """Schema 必须先内联：GLM 不解析 ``$ref``。

    Pydantic 用 ``$defs`` + ``$ref`` 表达嵌套，而 GLM 的 ``json_object`` 模式
    只把提示词里的文本当参考。实测不内联时模型会把顶层字段读进子对象里，
    输出「内容正确但结构错误」，被契约判死。
    """

    from packages.model_gateway.contracts import VisionOutput
    from packages.model_gateway.glm import _inline_schema_refs

    flat = _inline_schema_refs(VisionOutput.model_json_schema())
    assert "$defs" not in flat
    assert "$ref" not in json.dumps(flat)
    # 顶层与子层都不能丢，否则模型会自己发明结构。
    assert sorted(flat["properties"]) == ["observation", "regions"]
    assert "regions" not in flat["properties"]["observation"]["properties"]
    assert "teacher" in flat["properties"]["observation"]["properties"]


def test_vision_prompt_carries_a_filled_example():
    """视觉请求要附一份填写示例，而不只是 Schema。

    两层嵌套的契约光靠 Schema 描述，模型会反复把字段放错层级——示例能直接
    消掉这个歧义。问答契约是扁平的，不需要示例。
    """

    from packages.model_gateway.contracts import vision_output_example

    # 用契约自带的示例当桩回复：既能跑通校验，也顺带证明示例是合法的。
    example = vision_output_example()
    adapter, completions = _adapter(example, capability="vision", model="glm-4v-flash")
    adapter.observe(
        VisionRequest(
            image_refs=["data:image/png;base64,AA=="],
            instruction="observe",
            context=_context(),
        )
    )
    assert completions.kwargs is not None
    prompt = completions.kwargs["messages"][-1]["content"]
    assert "示例" in prompt
    assert '"observation"' in prompt
    # 必须明确要求替换数值，否则模型会把示例里的占位数字当答案抄回去。
    assert "替换" in prompt
    assert example in prompt

    # 扁平契约不带示例，避免提示词无谓变长。
    text_adapter, chat_completions = _adapter('{"answer":"ok"}')
    text_adapter.chat(_chat_request())
    assert chat_completions.kwargs is not None
    assert "填写示例" not in chat_completions.kwargs["messages"][-1]["content"]


def test_duplicate_region_ids_are_dropped_before_validation():
    """重复的 ``region_id`` 在进入契约校验前被丢弃（保留第一条）。

    实测 ``glm-4.6v-flash`` 会在同一区域上重复输出内容完全相同的估计，于是
    整帧观察被契约拒掉，尽管实质内容是对的。区域唯一性**无法用 JSON Schema
    表达**，而 GLM 又不执行任何 Schema 校验，所以只能在适配器这一层丢弃冗余。

    这不是发明内容：被丢掉的项与保留项键值完全相同。
    """

    from packages.model_gateway.glm import GlmAdapter

    adapter, _ = _adapter("{}", capability="vision", model="glm-4v-flash")
    assert isinstance(adapter, GlmAdapter)

    payload = {
        "observation": {"frame_id": "f1"},
        "regions": [
            {"region_id": "front", "visibility": "visible"},
            {"region_id": "front", "visibility": "visible"},
            {"region_id": "middle", "visibility": "visible"},
        ],
    }
    normalized = adapter._normalize_payload(payload)
    assert [item["region_id"] for item in normalized["regions"]] == ["front", "middle"]
    # 原始字典不被就地修改。
    assert len(payload["regions"]) == 3


def test_vision_example_stays_valid_against_the_contract():
    """填写示例必须始终是一个合法且完整的 ``VisionOutput``。

    示例是提示词的一部分，模型会照抄它的结构。它一旦与契约脱节（少个字段、
    字段名写错、层级放错），模型就会照着错的样板输出，而失败会表现为
    「模型不守格式」——排查方向完全错了。所以用契约本身校验它。
    """

    from packages.model_gateway.contracts import VisionOutput, vision_output_example

    parsed = VisionOutput.model_validate(json.loads(vision_output_example()))
    # 示例必须把每个 required 字段都写全，否则模型会跟着省略。
    observation = parsed.observation
    for field in (
        "frame_id",
        "visible_student_count",
        "focused",
        "head_down_reading_or_writing",
        "hand_raised",
        "discussion",
        "distracted",
        "evidence",
        "limitations",
    ):
        assert field in observation.model_dump(), f"示例缺少必填字段 {field}"
    # 这两个字段最容易漏：evidence/limitations 都要求至少一条。
    assert observation.evidence and observation.limitations


def test_normalization_leaves_clean_payloads_untouched():
    """没有重复项时不要改动载荷——归一化只在必要时发生。"""

    adapter, _ = _adapter("{}", capability="vision", model="glm-4v-flash")

    clean = {"observation": {}, "regions": [{"region_id": "front"}]}
    assert adapter._normalize_payload(clean) is clean

    # 没有 regions 字段（可选）时同样原样返回。
    without = {"observation": {}}
    assert adapter._normalize_payload(without) is without
