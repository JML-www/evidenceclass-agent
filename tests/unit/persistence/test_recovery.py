"""被中断的运行必须在下次启动时收尾。

反面例子（这一版之前的行为）：分析途中按一次 Ctrl+C，库里留下 RUNNING 任务 +
`active_slot='active'` 的运行记录，没有任何代码会再碰它。界面于是永远显示
「运行中」、进度不动、也没有「重新运行」按钮——那按钮只在失败态出现。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.persistence.models import AgentRun, AnalysisJob, Base
from packages.persistence.recovery import reclaim_interrupted_runs


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'recovery.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    engine.dispose()


def _seed(factory, *, status="RUNNING", slot="active", age_seconds=600):
    job_id, run_id, workspace_id = uuid4(), uuid4(), uuid4()
    moment = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    with factory() as session, session.begin():
        session.add(
            AnalysisJob(
                id=job_id,
                workspace_id=workspace_id,
                mode="image",
                status=status,
                progress=45,
                request_json={"goal": "test"},
            )
        )
        session.flush()
        session.add(
            AgentRun(
                id=run_id,
                job_id=job_id,
                graph_version="test.v1",
                prompt_version="test.v1",
                status="INSPECTING",
                active_slot=slot,
                budget_json={},
                created_at=moment,
                updated_at=moment,
            )
        )
    return job_id, run_id


def test_stale_active_run_is_closed_as_failed(session_factory):
    job_id, run_id = _seed(session_factory)

    reclaimed = reclaim_interrupted_runs(session_factory)

    assert reclaimed == [str(job_id)]
    with session_factory() as session:
        job = session.get(AnalysisJob, job_id)
        run = session.get(AgentRun, run_id)
    assert job.status == "FAILED"
    assert job.error_code == "WORKER_INTERRUPTED"
    assert job.error_retryable is True
    # 前端按这个值渲染「重新运行」按钮；换成别的值按钮就消失。
    assert job.error_action == "RETRY"
    assert job.error_hint and "重新运行" in job.error_hint
    # 进度停在中断处，而不是被写成 100%——那会让失败看起来像完成。
    assert job.progress == 45
    assert run.active_slot is None
    assert run.status == "ERRORED"


def test_recent_run_is_left_alone(session_factory):
    """刚更新过的记录可能真的在跑（多进程共享同一个库），不能动。"""

    _seed(session_factory, age_seconds=5)

    assert reclaim_interrupted_runs(session_factory) == []


def test_reclaim_is_idempotent(session_factory):
    _seed(session_factory)

    assert len(reclaim_interrupted_runs(session_factory)) == 1
    assert reclaim_interrupted_runs(session_factory) == []


def test_finished_jobs_are_not_touched(session_factory):
    """已经是终态的任务不该被改写成失败。"""

    job_id, run_id = _seed(session_factory, status="SUCCEEDED", slot=None, age_seconds=600)

    assert reclaim_interrupted_runs(session_factory) == []
    with session_factory() as session:
        job = session.get(AnalysisJob, job_id)
    assert job.status == "SUCCEEDED"
    assert job.error_code is None
