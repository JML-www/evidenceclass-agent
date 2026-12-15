"""One real Chat/Vision path behind the provider-neutral gateway contracts."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    OpenAI,
    PermissionDeniedError,
    RateLimitError,
)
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
from .egress import MEDIA_CHANNEL, TEXT_CHANNEL, guard_external_call
from .errors import (
    DeterministicModelRequestError,
    ModelAuthenticationError,
    ModelContentPolicyError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
    ModelServerError,
    ModelTimeoutError,
    SchemaParseError,
    SemanticValidationError,
)
from .raw_responses import RawResponseSink

_UNSUPPORTED_PROVIDER_SCHEMA_KEYS = {
    "default",
    "exclusiveMaximum",
    "exclusiveMinimum",
    "format",
    "maxItems",
    "maxLength",
    "maximum",
    "minItems",
    "minLength",
    "minimum",
    "pattern",
}


def _provider_detail(exc: Any) -> str:
    """从 SDK 异常里抽出 Provider 给出的原因，尽量短且可读。

    优先用响应体里的 ``error.message``（智谱等国内 Provider 会在这里写中文原因），
    退回 ``detail`` / SDK 自带的 message，最后才是异常字符串。截断到 300 字符：
    这个值会进入用户可见的失败提示，不该是一整段 HTML 或堆栈。
    """

    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("msg")
            code = error.get("code")
            if message:
                return f"[{code}] {message}" if code else str(message)
        for key in ("detail", "message", "msg"):
            if body.get(key):
                return str(body[key])
    elif isinstance(body, str) and body.strip():
        return body.strip()[:300]
    text = getattr(exc, "message", None) or str(exc)
    return str(text)[:300]


def _unwrap_single_object_root(parsed: Any) -> Any:
    """Unwrap a ``[ {...} ]`` response root into ``{...}``.

    Observed provider behaviour, not a guess: ``glm-4v-flash`` answers a
    structured request with a one-element JSON array whose single item is exactly
    the object that was requested.  Rejecting it as "root must be an object"
    failed a call whose payload was in fact correct in every field.

    The unwrap is deliberately narrow — only a list of exactly one dict.  A list
    of several items means the model genuinely returned several answers, and
    silently taking the first would hide that.  Anything else is returned
    unchanged so the caller's own validation still rejects it.
    """

    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
        return parsed[0]
    return parsed


def _strict_provider_schema(value: Any) -> Any:
    """Convert validation-rich Pydantic JSON Schema to the provider's strict subset."""

    if isinstance(value, list):
        return [_strict_provider_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    normalized = {
        key: _strict_provider_schema(item)
        for key, item in value.items()
        if key not in _UNSUPPORTED_PROVIDER_SCHEMA_KEYS
    }
    properties = normalized.get("properties")
    if isinstance(properties, dict):
        normalized["required"] = list(properties)
        normalized["additionalProperties"] = False
    return normalized


@dataclass(frozen=True)
class TokenPricing:
    input_per_million_usd: float
    output_per_million_usd: float

    def __post_init__(self) -> None:
        if self.input_per_million_usd < 0 or self.output_per_million_usd < 0:
            raise ValueError("token pricing cannot be negative")

    def calculate(self, input_tokens: int, output_tokens: int) -> float:
        return round(
            input_tokens * self.input_per_million_usd / 1_000_000
            + output_tokens * self.output_per_million_usd / 1_000_000,
            10,
        )


class OpenAICompatibleAdapter:
    """Use Chat Completions while containing the concrete SDK in this module."""

    @property
    def provider(self) -> str:
        """Provider 名称：调用方据此判断这次调用是否属于数据出境。"""

        return self._provider

    @property
    def model_id(self) -> str:
        """本次调用的模型 ID。

        对外暴露是为了让「回答来自哪个模型」可被如实标注——此前那段代码读的是
        ``LOCAL_QWEN_MODEL_PATH`` 环境变量，换成云端模型之后它会显示一个与事实
        无关的名字。
        """

        return self._model

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        raw_response_sink: RawResponseSink,
        provider: str = "openai-compatible",
        pricing: TokenPricing | None = None,
        client: OpenAI | None = None,
    ) -> None:
        if not api_key or not base_url or not model:
            raise ValueError("api_key, base_url, and model are required")
        self._model = model
        self._provider = provider
        self._pricing = pricing
        self._raw_sink = raw_response_sink
        self._client = client or OpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
        )

    @classmethod
    def from_env(
        cls,
        *,
        raw_response_sink: RawResponseSink,
        model: str | None = None,
    ) -> OpenAICompatibleAdapter:
        api_key = os.getenv("OPENAI_API_KEY", "")
        base_url = os.getenv("OPENAI_BASE_URL", "")
        selected_model = model or os.getenv("OPENAI_MODEL", "")
        input_rate = os.getenv("OPENAI_INPUT_COST_PER_MILLION", "")
        output_rate = os.getenv("OPENAI_OUTPUT_COST_PER_MILLION", "")
        if bool(input_rate) != bool(output_rate):
            raise ValueError("both OpenAI token pricing rates must be configured together")
        pricing = TokenPricing(float(input_rate), float(output_rate)) if input_rate else None
        return cls(
            api_key=api_key,
            base_url=base_url,
            model=selected_model,
            raw_response_sink=raw_response_sink,
            pricing=pricing,
        )

    def chat(self, request: ChatRequest) -> ChatResult:
        guard_external_call(TEXT_CHANNEL, provider=self._provider)
        messages = [message.model_dump() for message in request.messages]
        raw, metadata = self._complete(
            messages=messages,
            schema=request.response_schema,
            schema_name=request.schema_name,
            context=request.context,
        )
        parsed = ChatOutput(
            text=json.dumps(raw, ensure_ascii=False, sort_keys=True),
            structured=raw,
        )
        return ChatResult(metadata=metadata, parsed=parsed)

    def observe(self, request: VisionRequest) -> VisionResult:
        guard_external_call(MEDIA_CHANNEL, provider=self._provider)
        content: list[dict[str, Any]] = [{"type": "text", "text": request.instruction}]
        content.extend(self._image_content(image_ref) for image_ref in request.image_refs)
        raw, metadata = self._complete(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Return only observable facts. Do not infer identity, emotion, "
                        "ability, diagnosis, or disciplinary conclusions."
                    ),
                },
                {"role": "user", "content": content},
            ],
            schema=VisionOutput.model_json_schema(),
            schema_name="classroom_visual_observation",
            context=request.context,
        )
        try:
            parsed = VisionOutput.model_validate(raw)
        except ValidationError as exc:
            raise SemanticValidationError(
                "vision output crossed a semantic boundary",
                raw_response_ref=metadata.raw_response_ref,
            ) from exc
        return VisionResult(metadata=metadata, parsed=parsed)

    def observe_structured(self, request: StructuredVisionRequest) -> StructuredVisionResult:
        guard_external_call(MEDIA_CHANNEL, provider=self._provider)
        content: list[dict[str, Any]] = [{"type": "text", "text": request.instruction}]
        content.extend(self._image_content(image_ref) for image_ref in request.image_refs)
        raw, metadata = self._complete(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Report only directly observable labels requested by the Schema. "
                        "Do not infer identity, emotion, attention, ability, diagnosis, "
                        "discipline, or whole-lesson quality."
                    ),
                },
                {"role": "user", "content": content},
            ],
            schema=request.response_schema,
            schema_name=request.schema_name,
            context=request.context,
        )
        return StructuredVisionResult(
            metadata=metadata,
            parsed=StructuredVisionOutput(structured=raw),
        )

    # ------------------------------------------------------- Provider 方言钩子
    # 下面四个方法把「某家 Provider 与 OpenAI 的差异」收敛成四个可覆写点。
    # 目的是让 GLM 这类「OpenAI 兼容、但不完全一致」的服务只需覆写差异，
    # 而不必把请求构造、错误映射、用量记账整条链路再抄一遍——抄一遍就意味着
    # 错误码映射会在两个地方各演化一次，迟早不一致。

    def _build_request(
        self,
        *,
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
        schema_name: str,
        context: InvocationContext,
    ) -> dict[str, Any]:
        """构造 Chat Completions 的请求体（OpenAI 原生方言）。"""

        return {
            "model": self._model,
            "messages": messages,
            "max_completion_tokens": context.max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": _strict_provider_schema(schema),
                },
            },
            "timeout": context.timeout_seconds,
        }

    def _image_content(self, image_ref: str) -> dict[str, Any]:
        """一张图在消息体里的表示。"""

        return {"type": "image_url", "image_url": {"url": image_ref, "detail": "low"}}

    def _message_text(self, message: Any) -> str | None:
        """从响应消息里取出正文。返回 ``None`` 表示响应没有可用的文本。"""

        content = message.content
        return content if isinstance(content, str) else None

    def _normalize_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """对解析出来的 JSON 做有界归一。默认不做任何改动。

        覆写它的前提是：**只能丢弃冗余，不能发明内容**。用于修补「Schema 无法
        表达、而 Provider 又不做结构校验」的那类约束——例如某个数组要求取值唯一，
        而 JSON Schema 的 ``uniqueItems`` 在 ``json_object`` 模式下根本不被执行。
        """

        return payload

    def _complete(
        self,
        *,
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
        schema_name: str,
        context: InvocationContext,
    ) -> tuple[dict[str, Any], InvocationMetadata]:
        started = perf_counter()
        request_kwargs = self._build_request(
            messages=messages, schema=schema, schema_name=schema_name, context=context
        )
        try:
            completion = self._client.chat.completions.create(**request_kwargs)
        except APITimeoutError as exc:
            raise ModelTimeoutError("provider request timed out") from exc
        except RateLimitError as exc:
            raise ModelRateLimitError("provider returned 429") from exc
        except AuthenticationError as exc:
            raise ModelAuthenticationError("provider authentication failed") from exc
        except PermissionDeniedError as exc:
            raise ModelPermissionDeniedError("provider denied model execution") from exc
        except BadRequestError as exc:
            if getattr(exc, "code", None) in {"content_filter", "safety_violation"}:
                raise ModelContentPolicyError("provider blocked the request") from exc
            # 必须带上 Provider 自己给的原因。丢掉它的话，现场只剩一句
            # 「provider rejected the request」——而真正的原因是「max_tokens 超出
            # 范围」「模型不存在」这类**可操作**的信息，排查时全靠它。
            raise DeterministicModelRequestError(
                f"provider rejected the request: {_provider_detail(exc)}"
            ) from exc
        except APIConnectionError as exc:
            raise ModelServerError("provider connection failed") from exc
        except APIStatusError as exc:
            if exc.status_code >= 500:
                raise ModelServerError(f"provider returned {exc.status_code}") from exc
            raise DeterministicModelRequestError(
                f"provider returned non-retryable status {exc.status_code}"
            ) from exc

        message = completion.choices[0].message
        if getattr(message, "refusal", None):
            raise ModelContentPolicyError("provider refused the request")
        if completion.choices[0].finish_reason == "content_filter":
            raise ModelContentPolicyError("provider content filter stopped the response")
        content = self._message_text(message)
        if not isinstance(content, str):
            raise SchemaParseError("provider response did not contain text JSON")

        raw_response_ref = self._raw_sink.put(completion.model_dump_json().encode("utf-8"))
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise SchemaParseError(
                "provider response was not valid JSON",
                raw_response_ref=raw_response_ref,
            ) from exc
        parsed = _unwrap_single_object_root(parsed)
        if not isinstance(parsed, dict):
            raise SchemaParseError(
                "provider response JSON root must be an object",
                raw_response_ref=raw_response_ref,
            )
        # 允许子类在不发明内容的前提下做有界归一（见 ``_normalize_payload``）。
        parsed = self._normalize_payload(parsed)

        usage = completion.usage
        input_tokens = int(usage.prompt_tokens) if usage is not None else 0
        output_tokens = int(usage.completion_tokens) if usage is not None else 0
        cost = (
            self._pricing.calculate(input_tokens, output_tokens)
            if self._pricing is not None
            else None
        )
        characters = len(content) + sum(
            len(json.dumps(item, ensure_ascii=False)) for item in messages
        )
        metadata = InvocationMetadata(
            provider=self._provider,
            model=self._model,
            model_revision=completion.model,
            prompt_version=context.prompt_version,
            config_version=context.config_version,
            latency_ms=round((perf_counter() - started) * 1000, 3),
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                characters=characters,
                audio_seconds=0.0,
                cost_usd=cost,
            ),
            raw_response_ref=raw_response_ref,
            provider_request_id=completion.id,
        )
        return parsed, metadata
