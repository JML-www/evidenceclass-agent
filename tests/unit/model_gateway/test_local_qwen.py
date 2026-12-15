import json
from contextlib import nullcontext

import pytest

from packages.model_gateway.contracts import InvocationContext, VisionRequest
from packages.model_gateway.errors import SemanticValidationError
from packages.model_gateway.fake import FakeModelGateway
from packages.model_gateway.local_qwen import LocalQwen35Adapter, _extract_json_object
from packages.model_gateway.raw_responses import InMemoryRawResponseSink


class FakeTensor:
    def __init__(self, length):
        self.shape = (1, length)

    def __getitem__(self, key):
        _rows, columns = key
        start = columns.start or 0
        return FakeTensor(max(0, self.shape[-1] - start))


class FakeBatch(dict):
    def to(self, _device):
        return self


class StubProcessor:
    def __init__(self, output):
        self.output = output
        self.messages = None

    def apply_chat_template(self, messages, **_kwargs):
        self.messages = messages
        return FakeBatch(input_ids=FakeTensor(4))

    def batch_decode(self, _tokens, **_kwargs):
        return [self.output]


class StubModel:
    device = "cpu"

    def generate(self, **_kwargs):
        return FakeTensor(7)


class StubTorch:
    @staticmethod
    def inference_mode():
        return nullcontext()


class RecordingModel(StubModel):
    """记录每次 generate 的参数，用来确认采样参数确实传下去了。"""

    def __init__(self):
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return FakeTensor(7)


class SequenceProcessor(StubProcessor):
    """按调用顺序返回不同输出，用来验证「首次失败 → 重试成功」。"""

    def __init__(self, outputs):
        super().__init__(outputs[0])
        self._outputs = list(outputs)
        self._index = 0

    def batch_decode(self, _tokens, **_kwargs):
        value = self._outputs[min(self._index, len(self._outputs) - 1)]
        self._index += 1
        return [value]


def _model_dir(tmp_path):
    model_path = tmp_path / "Qwen3.5-0.8B"
    model_path.mkdir()
    (model_path / "config.json").write_text('{"model_type":"qwen3_5"}', encoding="utf-8")
    return model_path


def _request():
    return VisionRequest(
        image_refs=["data:image/png;base64,AAAA"],
        instruction="observe only synthetic markers",
        context=InvocationContext(
            prompt_version="local-qwen-temporary.v1",
            config_version="local-qwen-test.v1",
            timeout_seconds=2.0,
            max_output_tokens=64,
        ),
    )


# 模型陷入重复循环被 token 上限截断的典型形态：limitations 已经输出，
# evidence 写了一半。旧实现在这里丢掉整帧；现在应能抢救出可用观察。
_TRUNCATED_REPLY = (
    '{"observation":{"frame_id":"frame-1","visible_student_count":18,'
    '"focused":1,"head_down_reading_or_writing":2,"hand_raised":0,"discussion":0,'
    '"distracted":1,"teacher":{"teaching":true,"blackboard_writing":false,'
    '"patrolling":false,"questioning":false,"organizing_discussion":false,'
    '"guiding_students":false,"using_slides":false},'
    '"limitations":["只能看到一帧，无法判断整节课"],'
    '"evidence":["教师站在讲台前","学生低头书写","第三排有学生转头'
)


def test_extract_json_object_accepts_prose_and_fences_and_truncation():
    assert _extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert _extract_json_object('Here is the result:\n{"a": 1}\nHope this helps.') == {"a": 1}
    assert _extract_json_object('```json\n{"a": 1}') == {"a": 1}
    assert _extract_json_object('{"a": [1, 2, "three') == {"a": [1, 2]}


def test_extract_json_object_rejects_text_without_an_object():
    with pytest.raises(json.JSONDecodeError):
        _extract_json_object("The image shows a classroom.")


def test_local_qwen_recovers_a_reply_truncated_by_the_token_limit(tmp_path):
    adapter = LocalQwen35Adapter(
        model_path=_model_dir(tmp_path),
        raw_response_sink=InMemoryRawResponseSink(),
        model=StubModel(),
        processor=StubProcessor(_TRUNCATED_REPLY),
        torch_module=StubTorch(),
    )
    observation = adapter.observe(_request()).parsed.observation
    assert observation.limitations == ["只能看到一帧，无法判断整节课"]
    # 被截断的第三条证据是半句话，必须丢掉而不是补全——不能替模型编内容。
    assert observation.evidence == ["教师站在讲台前", "学生低头书写"]


def test_local_qwen_retries_once_when_the_first_reply_is_unusable(tmp_path):
    valid = (
        FakeModelGateway()
        .observe(
            VisionRequest(
                image_refs=["fixture://image"],
                instruction="synthetic",
                context=InvocationContext(
                    prompt_version="p.v1",
                    config_version="c.v1",
                    timeout_seconds=2.0,
                    max_output_tokens=64,
                ),
            )
        )
        .parsed.model_dump_json()
    )
    processor = SequenceProcessor(["I cannot help with that.", valid])
    model = RecordingModel()
    adapter = LocalQwen35Adapter(
        model_path=_model_dir(tmp_path),
        raw_response_sink=InMemoryRawResponseSink(),
        model=model,
        processor=processor,
        torch_module=StubTorch(),
    )
    result = adapter.observe(_request())
    assert result.parsed.observation.visible_student_count == 18
    assert len(model.calls) == 2, "首次不可用时应重试一次"
    # 重试那次的提示词要带上纠正说明。
    retry_prompt = processor.messages[0]["content"][-1]["text"]
    assert "previous reply was unusable" in retry_prompt


def test_local_qwen_gives_up_after_the_retry(tmp_path):
    model = RecordingModel()
    adapter = LocalQwen35Adapter(
        model_path=_model_dir(tmp_path),
        raw_response_sink=InMemoryRawResponseSink(),
        model=model,
        processor=StubProcessor("no json here at all"),
        torch_module=StubTorch(),
    )
    with pytest.raises(SemanticValidationError):
        adapter.observe(_request())
    assert len(model.calls) == 2, "重试后仍不可用就应放弃，不能无限重试"


def test_local_qwen_asks_for_repetition_penalty_and_prints_limitations_first(tmp_path):
    model = RecordingModel()
    processor = StubProcessor(_TRUNCATED_REPLY)
    adapter = LocalQwen35Adapter(
        model_path=_model_dir(tmp_path),
        raw_response_sink=InMemoryRawResponseSink(),
        model=model,
        processor=processor,
        torch_module=StubTorch(),
    )
    adapter.observe(_request())
    kwargs = model.calls[0]
    assert kwargs["repetition_penalty"] > 1.0, "贪心解码必须配重复惩罚，否则会陷入重复循环"
    assert kwargs["do_sample"] is False, "评测要求可复现，不能改成采样"
    prompt = processor.messages[0]["content"][-1]["text"]
    assert prompt.index('"limitations"') < prompt.index('"evidence"'), (
        "limitations 必须排在 evidence 前面，否则被截断时会把必需的安全声明挤掉"
    )


def test_local_qwen_is_optional_temporary_adapter_with_same_vision_contract(tmp_path):
    model_path = tmp_path / "Qwen3.5-0.8B"
    model_path.mkdir()
    (model_path / "config.json").write_text('{"model_type":"qwen3_5"}', encoding="utf-8")
    expected = (
        FakeModelGateway()
        .observe(
            VisionRequest(
                image_refs=["fixture://image"],
                instruction="synthetic",
                context=InvocationContext(
                    prompt_version="p.v1",
                    config_version="c.v1",
                    timeout_seconds=2.0,
                    max_output_tokens=64,
                ),
            )
        )
        .parsed
    )
    processor = StubProcessor(expected.model_dump_json())
    sink = InMemoryRawResponseSink()
    adapter = LocalQwen35Adapter(
        model_path=model_path,
        raw_response_sink=sink,
        model=StubModel(),
        processor=processor,
        torch_module=StubTorch(),
    )
    result = adapter.observe(
        VisionRequest(
            image_refs=["data:image/png;base64,AAAA"],
            instruction="observe only synthetic markers",
            context=InvocationContext(
                prompt_version="local-qwen-temporary.v1",
                config_version="local-qwen-test.v1",
                timeout_seconds=2.0,
                max_output_tokens=64,
            ),
        )
    )
    assert result.metadata.provider == "local-qwen-temporary"
    assert result.metadata.model == "Qwen3.5-0.8B"
    assert result.metadata.usage.input_tokens == 4
    assert result.metadata.usage.output_tokens == 3
    assert result.metadata.usage.cost_usd == 0.0
    assert result.parsed.observation.visible_student_count == 18
    assert processor.messages[0]["content"][0]["type"] == "image"
    assert "Omit the optional regions property" in processor.messages[0]["content"][-1]["text"]
    assert result.metadata.raw_response_ref in sink.objects


def test_local_qwen_accepts_json_markdown_fence(tmp_path):
    model_path = tmp_path / "Qwen3.5-0.8B"
    model_path.mkdir()
    (model_path / "config.json").write_text('{"model_type":"qwen3_5"}', encoding="utf-8")
    expected = (
        FakeModelGateway()
        .observe(
            VisionRequest(
                image_refs=["fixture://image"],
                instruction="synthetic",
                context=InvocationContext(
                    prompt_version="p.v1",
                    config_version="c.v1",
                    timeout_seconds=2.0,
                    max_output_tokens=64,
                ),
            )
        )
        .parsed
    )
    processor = StubProcessor(f"```json\n{expected.model_dump_json()}\n```")
    adapter = LocalQwen35Adapter(
        model_path=model_path,
        raw_response_sink=InMemoryRawResponseSink(),
        model=StubModel(),
        processor=processor,
        torch_module=StubTorch(),
    )
    result = adapter.observe(
        VisionRequest(
            image_refs=["data:image/png;base64,AAAA"],
            instruction="observe only synthetic markers",
            context=InvocationContext(
                prompt_version="local-qwen-temporary.v1",
                config_version="local-qwen-test.v1",
                timeout_seconds=2.0,
                max_output_tokens=64,
            ),
        )
    )
    assert result.parsed.observation.visible_student_count == 18
