import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from celery.contrib.testing.worker import start_worker
from sqlalchemy import select

from apps.worker.celery_app import celery_app, run_agent
from packages.object_storage import MinioObjectStore
from packages.persistence import create_db_engine, make_session_factory
from packages.persistence.jobs import JobLifecycleService
from packages.persistence.models import AnalysisJob, MediaAsset, User, Workspace

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_STAGE8_CELERY_TESTS") != "1",
    reason="requires migrated PostgreSQL and Redis broker",
)

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "structured" / "video-demo.json"


def _put_source_asset(sessions, job_id: UUID, workspace_id: UUID) -> None:
    """把一份结构化负载放进对象存储并登记成任务素材。

    任务必须带真实输入才可能成功：无输入按契约直接判失败，那不是本用例要测的东西
    （那条契约在 verify-system 的「无输入时任务失败」里）。
    """

    payload = FIXTURE.read_bytes()
    store = MinioObjectStore(
        endpoint=os.environ["MINIO_ENDPOINT"],
        access_key=os.environ["MINIO_ACCESS_KEY"],
        secret_key=os.environ["MINIO_SECRET_KEY"],
        bucket=os.environ["MINIO_BUCKET"],
        secure=os.getenv("MINIO_SECURE", "false").lower() == "true",
    )
    store.ensure_bucket()
    key = f"workspaces/{workspace_id}/jobs/{job_id}/assets/source.json"
    store.put(key, payload, "application/json")
    with sessions() as session, session.begin():
        session.add(
            MediaAsset(
                id=uuid4(),
                job_id=job_id,
                role="source",
                object_key=key,
                sha256=hashlib.sha256(payload).hexdigest(),
                mime="application/json",
                size_bytes=len(payload),
            )
        )


def test_celery_worker_claims_persisted_run_and_completes_once():
    # worker 在 Celery 进程里按环境变量自建对象存储，必须和本用例写入的是同一个后端。
    os.environ["EVIDENCECLASS_OBJECT_STORE"] = "minio"
    engine = create_db_engine(os.environ["DATABASE_URL"])
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(
                id=user_id,
                email=f"stage8-{user_id}@example.test",
                password_hash="fixture-only",
            )
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="stage8-celery", owner_id=user_id))
    lifecycle = JobLifecycleService(sessions)
    job = lifecycle.create_job(
        workspace_id=workspace_id,
        mode="structured",
        idempotency_key=f"create-{uuid4()}",
    )
    job_id = UUID(job["job_id"])
    _put_source_asset(sessions, job_id, workspace_id)
    started = lifecycle.start_job(
        workspace_id=workspace_id,
        job_id=job_id,
        idempotency_key=f"start-{uuid4()}",
    )
    with start_worker(celery_app, perform_ping_check=False, pool="solo", concurrency=1):
        result = run_agent.delay(started["run_id"])
        assert result.get(timeout=30) == "COMPLETED"
        duplicate = run_agent.delay(started["run_id"])
        assert duplicate.get(timeout=30) == "SKIPPED"
    with sessions() as session:
        persisted = session.scalar(select(AnalysisJob).where(AnalysisJob.id == job_id))
        assert persisted.status == "SUCCEEDED"
        assert persisted.progress == 100
    engine.dispose()
