"""Stable classification of failures for API, worker and UI callers.

设计原则（对齐主流 Agent 平台的做法）：**失败的处置方式由后端决定，前端只负责渲染。**

过去的做法是「把异常类名当错误码存下来，前端再猜怎么处理」：worker 用
``type(exc).__name__`` 得到 ``OperationalError``，界面拿到这个字符串后，对所有
错误一律显示同一句「请检查媒体格式和大小，再重新运行」。于是一个「数据库缺列」
的错误被显示成「素材有问题」，用户反复重新上传、重新运行，每次都以同样的方式
失败——因为真正的处置方式（重启服务让结构自愈）从来没有被表达出来。

这个模块把「一个失败是什么、要不要重试、用户应该做什么」收敛成一张**目录表**：

* ``code`` —— 稳定的机器码，用于统计与告警；
* ``category`` —— 归属层（输入／媒体／结构／数据库／模型／队列／预算／权限／内部），
  用于错误切片分析；
* ``retryable`` —— 是否值得重试；
* ``resolution`` —— 运行时该如何降级（RETRY / BACKPRESSURE / DEGRADE / FAIL / NEEDS_REVIEW）；
* ``user_action`` —— **界面应当呈现的动作**，由后端给出，不允许前端自己发明；
* ``hint`` —— 一句可直接展示给用户的原因说明。

新增失败类型时只改 ``_FAILURE_SPECS`` 一处，API、worker 与界面自动保持一致。
"""

from __future__ import annotations

import subprocess
from dataclasses import asdict, dataclass

from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as SqlAlchemyTimeoutError

from packages.model_gateway.errors import ModelGatewayError

#: 运行时降级策略。
RETRY = "RETRY"
BACKPRESSURE = "BACKPRESSURE"
DEGRADE = "DEGRADE"
FAIL = "FAIL"
NEEDS_REVIEW = "NEEDS_REVIEW"

#: 失败归属层。用于错误切片与「哪一层出的问题」统计。
CATEGORY_INPUT = "INPUT"
CATEGORY_MEDIA = "MEDIA"
CATEGORY_SCHEMA = "SCHEMA"
CATEGORY_DATABASE = "DATABASE"
CATEGORY_MODEL = "MODEL"
CATEGORY_BROKER = "BROKER"
CATEGORY_BUDGET = "BUDGET"
CATEGORY_PERMISSION = "PERMISSION"
CATEGORY_RETRIEVAL = "RETRIEVAL"
CATEGORY_INTERNAL = "INTERNAL"
CATEGORY_STORAGE = "STORAGE"

#: 界面可渲染的处置动作。后端给出，前端不再自行猜测。
ACTION_RETRY = "RETRY"
ACTION_WAIT_AND_RETRY = "WAIT_AND_RETRY"
ACTION_FIX_MEDIA = "FIX_MEDIA"
ACTION_FIX_INPUT = "FIX_INPUT"
ACTION_RESTART_TO_HEAL = "RESTART_TO_HEAL"
ACTION_CONTACT_SUPPORT = "CONTACT_SUPPORT"
ACTION_NONE = "NONE"


@dataclass(frozen=True)
class FailureSpec:
    """一种失败的完整定义：它是什么，以及各方该怎么做。"""

    code: str
    category: str
    retryable: bool
    resolution: str
    user_action: str
    hint: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class ReliabilityVerdict:
    """一次具体失败经分类后的结论，直接用于持久化与展示。"""

    code: str
    retryable: bool
    resolution: str
    reason: str
    category: str = CATEGORY_INTERNAL
    user_action: str = ACTION_CONTACT_SUPPORT
    hint: str = ""

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _spec(
    code: str,
    category: str,
    retryable: bool,
    resolution: str,
    user_action: str,
    hint: str,
) -> FailureSpec:
    return FailureSpec(code, category, retryable, resolution, user_action, hint)


#: 失败目录：唯一事实来源。新增失败类型只改这里。
_FAILURE_SPECS: dict[str, FailureSpec] = {
    # —— 库结构：本项目实际踩过的坑 ——
    "DB_SCHEMA_DRIFT": _spec(
        "DB_SCHEMA_DRIFT",
        CATEGORY_SCHEMA,
        False,
        FAIL,
        ACTION_RESTART_TO_HEAL,
        "数据库结构与当前代码不一致（缺列或约束过期）。重启服务时会自动补齐结构，"
        "不需要重新上传素材或重新运行任务。",
    ),
    "DB_OPERATIONAL_ERROR": _spec(
        "DB_OPERATIONAL_ERROR",
        CATEGORY_DATABASE,
        False,
        FAIL,
        ACTION_CONTACT_SUPPORT,
        "数据库拒绝了本次操作。请查看服务端日志确认具体语句与原因。",
    ),
    "DB_CONNECTION_EXHAUSTED": _spec(
        "DB_CONNECTION_EXHAUSTED",
        CATEGORY_DATABASE,
        True,
        BACKPRESSURE,
        ACTION_WAIT_AND_RETRY,
        "数据库连接已用尽。稍等片刻后再重新运行即可，重复提交会加重排队。",
    ),
    # —— 媒体：素材本身的问题 ——
    "MEDIA_UNSUPPORTED": _spec(
        "MEDIA_UNSUPPORTED",
        CATEGORY_MEDIA,
        False,
        FAIL,
        ACTION_FIX_MEDIA,
        "该素材的格式或编码不受支持。请换一份常见格式（如 MP4/H.264）的视频或图片。",
    ),
    "MEDIA_CORRUPT": _spec(
        "MEDIA_CORRUPT",
        CATEGORY_MEDIA,
        False,
        FAIL,
        ACTION_FIX_MEDIA,
        "素材无法完整解码，文件可能已损坏或未上传完整。请重新导出一份后上传。",
    ),
    "MEDIA_LIMIT_EXCEEDED": _spec(
        "MEDIA_LIMIT_EXCEEDED",
        CATEGORY_MEDIA,
        False,
        FAIL,
        ACTION_FIX_MEDIA,
        "素材超出当前允许的时长或大小上限。请裁剪或压缩后重新上传。",
    ),
    "MEDIA_TOOL_UNAVAILABLE": _spec(
        "MEDIA_TOOL_UNAVAILABLE",
        CATEGORY_MEDIA,
        True,
        DEGRADE,
        ACTION_RESTART_TO_HEAL,
        "服务端缺少所需的媒体处理组件（如 FFmpeg）。安装或修复后重启服务即可。",
    ),
    "SUBPROCESS_STUCK": _spec(
        "SUBPROCESS_STUCK",
        CATEGORY_MEDIA,
        False,
        DEGRADE,
        ACTION_FIX_MEDIA,
        "媒体处理超过时间预算被终止。素材可能过大或编码异常，建议换一份更短的素材。",
    ),
    # —— 模型 ——
    "MODEL_RATE_LIMITED": _spec(
        "MODEL_RATE_LIMITED",
        CATEGORY_MODEL,
        True,
        RETRY,
        ACTION_WAIT_AND_RETRY,
        "模型服务触发限流。稍后重试即可。",
    ),
    "MODEL_UNAVAILABLE": _spec(
        "MODEL_UNAVAILABLE",
        CATEGORY_MODEL,
        True,
        RETRY,
        ACTION_RESTART_TO_HEAL,
        "模型服务当前不可用。请确认本地模型进程已启动，然后重新运行。",
    ),
    "MODEL_BUDGET_EXCEEDED": _spec(
        "MODEL_BUDGET_EXCEEDED",
        CATEGORY_BUDGET,
        False,
        DEGRADE,
        ACTION_FIX_INPUT,
        "本次分析触发了模型调用预算上限。请缩短素材或调整预算配置后重试。",
    ),
    "BUDGET_EXCEEDED": _spec(
        "BUDGET_EXCEEDED",
        CATEGORY_BUDGET,
        False,
        DEGRADE,
        ACTION_FIX_INPUT,
        "本次运行超出预设的步数或时长预算。请缩小任务范围后重试。",
    ),
    # —— 本机存储 ——
    # 磁盘写不进去（目录不存在、权限不足、Windows 260 字符路径上限）曾经被并到
    # 「队列不可达」里，用户会去查队列服务，而问题其实在本机路径上。
    "STORAGE_IO_ERROR": _spec(
        "STORAGE_IO_ERROR",
        CATEGORY_STORAGE,
        True,
        RETRY,
        ACTION_RESTART_TO_HEAL,
        "本机存储读写失败：请检查磁盘剩余空间、对象目录权限，"
        "以及路径长度（Windows 上限 260 字符）。修复后重新运行即可。",
    ),
    # —— 队列与依赖 ——
    "BROKER_UNAVAILABLE": _spec(
        "BROKER_UNAVAILABLE",
        CATEGORY_BROKER,
        True,
        BACKPRESSURE,
        ACTION_WAIT_AND_RETRY,
        "任务队列或网络依赖不可达。稍后重试；持续出现请检查队列服务。",
    ),
    "QUEUE_OVERLOADED": _spec(
        "QUEUE_OVERLOADED",
        CATEGORY_BROKER,
        True,
        BACKPRESSURE,
        ACTION_WAIT_AND_RETRY,
        "当前排队任务过多，已触发限流。请等待已有任务完成后再提交。",
    ),
    # —— 需要人工介入 ——
    "AGENT_RUN_FAILED": _spec(
        "AGENT_RUN_FAILED",
        CATEGORY_INTERNAL,
        True,
        RETRY,
        ACTION_RETRY,
        "本次运行没有产出可发布的结果。可以直接重新运行；若反复失败，请查看该运行的步骤时间线。",
    ),
    "WORKER_INTERRUPTED": _spec(
        "WORKER_INTERRUPTED",
        CATEGORY_INTERNAL,
        True,
        RETRY,
        ACTION_RETRY,
        "执行被中断，但检查点已保存。重新运行会从中断处继续，不会从头再来。",
    ),
    "NEEDS_HUMAN_REVIEW": _spec(
        "NEEDS_HUMAN_REVIEW",
        CATEGORY_INTERNAL,
        False,
        NEEDS_REVIEW,
        ACTION_NONE,
        "该结论需要人工复核后才能发布。请在「人工复核」中给出决定。",
    ),
    # —— 权限与出口策略 ——
    "EGRESS_DENIED": _spec(
        "EGRESS_DENIED",
        CATEGORY_PERMISSION,
        False,
        FAIL,
        ACTION_CONTACT_SUPPORT,
        "该请求被模型出口策略拦截（不允许访问外部服务）。请改用本地模型或调整策略配置。",
    ),
    "PERMISSION_DENIED": _spec(
        "PERMISSION_DENIED",
        CATEGORY_PERMISSION,
        False,
        FAIL,
        ACTION_NONE,
        "当前账号或工作空间没有执行该操作的权限。",
    ),
    # —— 知识检索 ——
    "RETRIEVAL_SOURCE_UNAVAILABLE": _spec(
        "RETRIEVAL_SOURCE_UNAVAILABLE",
        CATEGORY_RETRIEVAL,
        False,
        DEGRADE,
        ACTION_FIX_INPUT,
        "引用的知识来源不可用或未发布。请先在「知识库」中确认该来源处于已发布状态。",
    ),
    # —— 输入与其它 ——
    "INVALID_INPUT": _spec(
        "INVALID_INPUT",
        CATEGORY_INPUT,
        False,
        FAIL,
        ACTION_FIX_INPUT,
        "请求参数不合法。请检查提交内容后重试。",
    ),
    "CONFLICT": _spec(
        "CONFLICT",
        CATEGORY_INPUT,
        False,
        FAIL,
        ACTION_NONE,
        "该操作与已有记录冲突（例如重复提交）。",
    ),
    "UNCLASSIFIED_INFRASTRUCTURE_ERROR": _spec(
        "UNCLASSIFIED_INFRASTRUCTURE_ERROR",
        CATEGORY_INTERNAL,
        False,
        FAIL,
        ACTION_CONTACT_SUPPORT,
        "发生了未归类的内部错误。请把本次运行 ID 连同服务端日志一起反馈。",
    ),
}

#: 出现这些片段说明「库结构与代码不一致」，而不是素材或网络问题。
_SCHEMA_DRIFT_HINTS = (
    "has no column named",
    "no such column",
    "no such table",
    "not null constraint failed",
)

_DB_EXHAUSTION_HINTS = (
    "too many clients",
    "connection pool",
    "remaining connection slots",
    "max_connections",
    "pool timed out",
    "connection refused",
    "server closed the connection",
    "database is locked",
)

#: 领域异常基类名 → 失败码。按 ``__mro__`` 匹配，因此子类自动继承。
#: 用基类名而不是导入全部异常模块，是为了避免 observability 与各领域包之间
#: 出现循环导入；同时也让「新增一个子类」无需改动本文件。
_EXCEPTION_BASE_TO_CODE: dict[str, str] = {
    "CorruptMediaError": "MEDIA_CORRUPT",
    "UnsupportedMediaError": "MEDIA_UNSUPPORTED",
    "MediaLimitExceededError": "MEDIA_LIMIT_EXCEEDED",
    "MediaToolUnavailableError": "MEDIA_TOOL_UNAVAILABLE",
    "MediaToolExecutionError": "SUBPROCESS_STUCK",
    "UnsafeMediaPathError": "INVALID_INPUT",
    "MediaManifestError": "INVALID_INPUT",
    "EgressDenied": "EGRESS_DENIED",
    "ModelBudgetExceededError": "MODEL_BUDGET_EXCEEDED",
    "LocalRateLimitError": "MODEL_RATE_LIMITED",
    "ModelRateLimitError": "MODEL_RATE_LIMITED",
    "ModelAuthenticationError": "MODEL_UNAVAILABLE",
    "ModelPermissionDeniedError": "EGRESS_DENIED",
    "ModelServerError": "MODEL_UNAVAILABLE",
    "ModelTimeoutError": "MODEL_UNAVAILABLE",
    "CircuitOpenError": "MODEL_UNAVAILABLE",
    "CapabilityUnavailableError": "MODEL_UNAVAILABLE",
    "BudgetExceeded": "BUDGET_EXCEEDED",
    "StorageValidationError": "INVALID_INPUT",
    "ReviewError": "INVALID_INPUT",
    "PlannerPolicyError": "INVALID_INPUT",
    "ToolRegistryError": "INVALID_INPUT",
    "EngineInputError": "INVALID_INPUT",
    "IdempotencyError": "CONFLICT",
}


def spec_for(code: str) -> FailureSpec:
    """按错误码取目录条目；未知码一律落到「未归类」而不是抛出。"""

    return _FAILURE_SPECS.get(code, _FAILURE_SPECS["UNCLASSIFIED_INFRASTRUCTURE_ERROR"])


def spec_verdict(code: str, *, reason: str = "") -> ReliabilityVerdict:
    """按错误码直接取结论。

    用于调用方手上只有代码、没有异常对象的场景（例如图运行时返回的终态）。
    这样即使没有异常，落库的也仍是完整结论，界面依旧能拿到处置动作。
    """

    spec = spec_for(code)
    return ReliabilityVerdict(
        code=spec.code,
        retryable=spec.retryable,
        resolution=spec.resolution,
        reason=reason or "resolved from the failure catalogue by code",
        category=spec.category,
        user_action=spec.user_action,
        hint=spec.hint,
    )


#: 历史记录里被当作错误码存下来的异常类名 → 目录中的正式错误码。
#: 早先 worker 用的是 ``type(exc).__name__``，于是库里留下了一批这种值。
_LEGACY_CODE_ALIASES: dict[str, str] = {
    "OperationalError": "DB_OPERATIONAL_ERROR",
    "DBAPIError": "DB_OPERATIONAL_ERROR",
    "InterfaceError": "DB_OPERATIONAL_ERROR",
    "IntegrityError": "DB_SCHEMA_DRIFT",
    "UnsupportedMediaError": "MEDIA_UNSUPPORTED",
    "CorruptMediaError": "MEDIA_CORRUPT",
    "MediaLimitExceededError": "MEDIA_LIMIT_EXCEEDED",
    "MediaToolUnavailableError": "MEDIA_TOOL_UNAVAILABLE",
    "MediaToolExecutionError": "SUBPROCESS_STUCK",
    "TimeoutExpired": "SUBPROCESS_STUCK",
    "WorkerInterrupted": "WORKER_INTERRUPTED",
    "EgressDenied": "EGRESS_DENIED",
    "BudgetExceeded": "BUDGET_EXCEEDED",
    "ModelTimeoutError": "MODEL_UNAVAILABLE",
    "CircuitOpenError": "MODEL_UNAVAILABLE",
}


def classify_recorded_failure(code: str, message: str = "") -> ReliabilityVerdict:
    """给一条**已经落库**的失败补算完整结论。

    为什么需要它：历史记录里 ``error_code`` 存的是异常类名（如 ``OperationalError``），
    没有类别与处置动作。若只按代码查目录，这类记录会落到「未归类→联系支持」，
    等于把「重启即可自愈」误报成「需要人工排查」。因此这里允许用原始
    ``error_message`` 复原判定——**读时修复，不必回填整张表**。
    """

    if code in _FAILURE_SPECS:
        return spec_verdict(code)

    text = message.casefold()
    if any(hint in text for hint in _SCHEMA_DRIFT_HINTS):
        return spec_verdict("DB_SCHEMA_DRIFT", reason="legacy row: message shows schema drift")
    if any(hint in text for hint in _DB_EXHAUSTION_HINTS):
        return spec_verdict(
            "DB_CONNECTION_EXHAUSTED", reason="legacy row: message shows connection exhaustion"
        )

    alias = _LEGACY_CODE_ALIASES.get(code)
    if alias is not None:
        return spec_verdict(alias, reason="legacy row: exception class name recorded as code")

    return spec_verdict(
        "UNCLASSIFIED_INFRASTRUCTURE_ERROR", reason="legacy row: unrecognised recorded code"
    )


def _verdict(
    code: str, *, reason: str, retryable: bool | None = None, resolution: str | None = None
) -> ReliabilityVerdict:
    spec = spec_for(code)
    return ReliabilityVerdict(
        code=spec.code,
        retryable=spec.retryable if retryable is None else retryable,
        resolution=spec.resolution if resolution is None else resolution,
        reason=reason,
        category=spec.category,
        user_action=spec.user_action,
        hint=spec.hint,
    )


def _match_exception_code(exc: BaseException) -> str | None:
    """按 MRO 里的基类名匹配失败码；子类自动命中父类条目。"""

    for klass in type(exc).__mro__:
        code = _EXCEPTION_BASE_TO_CODE.get(klass.__name__)
        if code is not None:
            return code
    return None


def classify_infrastructure_error(exc: BaseException) -> ReliabilityVerdict:
    """把一个异常映射为稳定的失败结论（含类别、可重试性与用户处置动作）。"""

    if isinstance(exc, ModelGatewayError):
        resolution = getattr(exc, "resolution", None)
        code = exc.error_code
        verdict = _verdict(
            code,
            reason="gateway error taxonomy",
            retryable=exc.retryable,
            resolution=str(resolution) if resolution else (RETRY if exc.retryable else FAIL),
        )
        # 目录里没有这个码时，至少保留网关给出的可重试性判断。
        if code not in _FAILURE_SPECS:
            spec = spec_for(code)
            return ReliabilityVerdict(
                code=code,
                retryable=exc.retryable,
                resolution=verdict.resolution,
                reason="gateway-provided error code",
                category=CATEGORY_MODEL,
                user_action=ACTION_WAIT_AND_RETRY if exc.retryable else ACTION_FIX_INPUT,
                hint=spec.hint,
            )
        return verdict

    name = type(exc).__name__

    if name == "WorkerInterrupted":
        return _verdict(
            "WORKER_INTERRUPTED",
            reason="checkpoint exists; the run can resume from the last successful node",
        )

    if isinstance(exc, SqlAlchemyTimeoutError):
        return _verdict(
            "DB_CONNECTION_EXHAUSTED",
            reason="connection checkout timed out; shed load before retrying",
        )

    if isinstance(exc, (OperationalError, DBAPIError, IntegrityError)):
        message = str(getattr(exc, "orig", exc)).casefold()
        # 先判结构漂移：它和「连接用尽」都来自数据库，但处置方式完全相反。
        # 结构问题重试多少次都一样，必须重启让结构自愈；连接问题则应当退避重试。
        if any(hint in message for hint in _SCHEMA_DRIFT_HINTS):
            return _verdict(
                "DB_SCHEMA_DRIFT",
                reason="database schema is older than the code; restart applies the self-heal",
            )
        exhausted = any(hint in message for hint in _DB_EXHAUSTION_HINTS)
        return _verdict(
            "DB_CONNECTION_EXHAUSTED" if exhausted else "DB_OPERATIONAL_ERROR",
            reason=(
                "database refused or dropped the connection"
                if exhausted
                else "the statement was rejected by the database engine"
            ),
        )

    if isinstance(exc, subprocess.TimeoutExpired):
        return _verdict(
            "SUBPROCESS_STUCK",
            reason="media subprocess exceeded its budget; kill and degrade, never loop",
        )

    matched = _match_exception_code(exc)
    if matched is not None:
        return _verdict(matched, reason=f"domain exception {name}")

    # 连接失败才是「依赖不可达」；其余 OSError（文件不存在、权限、路径过长）
    # 是本机存储问题，处置方式完全不同。
    if isinstance(exc, ConnectionError):
        return _verdict(
            "BROKER_UNAVAILABLE", reason="broker or network dependency is unreachable"
        )

    if isinstance(exc, OSError):
        return _verdict(
            "STORAGE_IO_ERROR",
            reason=f"local storage operation failed: {type(exc).__name__}",
        )

    return _verdict(
        "UNCLASSIFIED_INFRASTRUCTURE_ERROR",
        reason="no retry policy is defined; fail closed",
    )
