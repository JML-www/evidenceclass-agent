"""失败必须带着「该做什么」一起到达界面。

2026-09-28 事故：界面拿到 ``OperationalError`` 这个字符串，对**所有**失败显示
同一句「请检查媒体格式和大小，再重新运行」。用户于是反复重传素材、反复重跑，
每次都同样失败——因为真正原因是数据库结构过期，而正确处置（重启让结构自愈）
从未被表达出来。

这些测试锁住两件事：
1. 新失败会落库结构化字段（类别／可重试性／处置动作／说明）；
2. **历史记录**（只存了异常类名）也能在读时补算出正确处置，不必回填数据。
"""

from __future__ import annotations

import uuid
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import create_app
from apps.worker.queue import InProcessTaskQueue
from packages.object_storage.store import InMemoryObjectStore
from packages.persistence.database import create_db_engine, make_session_factory
from packages.persistence.models import (
    AgentRun,
    AnalysisJob,
    Base,
    User,
    Workspace,
    WorkspaceMember,
)


def _build(tmp_path):
    database = tmp_path / "failures.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(id=user_id, email="fail@example.test", password_hash=hash_password("pw12345!"))
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="失败面测试", owner_id=user_id))
        session.flush()
        session.add(
            WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role="OWNER")
        )
    app = create_app(
        AppSettings(
            database_url=f"sqlite:///{database.as_posix()}",
            auth_secret="test-secret",
            worker_mode="manual",
            create_schema=False,
        ),
        session_factory=sessions,
        object_store=InMemoryObjectStore(),
        task_queue=InProcessTaskQueue(None, auto_run=False),
    )
    return TestClient(app), sessions, workspace_id


def _auth(client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": "fail@example.test", "password": "pw12345!"},
    )
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _failed_job(sessions, workspace_id, *, code: str, message: str = "") -> uuid.UUID:
    job_id = uuid.uuid4()
    with sessions() as session, session.begin():
        session.add(
            AnalysisJob(
                id=job_id,
                workspace_id=workspace_id,
                mode="video",
                status="FAILED",
                progress=100,
                request_json={"goal": "课堂分析"},
                error_code=code,
                error_message=message,
            )
        )
    return job_id


def test_legacy_operational_error_row_is_repaired_at_read_time(tmp_path) -> None:
    """历史行只存了 ``OperationalError``，也必须给出「重启自愈」。

    这是事故的原样复现：库里就是这么存的，界面必须能识别出它其实是结构问题。
    """

    client, sessions, workspace_id = _build(tmp_path)
    headers = _auth(client)
    job_id = _failed_job(
        sessions,
        workspace_id,
        code="OperationalError",
        message="table evidence_items has no column named timestamp_ms",
    )

    resp = client.get(f"/api/v1/jobs/{job_id}", headers=headers)

    assert resp.status_code == 200
    body = resp.json()
    assert body["error_code"] == "OperationalError", "原始错误码应当保留，便于排查"
    assert body["error_category"] == "SCHEMA"
    assert body["error_action"] == "RESTART_TO_HEAL"
    assert body["error_retryable"] is False
    assert "重启" in body["error_hint"]


def test_legacy_unsupported_media_row_points_back_at_the_media(tmp_path) -> None:
    """素材类失败仍然要指向素材，不能被一律归成系统问题。"""

    client, sessions, workspace_id = _build(tmp_path)
    headers = _auth(client)
    job_id = _failed_job(
        sessions, workspace_id, code="UnsupportedMediaError", message="codec not supported"
    )

    resp = client.get(f"/api/v1/jobs/{job_id}", headers=headers)

    body = resp.json()
    assert body["error_category"] == "MEDIA"
    assert body["error_action"] == "FIX_MEDIA"


def test_structured_failure_columns_win_over_derivation(tmp_path) -> None:
    """已经落库的结构化字段优先，不被读时推导覆盖。"""

    client, sessions, workspace_id = _build(tmp_path)
    headers = _auth(client)
    job_id = uuid.uuid4()
    with sessions() as session, session.begin():
        session.add(
            AnalysisJob(
                id=job_id,
                workspace_id=workspace_id,
                mode="video",
                status="FAILED",
                progress=100,
                request_json={"goal": "课堂分析"},
                error_code="MEDIA_CORRUPT",
                error_message="decode failed",
                error_category="MEDIA",
                error_retryable=False,
                error_action="FIX_MEDIA",
                error_hint="素材无法完整解码。",
                failed_stage="media_probe",
            )
        )

    resp = client.get(f"/api/v1/jobs/{job_id}", headers=headers)

    body = resp.json()
    assert body["error_action"] == "FIX_MEDIA"
    assert body["error_hint"] == "素材无法完整解码。"
    assert body["failed_stage"] == "media_probe"


def test_successful_job_has_no_failure_fields(tmp_path) -> None:
    """成功的任务不应被补上面向失败的动作。"""

    client, sessions, workspace_id = _build(tmp_path)
    headers = _auth(client)
    job_id = uuid.uuid4()
    with sessions() as session, session.begin():
        session.add(
            AnalysisJob(
                id=job_id,
                workspace_id=workspace_id,
                mode="video",
                status="SUCCEEDED",
                progress=100,
                request_json={"goal": "课堂分析"},
            )
        )

    resp = client.get(f"/api/v1/jobs/{job_id}", headers=headers)

    body = resp.json()
    assert body["error_code"] is None
    assert body["error_action"] is None
    assert body["error_hint"] is None


def _failed_job_with_failure(sessions, workspace_id) -> uuid.UUID:
    """一个「失败且带结构化失败信息」的任务，用来测重新排队时的清理。"""

    job_id = uuid.uuid4()
    run_id = uuid.uuid4()
    with sessions() as session, session.begin():
        session.add(
            AnalysisJob(
                id=job_id,
                workspace_id=workspace_id,
                mode="video",
                status="FAILED",
                progress=100,
                request_json={"goal": "课堂分析"},
                error_code="MEDIA_CORRUPT",
                error_message="decode failed",
                error_category="MEDIA",
                error_retryable=False,
                error_action="FIX_MEDIA",
                error_hint="素材无法完整解码。",
                failed_stage="media_probe",
            )
        )
        session.flush()
        session.add(
            AgentRun(
                id=run_id,
                job_id=job_id,
                graph_version="v1",
                status="ERRORED",
                active_slot="active",
            )
        )
    return job_id


def test_retry_clears_stale_failure_so_the_card_stops_offering_an_action(tmp_path) -> None:
    """重新排队后必须清掉失败展示字段，并且**新建**一次尝试而不是复用旧 run。

    不清字段的话，任务已经在「排队中」却仍显示上一条错误和它的处置按钮，
    用户会以为还没重试而反复点击。复用旧 run 的话，上一尝试的失败痕迹会被
    覆盖——对一个以可审计立命的平台，那是自相矛盾。
    """

    client, sessions, workspace_id = _build(tmp_path)
    headers = _auth(client)
    job_id = _failed_job_with_failure(sessions, workspace_id)

    resp = client.post(
        f"/api/v1/jobs/{job_id}/retry",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )

    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    assert body["attempt"] == 2

    detail = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
    assert detail["status"] == "QUEUED"
    assert detail["attempt"] == 2
    assert detail["error_code"] is None
    assert detail["error_action"] is None
    assert detail["error_hint"] is None
    assert detail["failed_stage"] is None

    # 尝试血缘：旧 run 留档，新 run 拿到 active 槽位。
    with sessions() as session:
        runs = session.scalars(
            select(AgentRun).where(AgentRun.job_id == job_id).order_by(AgentRun.attempt)
        ).all()
    assert [r.attempt for r in runs] == [1, 2], "第二次尝试必须是独立记录"
    assert str(runs[1].id) == body["run_id"]
    assert runs[1].active_slot == "active"
    assert runs[0].active_slot is None
    assert runs[0].status == "ERRORED", "旧尝试的状态不能被重试抹掉"


def test_retry_is_rejected_for_a_job_that_is_not_failed(tmp_path) -> None:
    """只有失败的任务可以重新排队；成功任务不应被误重试。"""

    client, sessions, workspace_id = _build(tmp_path)
    headers = _auth(client)
    job_id = uuid.uuid4()
    with sessions() as session, session.begin():
        session.add(
            AnalysisJob(
                id=job_id,
                workspace_id=workspace_id,
                mode="video",
                status="SUCCEEDED",
                progress=100,
                request_json={"goal": "课堂分析"},
            )
        )

    resp = client.post(
        f"/api/v1/jobs/{job_id}/retry",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )

    assert resp.status_code >= 400
