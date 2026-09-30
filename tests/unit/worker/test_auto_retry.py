"""自动重试：可重试的失败必须被自动再排一次，而不是干等人工点击。

背景：失败目录早就给每个错误码标了 ``retryable``，但**没有任何代码据此行动**——
界面给个按钮就完事。于是「数据库被锁」「模型服务临时不可用」这类本可自愈的失败，
都要人工重来。这个文件锁住自动重试闭环。

两条设计约束同时被验证：
1. 每次尝试是**独立的 AgentRun**，旧尝试连同失败结论一起留档（可审计）；
2. 额度用尽 / 不可重试 / 没有队列 这三种情况下，任务落 FAILED 而不是悬在 QUEUED。
"""

from __future__ import annotations

import sqlite3
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from apps.worker.runtime import RuntimeWorker
from packages.media_pipeline.errors import UnsupportedMediaError
from packages.persistence.models import AgentRun, AnalysisJob, Base, User, Workspace


@pytest.fixture()
def sessions():
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    try:
        yield factory
    finally:
        engine.dispose()


def _seed(sessions, *, attempt: int = 1) -> tuple[uuid.UUID, uuid.UUID]:
    """建一个「正在运行的第 attempt 次尝试」，返回 (job_id, run_id)。"""

    job_id, run_id, user_id, workspace_id = (uuid.uuid4() for _ in range(4))
    with sessions() as session, session.begin():
        session.add(
            User(id=user_id, email=f"{user_id}@example.test", password_hash="x")
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="自动重试", owner_id=user_id))
        session.flush()
        session.add(
            AnalysisJob(
                id=job_id,
                workspace_id=workspace_id,
                mode="video",
                status="RUNNING",
                progress=40,
                request_json={"goal": "课堂分析"},
                attempt=attempt,
            )
        )
        session.flush()
        session.add(
            AgentRun(
                id=run_id,
                job_id=job_id,
                graph_version="v1",
                status="EXECUTING",
                active_slot="active",
                attempt=attempt,
            )
        )
    return job_id, run_id


def _worker(sessions, *, max_attempts: int = 3, base: float = 2.0, cap: float = 30.0):
    return RuntimeWorker(
        sessions,
        max_attempts=max_attempts,
        retry_base_delay_seconds=base,
        retry_max_delay_seconds=cap,
    )


def _retryable_error() -> OperationalError:
    """「数据库被锁」属可重试：争用会自行缓解，退避后重来是对的。"""

    return OperationalError("stmt", {}, sqlite3.OperationalError("database is locked"))


def _permanent_error() -> UnsupportedMediaError:
    return UnsupportedMediaError("codec not supported")


def test_retryable_failure_schedules_a_new_attempt(sessions) -> None:
    job_id, run_id = _seed(sessions)
    scheduled: list[tuple[uuid.UUID, float]] = []
    worker = _worker(sessions)
    worker.set_retry_scheduler(lambda rid, delay: scheduled.append((rid, delay)))

    result = worker._fail_from_exception(run_id, _retryable_error(), stage="agent_graph")

    assert result["status"] == "RETRYING"
    assert result["attempt"] == 2
    assert len(scheduled) == 1, "应当排一次新尝试"
    next_run_id, delay = scheduled[0]
    assert delay > 0, "重试必须退避，不能立刻重来"

    with sessions() as session:
        job = session.get(AnalysisJob, job_id)
        assert job is not None
        assert job.status == "QUEUED", "任务应回到排队态等待下一次尝试"
        assert job.attempt == 2
        # 失败展示字段必须清掉，否则界面会一边说排队中一边显示上一条错误。
        assert job.error_code is None
        assert job.error_action is None
        assert job.failed_stage is None

        runs = session.scalars(
            select(AgentRun).where(AgentRun.job_id == job_id).order_by(AgentRun.attempt)
        ).all()
        assert [r.attempt for r in runs] == [1, 2], "每次尝试必须是独立记录"
        assert runs[1].id == next_run_id
        assert runs[1].active_slot == "active"
        # 旧尝试留档：失败结论不会被后一次尝试覆盖。
        assert runs[0].status == "ERRORED"
        assert runs[0].failure_code == "DB_CONNECTION_EXHAUSTED"
        assert runs[0].failure_retryable is True
        assert runs[0].failure_stage == "agent_graph"
        assert runs[0].active_slot is None, "旧尝试必须让出 active 槽位"


def test_non_retryable_failure_fails_without_scheduling(sessions) -> None:
    """素材不支持这类失败重试多少次都一样，必须直接落 FAILED。"""

    job_id, run_id = _seed(sessions)
    scheduled: list[tuple[uuid.UUID, float]] = []
    worker = _worker(sessions)
    worker.set_retry_scheduler(lambda rid, delay: scheduled.append((rid, delay)))

    result = worker._fail_from_exception(run_id, _permanent_error(), stage="media_probe")

    assert result["status"] == "ERRORED"
    assert scheduled == [], "不可重试的失败不得自动重试"

    with sessions() as session:
        job = session.get(AnalysisJob, job_id)
        assert job is not None
        assert job.status == "FAILED"
        assert job.error_code == "MEDIA_UNSUPPORTED"
        assert job.error_action == "FIX_MEDIA"
        assert job.failed_stage == "media_probe"


def test_attempt_budget_exhaustion_stops_retrying(sessions) -> None:
    """达到上限后必须停手，不能无限重试。"""

    job_id, run_id = _seed(sessions, attempt=3)
    scheduled: list[tuple[uuid.UUID, float]] = []
    worker = _worker(sessions, max_attempts=3)
    worker.set_retry_scheduler(lambda rid, delay: scheduled.append((rid, delay)))

    result = worker._fail_from_exception(run_id, _retryable_error(), stage="agent_graph")

    assert result["status"] == "ERRORED"
    assert scheduled == []
    with sessions() as session:
        job = session.get(AnalysisJob, job_id)
        assert job is not None
        assert job.status == "FAILED"
        # 用尽额度后仍要把「为什么失败」交给用户，否则没法自查。
        assert job.error_code == "DB_CONNECTION_EXHAUSTED"
        assert job.error_retryable is True


def test_without_a_queue_the_job_fails_instead_of_hanging(sessions) -> None:
    """没有队列承接时不得留在 QUEUED——那样任务会永远卡住。"""

    job_id, run_id = _seed(sessions)
    worker = _worker(sessions)  # 未注入 scheduler

    result = worker._fail_from_exception(run_id, _retryable_error(), stage="agent_graph")

    assert result["status"] == "ERRORED"
    with sessions() as session:
        assert session.get(AnalysisJob, job_id).status == "FAILED"


def test_retry_disabled_means_no_scheduler_is_wired(sessions) -> None:
    """max_attempts=1 即关闭自动重试（create_app 在 manual 模式下这样配置）。"""

    job_id, run_id = _seed(sessions)
    scheduled: list[tuple[uuid.UUID, float]] = []
    worker = _worker(sessions, max_attempts=1)
    worker.set_retry_scheduler(lambda rid, delay: scheduled.append((rid, delay)))

    worker._fail_from_exception(run_id, _retryable_error(), stage="agent_graph")

    assert scheduled == []
    with sessions() as session:
        assert session.get(AnalysisJob, job_id).status == "FAILED"


def test_backoff_grows_and_is_capped(sessions) -> None:
    """退避按指数增长并封顶，避免等待失控。"""

    worker = _worker(sessions, base=2.0, cap=30.0)

    assert worker._backoff_seconds(2) == 2.0
    assert worker._backoff_seconds(3) == 4.0
    assert worker._backoff_seconds(4) == 8.0
    assert worker._backoff_seconds(9) == 30.0, "必须被上限截断"


def test_cancelled_job_is_not_retried(sessions) -> None:
    """用户已取消的任务不该被自动重试拉回队列。"""

    job_id, run_id = _seed(sessions)
    with sessions() as session, session.begin():
        session.get(AnalysisJob, job_id).status = "CANCELLED"
    scheduled: list[tuple[uuid.UUID, float]] = []
    worker = _worker(sessions)
    worker.set_retry_scheduler(lambda rid, delay: scheduled.append((rid, delay)))

    worker._fail_from_exception(run_id, _retryable_error(), stage="agent_graph")

    assert scheduled == []
