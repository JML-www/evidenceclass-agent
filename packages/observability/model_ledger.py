"""模型调用的持久化台账。

为什么单独一个模块
------------------
进程内指标（``packages/observability/metrics.py``）只够回答「服务整体调了多少次」，
它随进程重启归零，也没有任务维度。而使用者真正会问的问题是：

* 这次任务用的是哪个模型？（换了基底模型之后，凭什么确认生效了）
* 调了几次、失败几次、平均花多久？
* 花了多少钱——不知道就说不知道。

所以每次调用都要落一行到 ``model_calls``。**记账失败不能影响分析本身**：
一条诊断信息不值得让整次运行失败，因此写库异常在这里被吞掉并记日志，
但读路径永远如实呈现「没有记录」，而不是编一个 0。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from packages.persistence.models import ModelCall

logger = logging.getLogger(__name__)

#: 允许的能力取值。与 catalog 的 Capability 不是同一件事：这里还包括
#: 不作为「可选模型」出现的本地能力（asr / ocr）。
CAPABILITIES = ("text", "vision", "asr", "ocr")


@dataclass(frozen=True)
class InvocationRecord:
    """一次真实模型请求的记录。字段都能从适配器返回值里直接拿到。"""

    provider: str
    model: str
    capability: str = "text"
    status: str = "SUCCEEDED"
    latency_ms: int | None = None
    error_code: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float | None = None
    cost_known: bool = False
    prompt_version: str = ""
    config_version: str = "unknown"
    attempt: int = 1


def write_invocations(
    session: Session,
    *,
    job_id: UUID | None,
    records: Iterable[InvocationRecord],
    step_id: UUID | None = None,
) -> int:
    """把一批调用记录写进 ``model_calls``，返回写入行数。

    不 commit：事务边界由调用方掌握，避免在长流程里散落 commit。
    """

    written = 0
    for record in records:
        session.add(
            ModelCall(
                job_id=job_id,
                step_id=step_id,
                provider=record.provider or "unknown",
                model=record.model or "unknown",
                capability=record.capability if record.capability in CAPABILITIES else "text",
                status=record.status,
                latency_ms=record.latency_ms,
                error_code=record.error_code,
                input_tokens=max(0, int(record.input_tokens)),
                output_tokens=max(0, int(record.output_tokens)),
                cost=record.cost,
                cost_known=bool(record.cost_known),
                prompt_version=record.prompt_version or "unknown",
                config_version=record.config_version or "unknown",
                attempt=max(1, int(record.attempt)),
            )
        )
        written += 1
    return written


def try_write_invocations(
    session_factory: Any,
    *,
    job_id: UUID | None,
    records: Iterable[InvocationRecord],
    step_id: UUID | None = None,
) -> int:
    """写入但不让记账失败影响主流程。返回**实际写入**的行数（失败为 0）。

    刻意不返回「尝试写入」的数量：调用方若需要向界面汇报，必须能区分
    「记了 3 条」与「想记 3 条但没写进去」。
    """

    rows = list(records)
    if not rows:
        return 0
    try:
        with session_factory() as session, session.begin():
            return write_invocations(session, job_id=job_id, records=rows, step_id=step_id)
    except Exception as exc:  # noqa: BLE001 - 诊断信息不值得让分析失败
        logger.warning(
            "模型调用记账失败（job=%s，%d 条）：%s: %s", job_id, len(rows), type(exc).__name__, exc
        )
        return 0


def summarize(session: Session, job_id: UUID) -> dict[str, Any]:
    """按 (provider, model, capability) 汇总一次任务的模型调用。"""

    rows = session.execute(
        select(
            ModelCall.provider,
            ModelCall.model,
            ModelCall.capability,
            func.count(ModelCall.id),
            # 布尔不能直接 sum（Postgres 会报错），显式转成 0/1。
            func.sum(case((ModelCall.status != "SUCCEEDED", 1), else_=0)),
            func.avg(ModelCall.latency_ms),
            func.max(ModelCall.latency_ms),
            func.sum(ModelCall.input_tokens),
            func.sum(ModelCall.output_tokens),
            func.sum(ModelCall.cost),
            func.sum(case((ModelCall.cost_known.is_(True), 1), else_=0)),
        )
        .where(ModelCall.job_id == job_id)
        .group_by(ModelCall.provider, ModelCall.model, ModelCall.capability)
        .order_by(func.count(ModelCall.id).desc())
    ).all()

    entries: list[dict[str, Any]] = []
    total_calls = 0
    total_failed = 0
    total_cost = 0.0
    known_cost_calls = 0
    for (
        provider,
        model,
        capability,
        calls,
        failed,
        avg_latency,
        max_latency,
        input_tokens,
        output_tokens,
        cost_sum,
        known,
    ) in rows:
        calls = int(calls or 0)
        failed = int(failed or 0)
        known = int(known or 0)
        total_calls += calls
        total_failed += failed
        known_cost_calls += known
        if cost_sum is not None:
            total_cost += float(cost_sum)
        entries.append(
            {
                "provider": provider,
                "model": model,
                "capability": capability,
                "calls": calls,
                "failed": failed,
                "avg_latency_ms": round(float(avg_latency), 1) if avg_latency is not None else None,
                "max_latency_ms": int(max_latency) if max_latency is not None else None,
                "input_tokens": int(input_tokens or 0),
                "output_tokens": int(output_tokens or 0),
                # 全部调用都已知价格时才给金额；部分已知就如实标注，
                # 不能让「3 次免费 + 7 次未知」显示成一个小小的总额。
                "cost": round(total_cost, 6) if known == calls and calls else None,
                "cost_known_calls": known,
            }
        )

    return {
        "job_id": str(job_id),
        "entries": entries,
        "total_calls": total_calls,
        "failed_calls": total_failed,
        "cost": (
            round(total_cost, 6)
            if total_calls and known_cost_calls == total_calls
            else None
        ),
        "cost_known_calls": known_cost_calls,
        # 空列表不是「没有调用」，而是「没有记录」——界面上必须能分开说。
        "recorded": bool(entries),
    }
