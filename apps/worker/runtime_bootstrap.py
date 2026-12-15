"""按工作区选择装配模型适配器。

设计要点
--------
**文本模型与视觉模型分别装配。** 课堂行为检测要读图，报告问答只要文本；
把这两件事绑在同一个变量上（旧版就是 ``LOCAL_QWEN_MODEL_PATH`` 一个变量管两件事），
就必然出现「想换更强的问答模型，结果把视觉链路也换掉了」这种情况。

**适配器按模型缓存。** 每帧都新建一个 HTTP 客户端会丢掉连接池、放大 TLS 握手
开销；本地 Qwen 更严重——重建等于重新加载几个 GB 的权重。因此缓存按
``(provider, model, capability)`` 分桶。

**选不到模型时失败要吵。** 选了云端模型但没配 API Key 时直接抛
``CapabilityUnavailableError``，而不是悄悄退回占位模型：占位模型会产出
看起来正常的观察结果，那等于把「没配好」伪装成「分析完成」。
"""

from __future__ import annotations

import base64
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import UUID

from apps.api.config import AppSettings
from packages.model_gateway import (
    GLM_PROVIDER,
    LOCAL_QWEN_PROVIDER,
    OFFLINE_PROVIDER,
    OPENAI_COMPATIBLE_LOOPBACK_PROVIDER,
    OPENAI_COMPATIBLE_PROVIDER,
    TEXT,
    VISION,
    ChatMessage,
    ChatRequest,
    EgressDenied,
    FakeModelGateway,
    FunAsrHttpAdapter,
    GlmAdapter,
    InvocationContext,
    LocalQwen35Adapter,
    ModelSpec,
    OpenAICompatibleAdapter,
    RapidOcrAdapter,
    StructuredVisionRequest,
    api_key_from_env,
    base_url_from_env,
    default_for,
    free_pricing,
    require_selection,
)
from packages.model_gateway.errors import CapabilityUnavailableError
from packages.model_gateway.interfaces import ChatModel, VisionModel
from packages.model_gateway.raw_responses import DirectoryRawResponseSink
from packages.object_storage import (
    FileObjectStore,
    InMemoryObjectStore,
    MinioObjectStore,
    ObjectStorageService,
)
from packages.persistence import create_db_engine, make_session_factory
from packages.persistence.model_endpoints import endpoint_for_spec, endpoint_specs
from packages.persistence.policies import resolve_models

from .runtime import RuntimeWorker

logger = logging.getLogger(__name__)

#: Values that mean "no real checkpoint configured" — the shipped .env placeholder
#: is included on purpose so a fresh clone never tries to load a fake path.
_PLACEHOLDER_MODEL_PATHS = frozenset(
    {"", "none", "null", "replace-with-local-qwen-checkpoint-path"}
)

#: 适配器缓存。键是 ``(provider, model, capability)``。
_ADAPTERS: dict[tuple[str, str, str], Any] = {}
_ADAPTERS_LOCK = threading.Lock()


def _raw_sink() -> DirectoryRawResponseSink:
    return DirectoryRawResponseSink(
        Path(os.getenv("EVIDENCECLASS_RAW_RESPONSE_DIR", "runs/raw-responses"))
    )


@dataclass(frozen=True)
class _EndpointConn:
    """自建端点的连接信息。

    刻意不放进 ``ModelSpec``：那个对象会被 ``public_view`` 直接序列化成
    接口返回值发给浏览器，把 base_url 与 api_key 塞进去等于把密钥上屏。
    这里只在本模块内部按 ``spec.endpoint_id`` 查出来用一次。
    """

    base_url: str
    api_key: str
    model: str


def _custom_connection(
    sessions: Any,
    workspace_id: UUID | str | None,
    spec: ModelSpec,
) -> _EndpointConn | None:
    """按目录条目取回自建端点的连接信息。内置模型返回 ``None``。"""

    if not spec.endpoint_id:
        return None
    if sessions is None or workspace_id is None:
        raise CapabilityUnavailableError(
            f"选择了自建端点模型 {spec.label}，但当前调用没有工作区上下文，"
            "无法读取该端点的地址与密钥。"
        )
    with sessions() as session:
        row = endpoint_for_spec(session, UUID(str(workspace_id)), spec.endpoint_id)
        if row is None:
            raise CapabilityUnavailableError(
                f"自建端点（{spec.label}）已被删除或不属于当前工作区。"
                "请在设置里重新选择模型。"
            )
        # 在这里拷成不可变值：ORM 对象随 session 关闭而失效，
        # 装配发生在另一个时刻，拿到半死的对象只会在调用时炸。
        return _EndpointConn(
            base_url=row.base_url,
            api_key=row.api_key or "",
            model=(row.vision_model if spec.capability == VISION else row.text_model) or "",
        )


def _build_adapter(
    spec: ModelSpec,
    capability: str,
    *,
    connection: _EndpointConn | None = None,
) -> Any:
    """按目录条目构造适配器。未配置好时抛 ``CapabilityUnavailableError``。"""

    if spec.provider in {OPENAI_COMPATIBLE_PROVIDER, OPENAI_COMPATIBLE_LOOPBACK_PROVIDER}:
        # 自建端点（OpenAI 兼容协议）。地址与密钥来自 ``model_endpoints``，
        # 只能是运行时查出来的，不能写在目录里。
        if connection is None or not connection.base_url:
            raise CapabilityUnavailableError(
                f"选择了自建端点模型 {spec.label}，但读不到端点地址。"
                "请在设置 → 模型与端点里重新保存该端点。"
            )
        if not connection.model:
            raise CapabilityUnavailableError(
                f"自建端点没有为「{spec.capability}」配置模型名。"
                "请在设置里补上该能力对应的模型名（例如 qwen2.5-vl-7b）。"
            )
        return OpenAICompatibleAdapter(
            # OpenAI SDK 不接受空 Key；本机 Ollama / vLLM 通常不校验 Key，
            # 这里给一个显式占位串而不是空值——它是 SDK 的必填参数，
            # 不代表任何凭据，也不会被记录成密钥。
            api_key=connection.api_key or "not-required",
            base_url=connection.base_url,
            model=connection.model,
            raw_response_sink=_raw_sink(),
            provider=spec.provider,
            # 自建端点的单价由部署方决定，平台不掌握 → None（未知）。
            # 写成 0 会让成本报表显示「这些调用免费」，那是替用户编了一个结论。
            pricing=None,
        )

    if spec.provider == GLM_PROVIDER:
        api_key = api_key_from_env()
        if not api_key:
            raise CapabilityUnavailableError(
                f"选择了云端模型 {spec.label}，但没有找到智谱 API Key。"
                "请在 .env.local 里配置 GLM_API_KEY（智谱开放平台 → API Keys 新建），"
                "或改选「本地 Qwen」/「确定性占位」离线模型。"
            )
        return GlmAdapter(
            api_key=api_key,
            base_url=base_url_from_env(),
            model=spec.id,
            capability=capability,
            raw_response_sink=_raw_sink(),
            # 免费档的费用是**已知的 0**，付费档我们不掌握实时价格 →
            # None（未知）。把未知写成 0 会让成本报表看起来「免费」。
            pricing=free_pricing() if spec.free else None,
            # 每个模型的 max_tokens 硬上限不同，交给适配器夹紧。
            max_output_tokens=spec.max_output_tokens,
        )

    if spec.provider == LOCAL_QWEN_PROVIDER:
        configured = os.getenv("LOCAL_QWEN_MODEL_PATH", "").strip()
        if configured.lower() in _PLACEHOLDER_MODEL_PATHS:
            # 这里原本返回 ``FakeModelGateway()``，与文件头的设计承诺「选不到模型时失败要吵」
            # 直接矛盾。后果是：占位模型不读 ``response_schema``，产出固定 fixture，
            # 任务却照常走到 SUCCEEDED，报告里出现看起来正常的数字。对使用者，这等于把
            # 「没配好」伪装成「分析完成」；对实验，这会让一条误配置把假数据写进论文。
            # 明确要求离线占位的场景（CI、演示）请显式选择 OFFLINE_PROVIDER，
            # 那是主动选择，而这里是被动兜底——两者不能合并。
            raise CapabilityUnavailableError(
                f"选择了本地模型 {spec.label}，但 LOCAL_QWEN_MODEL_PATH 未配置。"
                "请在 .env.local 里填写权重路径；"
                "若确实需要离线占位模型（输出固定 fixture，不读素材），"
                "请在设置里显式选择「确定性占位」。"
            )
        try:
            started = perf_counter()
            adapter = LocalQwen35Adapter(model_path=configured, raw_response_sink=_raw_sink())
        except Exception as exc:  # noqa: BLE001 - 权重/依赖缺失不应让整个服务起不来
            raise CapabilityUnavailableError(
                f"本地模型加载失败（{type(exc).__name__}: {exc}）；"
                "请在设置里改用云端模型，或检查 LOCAL_QWEN_MODEL_PATH。"
            ) from exc
        # 权重加载是本机实测最贵的一步（1.77 GB，冷启动约 45 秒）。记下耗时，
        # 让「慢」有据可查，而不是靠感觉猜是加载慢还是推理慢。
        logger.info(
            "本地模型已加载：%s（%.1f 秒，此后同一进程内复用）",
            configured,
            perf_counter() - started,
        )
        return adapter

    if spec.provider == OFFLINE_PROVIDER:
        # 显式选择的占位模型是合法的离线档，但必须让下游知道这不是观测结果。
        # ``provider == "fake"`` 会经由 ``_describe_answer_source`` 标成
        # ``offline-fixture``，并写进 ``evidence_items.model_revision``（fixture.v0.1）。
        logger.warning(
            "已显式选择离线占位模型 %s：输出为固定 fixture，不反映素材内容，"
            "不得作为任何观测结论或实验数据使用。",
            spec.id,
        )
        return FakeModelGateway()

    raise CapabilityUnavailableError(f"不支持的模型 Provider：{spec.provider}")


def _cached_adapter(
    spec: ModelSpec,
    capability: str,
    *,
    connection: _EndpointConn | None = None,
) -> Any:
    key = _adapter_cache_key(spec, capability, connection=connection)
    with _ADAPTERS_LOCK:
        existing = _ADAPTERS.get(key)
        if existing is not None:
            return existing
    # 构造放在锁外：加载本地权重或建连接池可能要几秒，持锁会阻塞其他工作区。
    built = _build_adapter(spec, capability, connection=connection)
    with _ADAPTERS_LOCK:
        return _ADAPTERS.setdefault(key, built)


def _adapter_cache_key(
    spec: ModelSpec,
    capability: str,
    *,
    connection: _EndpointConn | None = None,
) -> tuple[str, str, str]:
    """缓存键。

    本地模型的权重路径必须进键：只按 ``provider/id`` 缓存的话，改了
    ``LOCAL_QWEN_MODEL_PATH`` 之后仍会拿到上一次加载的权重——现象是「换了模型但
    输出没变」，比慢得多的问题更难查。

    自建端点同理：改 base_url 或模型名之后必须重建客户端，否则请求仍发往旧地址。
    """

    if spec.provider == LOCAL_QWEN_PROVIDER:
        # 路径进键：换了权重必须重新加载，否则「换了模型但输出没变」。
        weight_path = os.getenv("LOCAL_QWEN_MODEL_PATH", "").strip()
        return (spec.provider, f"{spec.id}@{weight_path}", capability)
    if spec.provider in {OPENAI_COMPATIBLE_PROVIDER, OPENAI_COMPATIBLE_LOOPBACK_PROVIDER}:
        base_url = connection.base_url if connection else ""
        model = connection.model if connection else ""
        return (spec.provider, f"{spec.id}@{base_url}|{model}", capability)
    return (spec.provider, spec.id, capability)


def clear_adapter_cache() -> None:
    """清空缓存。切换 API Key 或模型后由调用方触发，确保新配置立刻生效。"""

    with _ADAPTERS_LOCK:
        _ADAPTERS.clear()


def warmup_models() -> dict[str, Any]:
    """把默认文本/视觉模型的权重预先加载进内存。

    本机实测（2026-11-13，Qwen3.5-0.8B / CPU）：冷加载 **45.7 秒**，同进程第二次
    加载 6.9 秒，一次 48 token 的生成 3.8 秒。也就是说任务里最长的等待是加载，
    不是推理。适配器本身已经按 ``(provider, model, capability)`` 缓存，因此
    **同一个进程只付一次**；这里做的事是把这一次挪到服务启动时。

    由 ``EVIDENCECLASS_WARM_MODELS=1`` 显式开启：默认不开，因为 CI 和纯结构化
    任务根本不需要权重，替它们加载 1.77 GB 纯属浪费。失败不致命——记下原因即可，
    真正的任务路径仍会按原来的方式报错。
    """

    report: dict[str, Any] = {}
    for capability in (TEXT, VISION):
        spec = default_for(capability)
        started = perf_counter()
        try:
            _cached_adapter(spec, capability)
        except Exception as exc:  # noqa: BLE001 - 预热失败不该阻止服务启动
            report[capability] = {
                "model": spec.id,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            logger.warning("模型预热失败 %s（%s）：%s", capability, spec.id, exc)
            continue
        seconds = round(perf_counter() - started, 1)
        report[capability] = {"model": spec.id, "ok": True, "seconds": seconds}
        logger.info("模型预热完成 %s（%s）：%.1f 秒", capability, spec.id, seconds)
    return report


def _workspace_extra_specs(
    sessions: Any, workspace_id: UUID | str | None
) -> tuple[ModelSpec, ...]:
    """该工作区自建端点展开出的目录条目。没有上下文时返回空。"""

    if sessions is None or workspace_id is None:
        return ()
    with sessions() as session:
        return endpoint_specs(session, UUID(str(workspace_id)))


def resolve_workspace_models(
    sessions: Any, workspace_id: UUID | str | None
) -> tuple[ModelSpec, ModelSpec]:
    """解析该工作区实际生效的 ``(文本模型, 视觉模型)``。

    没有工作区上下文（例如单进程脚本、测试）时直接返回目录默认值。
    """

    chat_id = vision_id = None
    extra: tuple[ModelSpec, ...] = ()
    if sessions is not None and workspace_id is not None:
        with sessions() as session:
            workspace_uuid = UUID(str(workspace_id))
            chat_id, vision_id = resolve_models(session, workspace_uuid)
            # 自建端点必须参与解析：否则选了它会被判成「目录里没有这个模型」，
            # 而那正是它刚在设置页被选中的时刻。
            extra = endpoint_specs(session, workspace_uuid)
    return (
        require_selection(TEXT, chat_id or default_for(TEXT).id, extra=extra),
        require_selection(VISION, vision_id or default_for(VISION).id, extra=extra),
    )


def build_chat_model(
    *, sessions: Any = None, workspace_id: UUID | str | None = None, model_id: str | None = None
) -> ChatModel:
    """报告问答使用的对话模型。"""

    if model_id:
        spec = require_selection(
            TEXT, model_id, extra=_workspace_extra_specs(sessions, workspace_id)
        )
    else:
        spec = resolve_workspace_models(sessions, workspace_id)[0]
    return _cached_adapter(
        spec, TEXT, connection=_custom_connection(sessions, workspace_id, spec)
    )


def build_vision_model(
    *, sessions: Any = None, workspace_id: UUID | str | None = None, model_id: str | None = None
) -> VisionModel:
    """图片/视频感知链路使用的视觉模型。"""

    if model_id:
        spec = require_selection(
            VISION, model_id, extra=_workspace_extra_specs(sessions, workspace_id)
        )
    else:
        spec = resolve_workspace_models(sessions, workspace_id)[1]
    return _cached_adapter(
        spec, VISION, connection=_custom_connection(sessions, workspace_id, spec)
    )


def make_vision_resolver(sessions: Any) -> Callable[[UUID], VisionModel | None]:
    """给 worker 用的解析器：按 workspace_id 取视觉模型。

    把「选哪个模型」推迟到运行时，是因为 worker 构造发生在应用启动时，
    那时还不知道任务属于哪个工作区。
    """

    def _resolve(workspace_id: UUID) -> VisionModel | None:
        return build_vision_model(sessions=sessions, workspace_id=workspace_id)

    return _resolve


#: 兼容旧调用点：``real_model_configured()`` 原本表示「配了本地检查点」。
#: 现在模型能力来源不止本地一种，因此语义改为「是否存在任何可用的真实模型」。
def real_model_configured() -> bool:
    """当前是否存在可用的真实模型（云端 Key 或本地检查点）。"""

    if api_key_from_env():
        return True
    configured = os.getenv("LOCAL_QWEN_MODEL_PATH", "").strip().lower()
    return configured not in _PLACEHOLDER_MODEL_PATHS


def describe_active_models() -> dict[str, Any]:
    """当前进程的模型配置概览，供启动日志与自检接口使用。"""

    return {
        "glm_api_key_configured": bool(api_key_from_env()),
        "glm_base_url": base_url_from_env(),
        "local_qwen_configured": bool(
            os.getenv("LOCAL_QWEN_MODEL_PATH", "").strip().lower() not in _PLACEHOLDER_MODEL_PATHS
        ),
        "default_chat_model": default_for(TEXT).id,
        "default_vision_model": default_for(VISION).id,
        "funasr_base_url": os.getenv("FUNASR_BASE_URL", "").strip(),
    }


#: 自检图片的边长。
_PROBE_IMAGE_SIDE = 64


def _probe_image_uri() -> str:
    """生成自检用的合成图片（一张纯灰小图）。

    刻意**不硬编码 base64 常量**。手写的常量很容易只对上 PNG 魔数、而 IDAT/CRC
    是坏的，症状是 Provider 回一句「图片输入格式/解析错误」——看起来像 Provider
    或适配器的问题，实际是测试素材本身坏了。（本次开发就踩过这个坑：一个 70 字节的
    常量魔数正确，Pillow 一读就报 ``broken data stream when reading image file``。）

    现场用 Pillow 生成，格式一定合法；而且这张图与教学内容完全无关、不含任何课堂
    素材，因此自检可以安全地对外发起请求。

    缺少 Pillow 时抛 ``CapabilityUnavailableError``：视觉自检必须真的发一张图，
    发不出就如实说「无法自检」，绝不能用一张坏图冒充。
    """

    try:
        import io as _io

        from PIL import Image
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的提示
        raise CapabilityUnavailableError(
            "缺少 Pillow，无法生成视觉自检用的图片。请安装 Pillow（或依赖齐全的 "
            "media-models 附加包）后重试。"
        ) from exc

    image = Image.new("RGB", (_PROBE_IMAGE_SIDE, _PROBE_IMAGE_SIDE), (200, 200, 200))
    buffer = _io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def probe_model(
    model_id: str,
    capability: str,
    *,
    sessions: Any = None,
    workspace_id: UUID | str | None = None,
) -> dict[str, Any]:
    """对某个模型做一次最小可用性自检。

    为什么值得单独做这件事：模型 ID 在国内站与国际站并不一致
    （``glm-4-flash-250414`` 只在国内站有），而且平台会静默地把已下线模型的
    请求路由到别的模型。不实际发一次请求，「Key 对不对」「这个 ID 在不在」
    「这张卡能不能调」都只能靠跑一整次分析去发现——那要等到几十分钟之后。

    ``sessions`` / ``workspace_id`` 用于自建端点：它的地址与密钥存在工作区里，
    不带上下文就无从构造请求。
    """

    started = perf_counter()
    try:
        spec = require_selection(
            capability, model_id, extra=_workspace_extra_specs(sessions, workspace_id)
        )
    except ValueError as exc:
        return {"ok": False, "model": model_id, "capability": capability, "detail": str(exc)}

    try:
        adapter = _cached_adapter(
            spec, capability, connection=_custom_connection(sessions, workspace_id, spec)
        )
    except CapabilityUnavailableError as exc:
        return {"ok": False, "model": spec.id, "capability": capability, "detail": str(exc)}

    context = InvocationContext(
        prompt_version="connectivity-probe.v1",
        config_version="connectivity-probe.v1",
        timeout_seconds=30.0,
        # 128 而不是 64：视觉契约的 JSON 相当长，给太少会让模型的话被截断，
        # 于是自检报「输出无法解析」——那是自检自己的参数问题，不是链路问题。
        max_output_tokens=128,
    )
    try:
        if capability == TEXT:
            adapter.chat(
                ChatRequest(
                    messages=[
                        ChatMessage(role="user", content="回复一个 JSON：{\"ok\": true}"),
                    ],
                    response_schema={
                        "type": "object",
                        "properties": {"ok": {"type": "boolean"}},
                        "required": ["ok"],
                    },
                    context=context,
                )
            )
        else:
            # 视觉自检走 ``observe_structured`` 配一个**极简 Schema**，而不是
            # ``observe`` 的课堂观察契约。
            #
            # 原因：自检要回答的是「这个 Key 与模型 ID 能不能调通、图片收不收」，
            # 而不是「它能不能产出一份合格的课堂观察」。把完整课堂契约压给一张
            # 纯灰合成图，模型得凭空把人数、行为、证据、边界全都编一遍——它要么
            # 漏字段、要么写得前后矛盾，于是自检因为**业务契约**失败，而链路其实
            # 是通的。用简 Schema 才测的是链路本身。
            adapter.observe_structured(
                StructuredVisionRequest(
                    image_refs=[_probe_image_uri()],
                    instruction=(
                        "这是一张纯灰色的合成测试图，用于验证接口连通性。"
                        "只需确认你收到了图片，并按要求返回 JSON。"
                    ),
                    response_schema={
                        "type": "object",
                        "properties": {
                            "ok": {"type": "boolean"},
                            "seen": {"type": "string"},
                        },
                        "required": ["ok", "seen"],
                    },
                    schema_name="connectivity_probe",
                    context=context,
                )
            )
    except EgressDenied as exc:
        # 出境策略拦下时如实说明「测试没有执行」，而不是报成「模型不可用」——
        # 后者会让人去查 Key 和模型 ID，而真正要改的其实是策略。
        return {
            "ok": False,
            "model": spec.id,
            "capability": capability,
            "detail": (
                f"当前工作区出境策略不允许外发，自检未执行（{exc}）。"
                "选定云端模型前请先把出境策略调整为「允许文本外发」或「允许影像外发」。"
            ),
        }
    except Exception as exc:  # noqa: BLE001 - 自检要如实回报任何失败
        return {
            "ok": False,
            "model": spec.id,
            "capability": capability,
            "detail": f"{type(exc).__name__}: {exc}",
        }

    return {
        "ok": True,
        "model": spec.id,
        "capability": capability,
        "detail": f"调用成功（{spec.label}）",
        "latency_ms": round((perf_counter() - started) * 1000, 1),
    }


def build_asr_model() -> Any:
    """语音转写使用的 ASR 模型。

    保持本地 FunASR：智谱的云端语音识别（GLM-ASR-2512）按量计费，不在免费档内，
    而本项目对课堂音频的处理原则是「能不出机器就不出机器」。未配置
    ``FUNASR_BASE_URL`` 时返回 ``None``——此时视频分析只产出画面证据，
    界面会如实标注「未启用语音」，而不是伪造转写结果。

    FunASR 的 HTTP 服务默认端口是 8000，与本项目的 API 冲突，
    因此部署时要用别的端口（例如 9002）并在这里通过环境变量指定。
    """

    base_url = os.getenv("FUNASR_BASE_URL", "").strip()
    if not base_url:
        return None
    return FunAsrHttpAdapter(
        base_url=base_url,
        raw_response_sink=_raw_sink(),
        model_alias=os.getenv("FUNASR_MODEL_ALIAS", "fun-asr-nano"),
    )


def build_ocr_model() -> Any:
    """画面文字识别模型（纯本地 onnx，不产生数据出境）。

    同样保持本地：智谱的 GLM-OCR 按量计费。板书与投影文字留在本机处理，
    既省钱也符合「课堂影像不外发」的默认取向。

    构造时会加载 onnx 模型；依赖缺失时返回 ``None``——只跳过文字证据，
    不让整个 worker 启动失败。
    """

    try:
        return RapidOcrAdapter(raw_response_sink=_raw_sink())
    except Exception:  # noqa: BLE001 - 可选依赖缺失不应中断 worker 启动
        return None


def _build_object_store(settings: AppSettings):
    """Pick the object-store backend the same way the API process does."""

    if settings.object_store_backend == "minio":
        return MinioObjectStore(
            endpoint=settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            bucket=settings.minio_bucket,
            secure=settings.minio_secure,
        )
    if settings.object_store_backend in {"file", "filesystem", "local"}:
        return FileObjectStore(root=settings.object_store_dir)
    return InMemoryObjectStore()


def build_worker() -> RuntimeWorker:
    settings = AppSettings.from_env()
    engine = create_db_engine(settings.database_url)
    sessions = make_session_factory(engine)
    store = _build_object_store(settings)
    for line in describe_active_models().items():
        logger.info("模型配置 %s = %s", *line)
    if os.getenv("EVIDENCECLASS_WARM_MODELS", "").strip() in {"1", "true", "TRUE", "yes"}:
        # 把 45 秒的权重加载挪到启动阶段，代价是启动变慢、收益是第一个任务不再卡。
        # 显式开关而不是默认开：结构化任务与 CI 完全不需要权重。
        logger.info("按 EVIDENCECLASS_WARM_MODELS 预热模型……")
        warmup_models()
    return RuntimeWorker(
        sessions,
        ObjectStorageService(store, sessions),
        asr_model=build_asr_model(),
        ocr_model=build_ocr_model(),
        vision_model_resolver=make_vision_resolver(sessions),
        max_attempts=settings.max_attempts,
        retry_base_delay_seconds=settings.retry_base_delay_seconds,
        retry_max_delay_seconds=settings.retry_max_delay_seconds,
        tool_retries=settings.agent_tool_retries,
        model_retries=settings.agent_model_retries,
    )
