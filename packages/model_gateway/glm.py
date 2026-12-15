"""智谱 GLM 适配器：在 OpenAI 兼容层上加一层 GLM 方言。

为什么是「子类 + 覆写」而不是另写一个适配器
------------------------------------------
智谱的 Chat Completions 与 OpenAI 高度相似，但**不完全一致**。逐条核实过的差异：

1. **`max_tokens` 而非 `max_completion_tokens`**。后者是 OpenAI 较新的字段名，
   GLM 不收。
2. **结构化输出只有 `json_object`，没有 `json_schema`。** OpenAI 的
   ``{"type": "json_schema", "json_schema": {..., "strict": true}}`` 严格模式
   在 GLM 上直接 400。也就是说 **GLM 不会替我们强制字段**，Schema 必须写进
   提示词里，并在拿到结果后由我们自己校验——这一点对科研用途尤其重要：
   「Provider 保证结构」和「我们自己校验结构」是两种可信度，不能混为一谈。
3. **图片不接受 `detail` 字段**，且 data URI 有体积上限。课堂帧是 1080p PNG，
   原样 base64 很容易超限，因此发送前统一压到 JPEG。
4. **GLM-4.7 强制思考**，响应的 ``content`` 里可能夹带 ``<think>`` 标记，
   需要剥掉才是可用正文。

差异只有这四条，因此子类只覆写差异点，请求构造、错误码映射、用量记账
全部沿用父类那一份——抄一遍的代价是错误码映射会在两处各自演化。

另外，这里的 ``provider`` 是 ``zhipu-glm``，``is_external_provider`` 会把它
判为外部 Provider，所以每次调用都要先过工作区出境策略：课堂影像外发必须
先获得授权，这是代码约束而不是文档承诺。
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import os
import re
from typing import Any

from .catalog import GLM_PROVIDER, TEXT, VISION, Capability
from .contracts import (
    ChatRequest,
    ChatResult,
    InvocationContext,
    StructuredVisionRequest,
    StructuredVisionResult,
    VisionRequest,
    VisionResult,
    vision_output_example,
)
from .errors import CapabilityUnavailableError
from .openai_compatible import OpenAICompatibleAdapter, TokenPricing
from .raw_responses import RawResponseSink

#: 智谱开放平台默认地址（国内）。境外账号用 https://api.z.ai/api/paas/v4。
DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"

#: 发送给 Provider 前把长边压到这个像素数。
#:
#: 依据：课堂行为观察关心的是「有多少人、在做什么」，1280 长边足以分辨举手、
#: 低头、讨论这些动作；再高只会让 base64 体积线性膨胀，而 Provider 对单张图
#: 有体积上限。压图同时是**成本与失败率**的双重优化。
MAX_IMAGE_SIDE = 1280

#: 压图后的 JPEG 质量。85 在教室画面的可读性上与原图肉眼看不出差别。
IMAGE_JPEG_QUALITY = 85

#: 小于这个体积的图不做处理，避免无意义的重新编码损失。
IMAGE_PASSTHROUGH_BYTES = 180_000

_THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK = re.compile(r"<think\b[^>]*>.*\Z", re.DOTALL | re.IGNORECASE)
_BOX_MARKER = re.compile(r"<\|(?:begin|end)_of_box\|>")


class GlmAdapter(OpenAICompatibleAdapter):
    """智谱 GLM 的文本/视觉适配器。

    一个实例只服务一种能力：``capability="text"`` 的实例只有 ``chat`` 可用，
    调用 ``observe`` 会抛 ``CapabilityUnavailableError``。

    这个守卫是刻意的。GLM 的 Flash 文本模型**看不了图**，而「文本模型被误配到
    视觉链路」如果不在选择时就失败，就会一直潜伏到跑任务时才炸，且报错信息来自
    Provider（「模型不支持该输入」），排查时很难立刻定位到是配置错了。
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        capability: Capability,
        raw_response_sink: RawResponseSink,
        base_url: str = DEFAULT_BASE_URL,
        pricing: TokenPricing | None = None,
        client: Any | None = None,
        max_image_side: int = MAX_IMAGE_SIDE,
        max_output_tokens: int | None = None,
    ) -> None:
        super().__init__(
            api_key=api_key,
            base_url=base_url,
            model=model,
            raw_response_sink=raw_response_sink,
            provider=GLM_PROVIDER,
            pricing=pricing,
            client=client,
        )
        self._capability = capability
        self._max_image_side = max_image_side
        #: 该模型允许的输出上限。调用方给的 ``max_output_tokens`` 会被夹到这个值内。
        #:
        #: 必须夹紧：智谱对每个模型的 ``max_tokens`` 有硬上限，超了直接 400
        #: （错误码 1210）。实测 ``glm-4v-flash`` 的上限只有 1024，而调用方
        #: （worker）固定请求 1024~2048——只要有人把参数调大，整条视觉链路就会
        #: 因为一个纯参数问题全线失败。
        self._max_output_tokens = max_output_tokens

    @property
    def capability(self) -> Capability:
        return self._capability

    # ------------------------------------------------------------- 能力守卫

    def chat(self, request: ChatRequest) -> ChatResult:
        # 两种能力都允许 chat：视觉模型同样能做纯文本对话，文本模型更是本职。
        return super().chat(request)

    def observe(self, request: VisionRequest) -> VisionResult:
        self._require_vision()
        return super().observe(request)

    def observe_structured(self, request: StructuredVisionRequest) -> StructuredVisionResult:
        self._require_vision()
        return super().observe_structured(request)

    def _require_vision(self) -> None:
        if self._capability != VISION:
            raise CapabilityUnavailableError(
                f"{self._model} 是文本模型，不能用于画面观察；"
                "请在设置里为「视觉模型」选择 GLM-4.6V-Flash 等视觉模型。"
            )

    # ------------------------------------------------------------- GLM 方言

    def _build_request(
        self,
        *,
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
        schema_name: str,
        context: InvocationContext,
    ) -> dict[str, Any]:
        """GLM 方言：``max_tokens`` + ``json_object`` + Schema 写进提示词。"""

        # GLM 的 json_object 不强制结构，因此把 Schema 原文交给模型。
        # 这是「我们能拿到合法 JSON」的唯一保障，剩下的字段完整性由父类
        # 之后的 model_validate 兜底。
        #
        # Schema 必须先内联：GLM 不解析 $ref，而 Pydantic 的 Schema 用
        # $defs/$ref 表达嵌套。实测不内联时模型会把顶层字段读进子对象里，
        # 于是输出「内容正确但结构错误」，被契约判死。
        instruction = (
            "只输出一个 JSON 对象，不要 Markdown 代码块，不要任何解释文字。"
            f"该对象必须满足以下 JSON Schema（名称 {schema_name}）：{_compact_schema(schema)}"
            "\n输出时严格遵守以下规则："
            "1) 凡是出现在 Schema 的 required 列表里的字段，一个都不能少；"
            "2) 布尔字段若没有观察到对应事实，就写 false，不要省略；"
            "3) 绝不要用空对象 {} 代替一个含有若干字段的对象；"
            "4) 同一个取值在数组里只能出现一次（例如 regions 里同一个 region_id 不得重复）；"
            "5) 若某个可选字段你确实没有观察到，直接省略整个字段，不要用占位项凑数。"
        )
        # 嵌套较深的契约再附一份填写示例。
        #
        # 这不是给所有 Schema 都加：示例的价值只在「层级容易读错」时才体现。
        # 视觉观察契约是两层嵌套（observation.teacher），实测模型反复把字段
        # 放错层级，示例能直接消掉这个歧义；而问答契约是扁平的，给 Schema 就够。
        if schema_name == "classroom_visual_observation":
            instruction += (
                "\n下面是一份填写示例，**结构与字段名照抄，数值必须替换成你自己"
                f"在画面里观察到的事实**（不要照抄示例里的数字与文字）：{vision_output_example()}"
            )
        return {
            "model": self._model,
            "messages": [*messages, {"role": "user", "content": instruction}],
            # 字段名差异：GLM 不收 max_completion_tokens。
            # 同时夹到该模型的硬上限，避免发出非法参数（错误码 1210）。
            "max_tokens": _clamp_tokens(context.max_output_tokens, self._max_output_tokens),
            "response_format": {"type": "json_object"},
            "timeout": context.timeout_seconds,
        }

    def _image_content(self, image_ref: str) -> dict[str, Any]:
        """GLM 的图片表示：不带 ``detail``，并在发送前压图。"""

        return {
            "type": "image_url",
            "image_url": {"url": _downscale_data_uri(image_ref, self._max_image_side)},
        }

    def _message_text(self, message: Any) -> str | None:
        """剥掉思考块与边界标记，只留正文。"""

        content = message.content
        if not isinstance(content, str):
            return None
        return _strip_reasoning(content)

    def _normalize_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """丢弃 ``regions`` 里重复的 ``region_id``。

        为什么需要这一步：``VisionOutput`` 要求 ``region_id`` 唯一（同一区域不能
        有两个互相矛盾的估计），但**这条约束无法用 JSON Schema 表达**——而 GLM 的
        ``json_object`` 模式又不执行任何 Schema 校验。实测 ``glm-4.6v-flash`` 会
        在同一区域上重复输出两条内容完全相同的估计（``focus``、``interaction``
        都是 ``null``），于是整帧观察被契约拒掉，尽管它的实质内容是对的。

        这里保留**第一条**、丢弃后续重复项。这是「丢弃冗余」而不是「发明内容」：
        被丢掉的项与保留项键值完全相同，不含额外信息。区域热力图本身也是按
        ``region_id`` 建字典的，重复项在那边本来就会被覆盖掉。
        """

        regions = payload.get("regions")
        if not isinstance(regions, list):
            return payload
        seen: set[Any] = set()
        deduped: list[Any] = []
        for item in regions:
            key = item.get("region_id") if isinstance(item, dict) else None
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            deduped.append(item)
        if len(deduped) == len(regions):
            return payload
        return {**payload, "regions": deduped}


def _clamp_tokens(requested: int, limit: int | None) -> int:
    """把请求的输出上限夹到模型允许的范围内。

    上限未知（``None``）时原样返回：宁可让 Provider 去拒绝，也不要凭猜测
    砍掉合法输出——砍多了会让模型的话被截断在句子中间，而那看起来像
    「模型输出不完整」，与真实原因（我们自己传了个过小的值）完全对不上。
    """

    if limit is None:
        return requested
    return max(1, min(int(requested), int(limit)))


def _inline_schema_refs(
    schema: Any, *, _defs: dict[str, Any] | None = None, _depth: int = 0
) -> Any:
    """把 ``$defs`` / ``$ref`` 展开成自包含的 Schema。

    GLM 的 ``json_object`` 模式**不做结构校验**，模型只能照着提示词里的那段文本
    去理解层级。而 Pydantic 生成的 Schema 用 ``$defs`` + ``$ref`` 表达嵌套，模型
    经常把层级读错——实测 ``glm-4.6v-flash`` 把本应放在**顶层**的 ``regions``
    塞进了 ``observation`` 里面，于是整帧观察因为多了一个字段被契约拒绝。

    那个输出本身其实是对的（人数数对了、证据写的是它真正看到的东西），
    失败纯粹来自 Schema 表达方式。内联之后顶层结构是显式的，歧义消失。

    OpenAI 的严格模式能自己解析 ``$ref``，所以这只是 GLM 方言的一部分。
    """

    if _depth > 24:  # 防御递归 Schema（自引用模型）把栈打爆
        return {}
    if isinstance(schema, list):
        return [_inline_schema_refs(item, _defs=_defs, _depth=_depth + 1) for item in schema]
    if not isinstance(schema, dict):
        return schema

    # 第一次进入时记下本层的 $defs，供后续 $ref 解析。
    if _defs is None:
        _defs = schema.get("$defs") if isinstance(schema.get("$defs"), dict) else {}

    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        target = _defs.get(ref[len("#/$defs/") :])
        if isinstance(target, dict):
            # 引用点上的兄弟键（例如 description）与目标合并，后者不覆盖前者。
            extra = {k: v for k, v in schema.items() if k != "$ref"}
            merged = _inline_schema_refs(target, _defs=_defs, _depth=_depth + 1)
            if isinstance(merged, dict) and extra:
                return {**merged, **extra}
            return merged
        return {}

    inline = {
        key: _inline_schema_refs(value, _defs=_defs, _depth=_depth + 1)
        for key, value in schema.items()
        if key != "$defs"
    }
    # 展开 allOf（Pydantic 在带约束的模型上会用它），合并成一个对象。
    if isinstance(inline.get("allOf"), list) and len(inline["allOf"]) == 1:
        only = inline.pop("allOf")[0]
        if isinstance(only, dict):
            inline = {**only, **inline}
    return inline


def _compact_schema(schema: dict[str, Any]) -> str:
    """把 Schema 压成一行紧凑 JSON 供提示词使用。

    顺手去掉 ``title`` / ``description``：它们对模型判断结构没有帮助，却占了
    相当一部分长度。提示词越短，模型越不容易在中段走神。
    """

    return json.dumps(
        _strip_titles(_inline_schema_refs(schema)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _strip_titles(node: Any) -> Any:
    """递归移除 Schema 里的 ``title`` / ``description`` 噪声。"""

    if isinstance(node, list):
        return [_strip_titles(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {
        key: _strip_titles(value)
        for key, value in node.items()
        if key not in {"title", "description"}
    }


def _strip_reasoning(text: str) -> str:
    """移除 ``<think>`` 块与 ``<|begin_of_box|>`` 标记。

    GLM-4.7 强制思考、GLM-4.5V 会输出思考过程。这些内容通常走
    ``reasoning_content`` 字段，但也可能混在 ``content`` 里；混进去会让
    ``json.loads`` 直接失败——而失败原因看起来像「模型不守格式」，
    实际只是多了一段推理文本。剥掉它比加长提示词更可靠。
    """

    cleaned = _THINK_BLOCK.sub("", text)
    # 被 token 上限截断时思考块可能没有闭合标签，此时后面整段都是推理。
    cleaned = _UNCLOSED_THINK.sub("", cleaned)
    cleaned = _BOX_MARKER.sub("", cleaned)
    return cleaned.strip()


def _downscale_data_uri(image_ref: str, max_side: int) -> str:
    """把 data URI 里的大图压成 JPEG；无法处理时原样返回。

    这里刻意**从不抛异常**：压图是优化，不是功能。压不动就按原图发，
    让 Provider 去拒绝——把优化失败升级成任务失败是本末倒置。
    """

    payload = _decode_data_uri(image_ref)
    if payload is None:
        return image_ref
    mime, raw = payload
    if len(raw) <= IMAGE_PASSTHROUGH_BYTES and mime in {"image/jpeg", "image/jpg"}:
        return image_ref
    try:
        import PIL.Image  # noqa: PLC0415 - 可选依赖，仅在真正需要压图时导入
    except ImportError:
        return image_ref

    try:
        with PIL.Image.open(io.BytesIO(raw)) as image:
            image.load()
            if image.mode not in {"RGB", "L"}:
                image = image.convert("RGB")
            image.thumbnail((max_side, max_side), PIL.Image.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=IMAGE_JPEG_QUALITY, optimize=True)
        encoded = buffer.getvalue()
    except Exception:  # noqa: BLE001 - 任何解码/编码失败都退回原图
        return image_ref

    # 只有确实更小才替换：极小的图重新编码反而会变大。
    if len(encoded) >= len(raw):
        return image_ref
    return f"data:image/jpeg;base64,{base64.b64encode(encoded).decode('ascii')}"


def _decode_data_uri(image_ref: str) -> tuple[str, bytes] | None:
    """解析 ``data:<mime>;base64,<payload>``；不是 data URI 就返回 ``None``。"""

    if not image_ref.startswith("data:"):
        return None
    header, _, payload = image_ref.partition(",")
    if ";base64" not in header or not payload:
        return None
    mime = header[len("data:") :].split(";", 1)[0].strip().lower() or "application/octet-stream"
    try:
        return mime, base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        return None


def free_pricing() -> TokenPricing:
    """免费档的计价：显式 0 而不是 ``None``。

    ``None`` 在这套契约里表示「费用未知」，而免费模型的费用是**已知的 0**。
    把 0 写成 None 会让成本报表显示「未知」，反而掩盖了「这个模型不花钱」这个
    对选型有决定性意义的事实。
    """

    return TokenPricing(0.0, 0.0)


def api_key_from_env() -> str:
    """读取智谱 API Key。

    同时接受 ``GLM_API_KEY`` 与 ``ZHIPU_API_KEY``：智谱官方文档用后者，
    而社区示例多用前者，两个都认可以减少「明明配了却读不到」的困惑。
    """

    for name in ("GLM_API_KEY", "ZHIPU_API_KEY", "ZHIPUAI_API_KEY"):
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def base_url_from_env() -> str:
    """读取 API 地址；未配置时用国内默认地址。"""

    return os.getenv("GLM_BASE_URL", "").strip() or DEFAULT_BASE_URL


__all__ = [
    "DEFAULT_BASE_URL",
    "GlmAdapter",
    "MAX_IMAGE_SIDE",
    "TEXT",
    "VISION",
    "api_key_from_env",
    "base_url_from_env",
    "free_pricing",
]
