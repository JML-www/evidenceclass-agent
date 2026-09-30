"""可选增强步骤的容错：语音/OCR 失败不该让整个分析失败。

真实场景：用户在 FunASR 模型还没加载完（返回 503）时上传了视频。
语音只是增强项，任务应当继续产出画面证据，而不是整体失败。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.worker.runtime import RuntimeWorker
from packages.model_gateway import EgressDenied
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import AnalysisJob, JobEventRecord, User, Workspace


def _worker_env(tmp_path):
    url = f"sqlite:///{(tmp_path / 'tolerance.db').as_posix()}"
    engine = create_db_engine(url)
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    workspace_id, job_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        user = User(id=uuid4(), email="tolerance@example.test", password_hash="x")
        session.add(user)
        session.flush()
        session.add(Workspace(id=workspace_id, name="W", owner_id=user.id))
        session.flush()
        session.add(
            AnalysisJob(
                id=job_id, workspace_id=workspace_id, mode="video", status="RUNNING"
            )
        )
    return RuntimeWorker(sessions), sessions, job_id, engine


def _event_types(sessions, job_id) -> list[str]:
    with sessions() as session:
        return [
            str(event.type)
            for event in session.scalars(
                select(JobEventRecord).where(JobEventRecord.job_id == job_id)
            ).all()
        ]


def test_failing_optional_stage_is_skipped_and_recorded(tmp_path):
    """ASR 返回 503 这类失败应被跳过，并留下可追溯的事件。"""

    worker, sessions, job_id, engine = _worker_env(tmp_path)

    def broken() -> None:
        raise RuntimeError("FunASR service is not ready (503)")

    worker._run_optional_stage(
        job_id=job_id,
        run_id=None,
        event_type="job.speech.skipped",
        stage="observe_speech",
        progress=52,
        label="语音转写",
        action=broken,
    )

    assert "job.speech.skipped" in _event_types(sessions, job_id)
    engine.dispose()


def test_successful_optional_stage_records_no_skip_event(tmp_path):
    worker, sessions, job_id, engine = _worker_env(tmp_path)

    worker._run_optional_stage(
        job_id=job_id,
        run_id=None,
        event_type="job.speech.skipped",
        stage="observe_speech",
        progress=52,
        label="语音转写",
        action=lambda: None,
    )

    assert "job.speech.skipped" not in _event_types(sessions, job_id)
    engine.dispose()


def test_egress_denial_is_never_swallowed(tmp_path):
    """出境策略是硬约束：即便出现在「可选步骤」里，也必须照常抛出。"""

    worker, _sessions, job_id, engine = _worker_env(tmp_path)

    def denied() -> None:
        raise EgressDenied(
            "blocked", policy="local_only", channel="media", provider="probe"
        )

    with pytest.raises(EgressDenied):
        worker._run_optional_stage(
            job_id=job_id,
            run_id=None,
            event_type="job.speech.skipped",
            stage="observe_speech",
            progress=52,
            label="语音转写",
            action=denied,
        )
    engine.dispose()
