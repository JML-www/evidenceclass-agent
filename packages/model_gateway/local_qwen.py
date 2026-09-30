"""Optional local Qwen3.5 adapter used only for temporary phase-4 functional proof."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from time import perf_counter
from typing import Any

from pydantic import ValidationError

from .contracts import (
    ChatOutput,
    ChatRequest,
    ChatResult,
    InvocationContext,
    InvocationMetadata,
    ModelUsage,
    StructuredVisionOutput,
    StructuredVisionRequest,
    StructuredVisionResult,
    VisionOutput,
    VisionRequest,
    VisionResult,
)
from .errors import SchemaParseError, SemanticValidationError
from .raw_responses import RawResponseSink


class LocalQwen35Adapter:
    """Load a local multimodal checkpoint without making it a core dependency."""

    provider = "local-qwen-temporary"

    def __init__(
        self,
        *,
        model_path: str | Path,
        raw_response_sink: RawResponseSink,
        model: Any | None = None,
        processor: Any | None = None,
        torch_module: Any | None = None,
    ) -> None:
        self._model_path = Path(model_path).resolve()
        if not (self._model_path / "config.json").is_file():
            raise ValueError("local Qwen model_path must contain config.json")
        self._raw_sink = raw_response_sink
        if model is None or processor is None or torch_module is None:
            try:
                import torch
                from transformers import AutoProcessor, Qwen3_5ForConditionalGeneration
            except ImportError as exc:
                raise RuntimeError(
                    "install the local-qwen optional runtime before loading Qwen3.5"
                ) from exc
            torch_module = torch
            processor = AutoProcessor.from_pretrained(
                self._model_path,
                local_files_only=True,
            )
            model = Qwen3_5ForConditionalGeneration.from_pretrained(
                self._model_path,
                dtype="auto",
                device_map="auto",
                local_files_only=True,
            )
            model.eval()
        self._model = model
        self._processor = processor
        self._torch = torch_module
        self._revision = self._config_revision()

    def chat(self, request: ChatRequest) -> ChatResult:
        schema = json.dumps(request.response_schema, ensure_ascii=False, sort_keys=True)
        messages = [message.model_dump() for message in request.messages]
        messages.append(
            {
                "role": "user",
                "content": (
                    "Return only one JSON object with no Markdown fence. It must satisfy: " + schema
                ),
            }
        )
        raw, metadata = self._generate(messages, request.context)
        parsed = ChatOutput(
            text=json.dumps(raw, ensure_ascii=False, sort_keys=True),
            structured=raw,
        )
        return ChatResult(metadata=metadata, parsed=parsed)

    def observe(self, request: VisionRequest) -> VisionResult:
        """Observe one frame, retrying once before giving the frame up.

        A 0.8B model fails this call in two ways that are both *transient*: it
        wraps the object in prose, or it falls into a repetition loop and is cut
        off by the token limit. Neither is a semantic failure — the model did see
        the frame and did state limitations. One retry with a stricter, shorter
        instruction recovers the majority of them, and the frame would otherwise
        be lost outright (for a single-image task, that means losing the job).
        """

        compact_context = request.context.model_copy(
            update={"max_output_tokens": min(request.context.max_output_tokens, 384)}
        )
        raw_response_ref: str | None = None
        last_error: Exception | None = None
        for attempt in range(_VISION_ATTEMPTS):
            content: list[dict[str, Any]] = [
                {"type": "image", "url": image_ref} for image_ref in request.image_refs
            ]
            content.append(
                {"type": "text", "text": _vision_prompt(request.instruction, retry=attempt > 0)}
            )
            try:
                raw, metadata = self._generate(
                    [{"role": "user", "content": content}], compact_context
                )
            except SchemaParseError as exc:
                # 模型输出不是合法 JSON（多半被 token 上限截断）。
                last_error = exc
                raw_response_ref = exc.raw_response_ref or raw_response_ref
                continue
            raw_response_ref = metadata.raw_response_ref
            try:
                parsed = VisionOutput.model_validate(raw)
            except ValidationError as exc:
                # JSON 合法但缺必需字段（例如截断发生在 limitations 之前）。
                last_error = exc
                continue
            return VisionResult(metadata=metadata, parsed=parsed)

        raise SemanticValidationError(
            "local Qwen output crossed a semantic boundary after %d attempts" % _VISION_ATTEMPTS,
            raw_response_ref=raw_response_ref,
        ) from last_error

    def observe_structured(self, request: StructuredVisionRequest) -> StructuredVisionResult:
        schema = json.dumps(request.response_schema, ensure_ascii=False, sort_keys=True)
        content: list[dict[str, Any]] = [
            {"type": "image", "url": image_ref} for image_ref in request.image_refs
        ]
        content.append(
            {
                "type": "text",
                "text": (
                    request.instruction
                    + " Return one JSON object only. Do not infer identity, emotion, attention, "
                    + "ability, diagnosis, discipline, or whole-lesson quality. Schema: "
                    + schema
                ),
            }
        )
        raw, metadata = self._generate([{"role": "user", "content": content}], request.context)
        return StructuredVisionResult(
            metadata=metadata,
            parsed=StructuredVisionOutput(structured=raw),
        )

    def _generate(
        self, messages: list[dict[str, Any]], context: InvocationContext
    ) -> tuple[dict[str, Any], InvocationMetadata]:
        started = perf_counter()
        inputs = self._processor.apply_chat_template(
            messages,
            tokenize=True,
            add_generation_prompt=True,
            return_dict=True,
            return_tensors="pt",
        )
        inputs = inputs.to(self._model.device)
        input_tokens = int(inputs["input_ids"].shape[-1])
        with self._torch.inference_mode():
            generated = self._model.generate(
                **inputs,
                max_new_tokens=context.max_output_tokens,
                # 贪心解码 + 小模型 = 重复循环：模型会一句话反复输出，直到 token
                # 用尽把 JSON 截断在中间。重复惩罚只降低重复的概率，不会禁止合法
                # 重复的 JSON 语法；`no_repeat_ngram_size` 会禁止（`": false, "`
                # 在 teacher 块里要出现七次），反而会生成坏 JSON，故不采用。
                repetition_penalty=_REPETITION_PENALTY,
                do_sample=False,
                use_cache=True,
            )
        trimmed = generated[:, input_tokens:]
        output_tokens = int(trimmed.shape[-1])
        text = self._processor.batch_decode(
            trimmed,
            skip_special_tokens=True,
            clean_up_tokenization_spaces=False,
        )[0].strip()
        raw_response_ref = self._raw_sink.put(
            json.dumps({"generated_text": text}, ensure_ascii=False).encode("utf-8")
        )
        try:
            parsed = _extract_json_object(text)
        except json.JSONDecodeError as exc:
            raise SchemaParseError(
                "local Qwen response was not valid JSON",
                raw_response_ref=raw_response_ref,
            ) from exc
        if not isinstance(parsed, dict):
            raise SchemaParseError(
                "local Qwen JSON root must be an object",
                raw_response_ref=raw_response_ref,
            )
        metadata = InvocationMetadata(
            provider=self.provider,
            model=self._model_path.name,
            model_revision=self._revision,
            prompt_version=context.prompt_version,
            config_version=context.config_version,
            latency_ms=round((perf_counter() - started) * 1000, 3),
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                characters=len(text),
                audio_seconds=0.0,
                cost_usd=0.0,
            ),
            raw_response_ref=raw_response_ref,
            provider_request_id=None,
        )
        return parsed, metadata

    def _config_revision(self) -> str:
        digest = hashlib.sha256((self._model_path / "config.json").read_bytes()).hexdigest()
        return f"local-config-sha256:{digest[:16]}"


def _strip_fence(text: str) -> str:
    """去掉 Markdown 代码围栏，包括「只有开头没有结尾」的情况（输出被截断）。"""

    normalized = text.strip()
    if normalized.startswith("```"):
        newline = normalized.find("\n")
        normalized = normalized[newline + 1 :] if newline >= 0 else ""
    normalized = normalized.rstrip()
    if normalized.endswith("```"):
        normalized = normalized[:-3].rstrip()
    return normalized


def _scan_brackets(text: str) -> tuple[list[str], bool]:
    """返回未闭合的括号栈（按出现顺序）以及是否停在字符串内部。"""

    stack: list[str] = []
    in_string = False
    escape = False
    for char in text:
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in "}]":
            if stack:
                stack.pop()
    return stack, in_string


def _is_value_char(char: str) -> bool:
    return char.isalnum() or char in "+-."


def _truncation_candidates(body: str, limit: int = 400) -> list[int]:
    """能被安全截断的位置，从后往前排列（优先保留尽可能多的模型原文）。"""

    positions: set[int] = set()
    in_string = False
    escape = False
    for index, char in enumerate(body):
        following = body[index + 1] if index + 1 < len(body) else ""
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
                positions.add(index + 1)
            continue
        if char == '"':
            in_string = True
            # 半截字符串从起始引号前切掉，免得留下没有收尾引号的片段。
            positions.add(index)
        elif char in "]}":
            positions.add(index + 1)
        elif _is_value_char(char) and not _is_value_char(following):
            positions.add(index + 1)
    return sorted(positions, reverse=True)[:limit]


def _extract_json_object(text: str) -> Any:
    """从模型回复里取出 JSON 对象，容忍围栏、前后废话与被截断。

    小模型会做三件不讨喜的事：把对象包进 Markdown 围栏、在对象前后加一句话、
    以及最要命的——陷入重复循环后被 token 上限截断在对象中间。前两件只是格式
    问题，第三件会让整帧作废。

    截断修复只做两件事：**丢掉末尾那个没写完的片段，再补上模型自己开过的右括号**。
    它无法凭空造出模型没说过的内容，所以抢救出来的对象仍然是回复的忠实前缀。
    """

    body = _strip_fence(text).strip()
    start = body.find("{")
    if start < 0:
        raise json.JSONDecodeError("model reply contains no JSON object", text, 0)
    body = body[start:]

    depth = 0
    in_string = False
    escape = False
    for index, char in enumerate(body):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(body[: index + 1])
                except json.JSONDecodeError:
                    break

    for cut in _truncation_candidates(body):
        attempt = body[:cut].rstrip()
        while attempt.endswith(","):
            attempt = attempt[:-1].rstrip()
        stack, _ = _scan_brackets(attempt)
        attempt = attempt + "".join(reversed(stack))
        try:
            return json.loads(attempt)
        except json.JSONDecodeError:
            continue
    raise json.JSONDecodeError("model reply was cut off before the object closed", text, len(text))


def _vision_prompt(instruction: str, *, retry: bool) -> str:
    """给视觉观察的提示词。重试时追加「上一次不可用」的纠正说明。"""

    parts = [
        instruction,
        "\nReturn exactly one compact JSON object with no Markdown or extra properties. ",
        (
            "Do not infer identity, emotion, ability, diagnosis, discipline, or whole-lesson "
        ),
        "quality. Omit the optional regions property entirely. Use this exact shape and key order: ",
        _VISION_OUTPUT_TEMPLATE,
        (
            " limitations must contain exactly one short string. evidence must contain at most "
            "two short strings of no more than twelve words each, and no item may repeat another. "
        ),
        (
            "Every student behavior count must be no greater than visible_student_count. "
            "Write every string in Simplified Chinese."
        ),
    ]
    if retry:
        parts.append(
            " The previous reply was unusable. Reply with the JSON object only, keep evidence "
            "to at most two items, and make sure the object ends with a closing brace."
        )
    return "".join(parts)


#: observe 的尝试次数：首次 + 一次纠正重试。再多只是重复失败，还拖长任务时间。
_VISION_ATTEMPTS = 2

#: 见 _generate 里的说明：只压重复概率，不禁止合法重复的 JSON 语法。
_REPETITION_PENALTY = 1.15

#: 模板的键序就是模型的输出顺序。``limitations`` 特意排在 ``evidence`` 前面：
#: 小模型最容易在 ``evidence`` 这个开放式枚举字段上陷入重复循环，把 token 耗尽；
#: 先吐 limitations 意味着即使后面被截断，契约必需的安全声明也已经拿到了。
_VISION_OUTPUT_TEMPLATE = json.dumps(
    {
        "observation": {
            "frame_id": "frame-1",
            "visible_student_count": 0,
            "focused": 0,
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
            "limitations": ["visible-frame limitation"],
            "evidence": ["visible fact"],
        }
    },
    ensure_ascii=False,
    separators=(",", ":"),
)
