"""进程重启后回收被中断的运行。

为什么需要它
------------
本地模式下 worker 跑在 API 进程里。用户在分析途中按一次 Ctrl+C（或机器休眠、
进程被系统杀掉），数据库里会留下一条 ``RUNNING`` 的任务和一条
``active_slot='active'`` 的运行记录——**没有任何代码会再把它收尾**。

后果不是"少了一个结果"，而是界面上一张永远转圈的卡片：显示「运行中」，
进度不动，也没有「重新运行」按钮（那个按钮只在失败态出现）。使用者唯一的
出路是删掉它，而删除并不能解决下一次按 Ctrl+C。

这里在进程启动时做一次收尾：把这类「上一次进程留下、且已经静止」的运行标成
失败，并给出可操作的原因。选「失败」而不是「成功」是刻意的——它确实没有跑完，
把它写成成功等于用一条假的状态掩盖一次中断。

安全边界
--------
* 只处理 ``active_slot='active'`` 且 ``updated_at`` 早于阈值的记录。阈值默认
  120 秒：多进程共享同一个库时（Celery 场景），另一个 worker 可能正在跑，
  刚更新过的记录不能动。
* 只在进程内 worker（非 Celery）启动时调用。Celery 模式下一次重启可能同时
  拉起多个 worker 进程，互不认识，交给队列自身的可见性超时处理更可靠。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import inspect, select

from .models import AgentRun, AnalysisJob

#: 判定「已静止」的阈值。比一次正常任务的最短耗时还短就没有意义，
#: 比模型超时（180 秒）略短，避免把正在等模型的运行误判成僵死。
DEFAULT_STALE_SECONDS = 120

INTERRUPTED_CODE = "WORKER_INTERRUPTED"
INTERRUPTED_MESSAGE = "上一次运行在服务停止时被中断，未产出完整结果。"
INTERRUPTED_HINT = (
    "这次运行被服务停止打断（与素材、模型都无关）。点「重新运行」即可从头再跑一次；"
    "已经产出的中间结果会保留在运行轨迹里，但不会进入报告。"
)


def _aware(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def reclaim_interrupted_runs(
    session_factory: Any,
    *,
    stale_seconds: int = DEFAULT_STALE_SECONDS,
    now: datetime | None = None,
) -> list[str]:
    """把被中断的运行收尾为失败，返回被处理的 job id 列表。

    幂等：没有可回收的记录时什么都不做。
    """

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(
        seconds=max(0, int(stale_seconds))
    )
    reclaimed: list[str] = []
    with session_factory() as session, session.begin():
        # 先确认表在。首次启动（结构还没建）与只建了部分表的测试库都会走到这里；
        # 直接查询会让 SQLAlchemy 往日志里写一条带堆栈的 ERROR——即使上层接住了
        # 异常，那条日志也足以让「日志里不能有错误」这类断言失败。
        #
        # 用 session 自己的连接做反射，而不是 ``inspect(engine)``：后者会从池里
        # 另借一条连接，在 Windows 上表现为「测试结束后数据库文件仍被占用」，
        # 临时目录清理时报 WinError 32，看上去和本功能毫无关系。
        existing = set(inspect(session.connection()).get_table_names())
        if not {"agent_runs", "analysis_jobs"} <= existing:
            return []
        rows = session.execute(
            select(AgentRun, AnalysisJob)
            .join(AnalysisJob, AgentRun.job_id == AnalysisJob.id)
            .where(
                AnalysisJob.status == "RUNNING",
                AnalysisJob.deleted_at.is_(None),
                AgentRun.active_slot == "active",
            )
        ).all()
        for run, job in rows:
            stamp = _aware(run.updated_at) or _aware(run.created_at)
            if stamp is not None and stamp > cutoff:
                # 刚更新过：可能真的有另一个进程在跑，别动。
                continue
            run.status = "ERRORED"
            run.active_slot = None
            job.status = "FAILED"
            job.progress = min(int(job.progress or 0), 99)
            job.error_code = INTERRUPTED_CODE
            job.error_message = INTERRUPTED_MESSAGE
            job.error_category = "INTERNAL"
            job.error_retryable = True
            job.error_action = "RETRY"
            job.error_hint = INTERRUPTED_HINT
            job.failed_stage = job.failed_stage or "interrupted"
            reclaimed.append(str(job.id))
    return reclaimed
