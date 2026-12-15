"""可选模型目录：全系统「有哪些模型可用」的唯一事实来源。

为什么需要这样一个目录
----------------------
在此之前，「用哪个模型」是由一个环境变量 ``LOCAL_QWEN_MODEL_PATH`` 隐式决定的：
配了就装本地 Qwen，没配就退回占位网关。这种「一个变量决定一切」的写法有三个问题：

1. **无法表达能力差异。** 课堂行为检测必须能看图，而报告问答只需要文本。
   同一个变量同时管着视觉与问答，于是「换一个更强的问答模型」必然连带换掉
   视觉模型——可这两者根本不是同一类模型。把 GLM-4.7-Flash 这种纯文本模型
   交给视觉链路，只会在运行时炸掉。
2. **无法表达免费与否。** 用户要在免费档里选，也要为后续升级到付费、更强的
   模型留口子。免费/付费是模型自身的属性，应该写在模型上，而不是散落在文档里。
3. **界面无从展示。** 设置页此前把「本地 Qwen3.5-0.8B」硬编码在 JSX 里，
   一旦换了模型，界面就开始说谎。

所以这里用一份**声明式**目录登记所有候选模型：前端下拉、后端校验、网关装配
都读同一份数据。加一个模型只改这一个文件。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from .egress import is_external_provider

#: 文本对话与视觉观察是两条独立链路，必须分开选模型。
Capability = Literal["text", "vision"]
TEXT: Capability = "text"
VISION: Capability = "vision"

#: 智谱开放平台。``is_external_provider`` 会把它判为外部 Provider，
#: 因此每次调用前都要过工作区出境策略——这是刻意的，课堂影像外发必须先获授权。
GLM_PROVIDER = "zhipu-glm"

#: 本地多模态检查点（离线备用，不产生任何网络请求）。
LOCAL_QWEN_PROVIDER = "local-qwen-temporary"

#: 自建端点（OpenAI 兼容协议）。请求发往用户自己填的 base_url。
OPENAI_COMPATIBLE_PROVIDER = "openai-compatible"
#: 同上，但地址在本机回环上。**单独一个 Provider 名**是为了让出境策略
#: 用同一个字段就能判对：本机 Ollama / vLLM 的数据没有离开这台机器，
#: 不该被 local_only 拦下；而同一份代码指向云端网关时必须被拦。
OPENAI_COMPATIBLE_LOOPBACK_PROVIDER = "openai-compatible-loopback"

#: 确定性占位实现：不联网、可复现，但不是对画面的真实理解。
OFFLINE_PROVIDER = "deterministic"

#: 默认模型。选型依据是**实测**，不是文档：
#: 文本取 glm-4-flash-250414（约 0.5-1 秒，输出稳定，免费档并发最高）；
#: 视觉取 glm-4v-flash（约 1 秒，输出干净，免费档并发最高）。
#: glm-4.7-flash 与 glm-4.6v-flash 虽然更新更强，但实测前者单次 30-45 秒且默认
#: 会耗尽 token 预算，后者在免费档频繁 429——它们仍可选，只是不适合当默认。
DEFAULT_TEXT_MODEL = "glm-4-flash-250414"
DEFAULT_VISION_MODEL = "glm-4v-flash"


@dataclass(frozen=True)
class ModelSpec:
    """一个可选模型的静态描述。

    字段刻意只放「不随调用变化」的属性。运行期信息（是否配了 API Key、
    这次调用实际用了哪个模型）不在这里，它们由 API 层实时探测。
    """

    id: str
    """传给 Provider 的模型 ID，同时是界面上的取值。"""

    label: str
    """界面展示名。不出现纯英文 ID，避免用户对着一串小写字母做选择。"""

    provider: str
    capability: Capability
    free: bool
    context_window: int
    """上下文窗口（token）。用于提示「这段素材会不会超出窗口」。"""

    max_output_tokens: int
    summary: str
    """一句话说明它适合什么、有什么代价。"""

    advisory_concurrency: int | None = None
    """免费档的参考并发数。

    **这是第三方统计，不是官方承诺值**（官方控制台为准），因此只用于界面提示，
    不参与任何限流计算。免费档并发普遍很低（个位数），多任务并行时可能撞到
    429；那时按 ``MODEL_RATE_LIMITED`` 退避重试即可。
    """

    deprecated: bool = False
    superseded_by: str | None = None
    billing_hint: str = ""
    requires_api_key: bool = True
    #: 自建端点条目指向哪一行 ``model_endpoints``。内置条目为空。
    #:
    #: 只放 ID，**不放 base_url 与 api_key**：这个对象会经 ``public_view``
    #: 直接变成接口返回值，把密钥塞进来等于把它发给浏览器。
    endpoint_id: str = ""

    @property
    def is_external(self) -> bool:
        """调用是否会离开本机。

        直接复用出境策略里的判定函数，避免这里与 ``egress.py`` 各维护一份
        白名单——两份名单迟早会不一致，而不一致的后果是「该拦的没拦」。
        """

        return is_external_provider(self.provider)


# --------------------------------------------------------------------------- 目录
#
# 目录里**只登记免费模型**。付费条目一律不出现——「只能用免费的」是一个产品约束，
# 而不是一句提示：把它写进目录，用户就不可能误选到计费模型。
# 需要付费模型时，在这里加回条目即可（适配器已经支持，无需改代码）。
#
# 免费/可用状态核实并**实测**于 2026-09（智谱官方定价页 + 真实调用）：
#   文本 glm-4-flash-250414    200 / 约 0.5-1 秒 / 输出稳定   <- 默认
#   文本 glm-4.7-flash         200 / 约 31-45 秒（强制思考，默认会耗尽 token 预算）
#   视觉 glm-4v-flash          200 / 约 1 秒 / 输出干净        <- 默认
#   视觉 glm-4.6v-flash        200 / 免费档频繁 429（排队严重）
#   文本 glm-4.5-flash         平台已下线，实测直接读超时 -> 不登记
#   视觉 glm-4.1v-thinking-flash 200 / 约 10 秒，思考块会混进正文 -> 不登记
#
# 实测结论比文档更重要：官方文档写着免费的模型，在免费档下可能慢到不可用
# （4.7-flash）或排队到经常 429（4.6v-flash）。默认值因此选了实测最稳的两个。
#
# 【2026-11-12 复测，见 docs/planning/09-free-model-measurements.md】
#   文本 glm-4-flash-250414  仍可用：三次调用 2.1 / 4.5 / 23.1 秒
#   视觉 glm-4v-flash        **0/5** 满足六标签封闭词表契约
#   视觉 glm-4.6v-flash      **0/3**（1 次坏 JSON，2 次 429）
#
# 视觉条目保留在目录里是因为「可选」不等于「可用」：链路、降级与错误分类都要
# 能对真实响应工作。但**不要用它们产出论文数据**——六标签观测请走 YOLO 通道
# 或付费视觉模型。契约本身不放宽：放宽「必须自陈局限」等于让校验门失效。

CATALOG: tuple[ModelSpec, ...] = (
    # ---- 文本模型（报告问答、总结、复核建议）----
    ModelSpec(
        id="glm-4-flash-250414",
        label="GLM-4-Flash-250414",
        provider=GLM_PROVIDER,
        capability=TEXT,
        free=True,
        context_window=128_000,
        max_output_tokens=16_000,
        summary="免费，响应快，输出稳定。默认选它。",
        advisory_concurrency=20,
    ),
    ModelSpec(
        id="glm-4.7-flash",
        label="GLM-4.7-Flash",
        provider=GLM_PROVIDER,
        capability=TEXT,
        free=True,
        context_window=200_000,
        max_output_tokens=128_000,
        summary="免费，窗口更大、推理更强，但单次可能要等 30 秒以上。",
        advisory_concurrency=2,
    ),
    # ---- 视觉模型（课堂画面行为观察）----
    ModelSpec(
        id="glm-4v-flash",
        label="GLM-4V-Flash",
        provider=GLM_PROVIDER,
        capability=VISION,
        free=True,
        context_window=16_000,
        # 实测硬上限：max_tokens 超过 1024 会被拒（错误码 1210）。适配器按这里夹紧。
        max_output_tokens=1_024,
        summary="免费，响应快，输出干净。默认选它。",
        advisory_concurrency=10,
    ),
    ModelSpec(
        id="glm-4.6v-flash",
        label="GLM-4.6V-Flash",
        provider=GLM_PROVIDER,
        capability=VISION,
        free=True,
        context_window=128_000,
        max_output_tokens=32_000,
        summary="免费，识别更细，但免费档经常排队，可能反复重试。",
        advisory_concurrency=3,
    ),
    # ---- 离线选项：不联网、不产生费用（没有任何网络可用时的退路）----
    ModelSpec(
        id="local-qwen",
        label="本地 Qwen（离线）",
        provider=LOCAL_QWEN_PROVIDER,
        capability=VISION,
        free=True,
        context_window=32_000,
        max_output_tokens=1_024,
        summary="本机推理，数据不出机器；0.8B 能力有限，仅在无网络时使用。",
        requires_api_key=False,
    ),
    ModelSpec(
        id="local-qwen",
        label="本地 Qwen（离线）",
        provider=LOCAL_QWEN_PROVIDER,
        capability=TEXT,
        free=True,
        context_window=32_000,
        max_output_tokens=1_024,
        summary="本机推理，数据不出机器；0.8B 能力有限，仅在无网络时使用。",
        requires_api_key=False,
    ),
    ModelSpec(
        id="offline-deterministic",
        label="确定性占位（离线）",
        provider=OFFLINE_PROVIDER,
        capability=TEXT,
        free=True,
        context_window=8_000,
        max_output_tokens=1_024,
        summary="输出固定、可完全复现，用于跑通链路；不产生真实观察。",
        requires_api_key=False,
    ),
    ModelSpec(
        id="offline-deterministic",
        label="确定性占位（离线）",
        provider=OFFLINE_PROVIDER,
        capability=VISION,
        free=True,
        context_window=8_000,
        max_output_tokens=1_024,
        summary="输出固定、可完全复现，用于跑通链路；不产生真实观察。",
        requires_api_key=False,
    ),
)


def catalog() -> tuple[ModelSpec, ...]:
    """完整目录（含付费与已下线条目），供管理与文档使用。"""

    return CATALOG


def spec_for(
    model_id: str,
    capability: Capability | None = None,
    *,
    extra: Sequence[ModelSpec] = (),
) -> ModelSpec | None:
    """按 ID 查模型；给了 ``capability`` 时要求能力也匹配。

    同一 ID 可能对应多条记录（例如本地 Qwen 同时提供文本与视觉能力），
    因此带能力查询才是可靠的——否则会拿到「能看图」的那条去当文本模型用。

    ``extra`` 是本工作区的自建端点条目。刻意做成参数而不是模块级可变状态：
    目录是跨工作区共享的常量，往里塞「某用户私有的模型」会让另一个工作区
    在设置页看到不属于自己的条目。
    """

    normalized = (model_id or "").strip()
    if not normalized:
        return None
    for spec in (*CATALOG, *extra):
        if spec.id != normalized:
            continue
        if capability is None or spec.capability == capability:
            return spec
    return None


def selectable(
    capability: Capability,
    *,
    include_paid: bool = True,
    include_deprecated: bool = False,
    extra: Sequence[ModelSpec] = (),
) -> tuple[ModelSpec, ...]:
    """某个能力下的可选模型。

    默认**不包含已下线条目**：把 ``glm-4.5-flash`` 列在界面上会让人以为它还在，
    而它实际会被平台偷偷路由到别的模型——这正是「隐性依赖」的典型来源。
    传 ``include_paid=False`` 即「只要免费的」。
    """

    return tuple(
        spec
        for spec in (*CATALOG, *extra)
        if spec.capability == capability
        and (include_paid or spec.free)
        and (include_deprecated or not spec.deprecated)
    )


def default_for(capability: Capability) -> ModelSpec:
    """某能力的默认模型。"""

    wanted = DEFAULT_TEXT_MODEL if capability == TEXT else DEFAULT_VISION_MODEL
    spec = spec_for(wanted, capability)
    if spec is None:  # pragma: no cover - 目录被改坏时才会发生
        raise RuntimeError(f"目录里找不到 {capability} 的默认模型 {wanted!r}")
    return spec


def require_selection(
    capability: Capability,
    model_id: str | None,
    *,
    extra: Sequence[ModelSpec] = (),
) -> ModelSpec:
    """校验并返回选择结果；不合法时抛出 ``ValueError``（由 API 层转成 4xx）。

    三件事必须在这里挡住：
    1. 模型不在目录里 —— 否则一个手写的 ID 会被原样发给 Provider，
       报错信息将是「模型不存在」，排查时完全看不出问题出在自己这边；
    2. 模型存在但**能力不匹配** —— 例如把纯文本模型选作视觉模型。
       这是最容易犯也最致命的错：它不会在配置时失败，只会在跑任务时失败；
    3. 空值 —— 未选择时应显式回落到默认值，而不是把 ``None`` 传下去。
    """

    if not (model_id or "").strip():
        return default_for(capability)
    spec = spec_for(model_id, capability, extra=extra)
    if spec is not None:
        return spec
    same_id = spec_for(model_id, extra=extra)
    if same_id is not None:
        raise ValueError(
            f"{model_id} 是{_CAPABILITY_LABEL[same_id.capability]}模型，"
            f"不能用作{_CAPABILITY_LABEL[capability]}模型。"
            f"可选：{_candidate_list(capability, extra=extra)}"
        )
    raise ValueError(
        f"目录中没有模型 {model_id!r}；"
        f"{_CAPABILITY_LABEL[capability]}模型可选：{_candidate_list(capability, extra=extra)}"
    )


#: 能力 → 界面用语。内部枚举是 ``text`` / ``vision``，但它们不该出现在
#: 给用户看的消息里：说「text 不能用」既暴露了内部实现，也没告诉用户下一步
#: 该选什么。
_CAPABILITY_LABEL: dict[str, str] = {TEXT: "文本", VISION: "视觉"}


def _candidate_list(
    capability: Capability,
    limit: int = 6,
    *,
    extra: Sequence[ModelSpec] = (),
) -> str:
    """可用模型清单，免费优先——用户大多是在免费档里挑。"""

    options = sorted(
        selectable(capability, extra=extra), key=lambda spec: (not spec.free, spec.id)
    )
    names = [spec.id for spec in options[:limit]]
    if len(options) > limit:
        names.append("…")
    return "、".join(names)


def is_free(model_id: str) -> bool:
    """该 ID 是否处于免费档。未知 ID 返回 ``False``（不替它承诺免费）。"""

    spec = spec_for(model_id)
    return bool(spec and spec.free)


def public_view(
    capability: Capability,
    *,
    include_deprecated: bool = False,
    extra: Sequence[ModelSpec] = (),
) -> list[dict[str, object]]:
    """给前端的目录视图。只暴露界面需要的字段，不泄露内部实现。"""

    return [
        {
            "id": spec.id,
            "label": spec.label,
            # 自建端点条目要在界面上标出来源，否则用户分不清「平台内置」与
            # 「我填的那个地址」。
            "endpoint_id": spec.endpoint_id or None,
            "provider": spec.provider,
            "capability": spec.capability,
            "free": spec.free,
            "external": spec.is_external,
            "context_window": spec.context_window,
            "max_output_tokens": spec.max_output_tokens,
            "summary": spec.summary,
            "advisory_concurrency": spec.advisory_concurrency,
            "deprecated": spec.deprecated,
            "superseded_by": spec.superseded_by,
            "billing_hint": spec.billing_hint,
            "requires_api_key": spec.requires_api_key,
        }
        for spec in selectable(
            capability, include_deprecated=include_deprecated, extra=extra
        )
    ]


def custom_specs(
    *,
    endpoint_id: str,
    label: str,
    base_url: str,
    text_model: str | None = None,
    vision_model: str | None = None,
    is_loopback: bool,
    supports_vision: bool = True,
) -> tuple[ModelSpec, ...]:
    """把一个自建端点展开成目录条目。

    条目 ID 形如 ``custom:<endpoint_id>:vision``：把端点与能力都编进 ID，
    前端拿到的就是一个稳定的下拉取值，不需要再额外传端点参数。
    ``endpoint_id`` 之外**不带任何连接信息**——base_url 与密钥只在服务端
    按 ID 查库，永远不进入返回给浏览器的对象。
    """

    provider = (
        OPENAI_COMPATIBLE_LOOPBACK_PROVIDER if is_loopback else OPENAI_COMPATIBLE_PROVIDER
    )
    # 上下文窗口与输出上限不知道就按保守值报：界面拿它算「这段素材会不会
    # 超出窗口」，写一个大得离谱的数字会让这个提示失效。
    context_window = 32_000
    max_output = 4_096
    specs: list[ModelSpec] = []
    if text_model:
        specs.append(
            ModelSpec(
                id=f"custom:{endpoint_id}:text",
                label=f"{text_model}（自建端点）",
                provider=provider,
                capability=TEXT,
                free=False,
                context_window=context_window,
                max_output_tokens=max_output,
                summary=(
                    f"来自自建端点「{label}」的文本模型；"
                    "上下文窗口与计费按你自己部署的实际情况，平台不做假设。"
                ),
                billing_hint="自建端点：计费由你自己的部署决定，平台不记录金额。",
                # 自建端点通常无需密钥，也可能需要；不在目录层强制，
                # 由保存端点时的连通性测试给出真实结论。
                requires_api_key=False,
                endpoint_id=endpoint_id,
            )
        )
    if vision_model and supports_vision:
        specs.append(
            ModelSpec(
                id=f"custom:{endpoint_id}:vision",
                label=f"{vision_model}（自建端点）",
                provider=provider,
                capability=VISION,
                free=False,
                context_window=context_window,
                max_output_tokens=max_output,
                summary=(
                    f"来自自建端点「{label}」的视觉模型；"
                    "能否稳定产出六标签契约取决于该模型本身。"
                ),
                billing_hint="自建端点：计费由你自己的部署决定，平台不记录金额。",
                requires_api_key=False,
                endpoint_id=endpoint_id,
            )
        )
    return tuple(specs)

