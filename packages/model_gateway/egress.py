"""模型数据出境策略（教程阶段 13.5）。

课堂媒体默认只允许本地模型处理。任何指向外部 Provider 的调用都必须先过这里，
否则直接抛 ``EgressDenied``——把「不上传第三方」变成代码约束，而不是文档承诺。

注意：即便外部服务跑在 ``127.0.0.1``（例如本机的 FunASR 容器），它仍在信任边界
之外，因此同样受本策略约束。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from urllib.parse import urlparse

#: 外发通道。文本与媒体分开授权，因为媒体更敏感（可能含未成年人影像）。
TEXT_CHANNEL = "text"
MEDIA_CHANNEL = "media"

#: 环境变量名：未做工作区级配置时的全局默认。
ENV_VAR = "EVIDENCECLASS_EGRESS_POLICY"

#: 当前调用所处的策略作用域。
#:
#: 出境策略是**工作区级**的，但适配器内部那道兜底防线没有工作区上下文，
#: 只能读环境变量。结果是：环境变量写着 ``media_external_allowed`` 时，
#: 即便当前工作区明确配了 ``local_only``，适配器这一层也会放行——
#: 兜底防线比它宣称的要弱。用 ContextVar 把「本次调用所属工作区的策略」
#: 带到适配器内部，这道防线才真的成立。
#:
#: 用 ContextVar 而不是模块级全局变量：Web 请求由线程池处理，
#: 全局变量会让并发请求互相覆盖彼此的策略。
_ACTIVE_POLICY: ContextVar[str | None] = ContextVar(
    "evidenceclass_active_egress_policy", default=None
)


@contextmanager
def egress_policy_scope(policy: str | EgressPolicy | None) -> Iterator[None]:
    """在 ``with`` 块内把出境策略固定为 ``policy``。

    适用场景：调用方已经知道当前工作区的策略（从数据库读到），希望在真正
    发起调用时让适配器内部也按同一策略判断，而不是退回环境变量。
    """

    token = _ACTIVE_POLICY.set(None if policy is None else str(policy))
    try:
        yield
    finally:
        _ACTIVE_POLICY.reset(token)


class EgressPolicy(str, Enum):
    """按敏感度递进的三档策略。

    用 ``str, Enum`` 而非 ``StrEnum``：venv 基于 Python 3.10。
    """

    LOCAL_ONLY = "local_only"
    TEXT_EXTERNAL_ALLOWED = "text_external_allowed"
    MEDIA_EXTERNAL_ALLOWED = "media_external_allowed"


class EgressDenied(RuntimeError):
    """外部调用被出境策略拒绝。"""

    code = "EGRESS_DENIED"

    def __init__(self, message: str, *, policy: str, channel: str, provider: str) -> None:
        super().__init__(message)
        self.policy = policy
        self.channel = channel
        self.provider = provider


#: 通道 → 满足它的策略集合。
_CHANNEL_RULES: dict[str, frozenset[EgressPolicy]] = {
    TEXT_CHANNEL: frozenset(
        {EgressPolicy.TEXT_EXTERNAL_ALLOWED, EgressPolicy.MEDIA_EXTERNAL_ALLOWED}
    ),
    MEDIA_CHANNEL: frozenset({EgressPolicy.MEDIA_EXTERNAL_ALLOWED}),
}


def parse_policy(value: str | None) -> EgressPolicy:
    """把外部输入解析成策略。

    无法识别时**回退到最严格的 local_only**：配置写错不应该变成"放行"。
    """

    if value:
        try:
            return EgressPolicy(str(value).strip().lower())
        except ValueError:
            return EgressPolicy.LOCAL_ONLY
    return EgressPolicy.LOCAL_ONLY


def deployment_default_policy() -> EgressPolicy:
    """**部署级**默认策略，来自环境变量 ``EVIDENCECLASS_EGRESS_POLICY``。

    这是三层里的第二层：**工作区显式配置 > 部署默认 > 代码兜底 local_only**。

    为什么需要这一层：一个部署（学校机房、教学服务器）可能有几十上百个工作区，
    逐个去设置出境策略既不现实也容易漏；而它对每个工作区都是同一个答案。

    为什么第三层还留着：环境变量没设或写错时必须是 ``local_only``。
    配置缺失绝不能被解读成「放行」——这是 fail-closed 的全部意义。
    """

    return parse_policy(os.getenv(ENV_VAR))


def resolve_policy(explicit: str | EgressPolicy | None = None) -> EgressPolicy:
    """生效策略：显式值 > 当前作用域 > 部署默认（环境变量）> local_only。

    作用域这一层的存在理由见 ``_ACTIVE_POLICY`` 的说明：工作区策略必须能
    传进适配器内部，否则兜底防线只会按环境变量放行。

    注意 ``explicit`` 传空值（``None``／``""``）表示**没有显式值**，会继续往下
    找；调用方若已经算出「生效值」，就必须把它传进来，而不是传 ``None``。
    """

    if isinstance(explicit, EgressPolicy):
        return explicit
    if explicit:
        return parse_policy(str(explicit))
    scoped = _ACTIVE_POLICY.get()
    if scoped:
        return parse_policy(scoped)
    return deployment_default_policy()


def channel_allowed(policy: str | EgressPolicy | None, channel: str) -> bool:
    """给定策略是否允许该通道外发。未知通道按不允许处理。"""

    return resolve_policy(policy) in _CHANNEL_RULES.get(channel, frozenset())


#: 真正在**本进程内**完成推理、数据不出本机的 Provider。
#: 刻意不含 ``funasr-http-local``：它是 HTTP 服务，可能跑在另一台机器上，
#: 名字里的 "local" 只是相对于「公网大模型 API」而言，仍按出境处理。
#:
#: ``openai-compatible-loopback`` 是自建端点里 base_url 指向 127.0.0.1 /
#: localhost 的那一类。它走 HTTP，但服务就在这台机器上，数据没有离开设备；
#: 把它按出境拦下会让「本机 Ollama」在 local_only 策略下完全不可用。
#: 同一份代码指向云端网关时用的是 ``openai-compatible``（不在这个集合里），
#: 仍然要被拦——两者必须在装配时分开，而不是靠调用方记得传策略。
_LOCAL_PROVIDERS = frozenset(
    {"local-qwen-temporary", "fake", "deterministic", "openai-compatible-loopback"}
)


def is_external_provider(provider: str) -> bool:
    """这次模型调用是否会把数据送出本机。

    未知 Provider 一律按外部处理（fail closed）：将来新增适配器时若忘了登记，
    默认是「需要授权」而不是「默默放行」。
    """

    return str(provider).strip().lower() not in _LOCAL_PROVIDERS


#: 指向本机回环的主机名。这些地址上的服务不产生数据出境。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0"})


def is_loopback_endpoint(url: str) -> bool:
    """判断服务地址是否就在本机。

    跑在 ``127.0.0.1`` 上的伴侣服务（例如本机的 FunASR）数据不出机器，
    因此不受出境策略约束；一旦指向别的主机——哪怕是内网另一台机器——
    就重新纳入约束。解析失败时按「非本机」处理（fail closed）。
    """

    try:
        host = urlparse(str(url)).hostname or ""
    except ValueError:
        return False
    return host.strip().lower() in _LOOPBACK_HOSTS


#: 被拦下时给出的可操作指引。
#:
#: 只说「不允许」是不够的：用户拿到这条错误时的第一个问题一定是「去哪改」。
#: 两处都可改，因此都要写出来——工作区设置面向使用者，环境变量面向部署方。
REMEDY = (
    "可放开的位置有两处：工作区「设置 → 数据出境策略」，"
    "或由部署方设置环境变量 " + ENV_VAR
)


def guard_external_call(
    channel: str,
    *,
    policy: str | EgressPolicy | None = None,
    provider: str = "external",
    detail: str = "",
) -> None:
    """在**真正发出外部请求之前**调用；不满足策略即抛 ``EgressDenied``。

    这是兜底防线：调用方（worker / API）应先用工作区策略做细粒度判断，
    适配器内部再用这里挡住绕过调用。

    ``policy`` 应传**已算出的生效策略**。传 ``None`` 会退回环境变量——
    在分层解析之后这是合理的（部署默认本来就是有效答案），但会让错误信息里
    的策略值来自环境变量而非工作区，排查时容易看错一层。
    """

    resolved = resolve_policy(policy)
    if channel_allowed(resolved, channel):
        return
    suffix = f"（{detail}）" if detail else ""
    raise EgressDenied(
        f"出境策略 {resolved.value} 不允许把 {channel} 数据发送给外部 Provider "
        f"{provider}{suffix}。{REMEDY}",
        policy=resolved.value,
        channel=channel,
        provider=provider,
    )
