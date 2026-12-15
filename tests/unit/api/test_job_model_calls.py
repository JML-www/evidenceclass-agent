"""任务级模型调用台账：接口必须能回答「这次到底谁在跑」。

设置页里的模型选择只说明**配置**。换了基底模型之后，唯一的证据是这次任务
实际记录到的 Provider 与模型名。这些用例锁住三件事：

1. 有记录时，接口按 Provider + 模型 + 能力分组返回；
2. 没记录时返回 ``recorded=false``，而不是一个看起来正常的「0 次」；
3. 成本部分未知时不给总额——把未知写成 0 会让报表看起来免费。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import create_app
from apps.worker.queue import InProcessTaskQueue
from apps.worker.runtime import RuntimeWorker
from packages.object_storage import ObjectStorageService
from packages.object_storage.store import InMemoryObjectStore
from packages.observability.model_ledger import InvocationRecord, write_invocations
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import User, Workspace, WorkspaceMember

FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "structured" / "video-demo.json"


def _client(tmp_path):
    database = tmp_path / "ledger-api.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(id=user_id, email="ledger@example.test", password_hash=hash_password("pw-123456"))
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="Ledger", owner_id=user_id))
        session.flush()
        session.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role="OWNER"))
    store = InMemoryObjectStore()
    worker = RuntimeWorker(sessions, ObjectStorageService(store, sessions))
    queue = InProcessTaskQueue(worker, auto_run=False)
    app = create_app(
        AppSettings(
            database_url=f"sqlite:///{database.as_posix()}",
            auth_secret="test-secret",
            worker_mode="manual",
            create_schema=False,
        ),
        session_factory=sessions,
        object_store=store,
        task_queue=queue,
    )
    return TestClient(app), app, sessions, store, engine


def _headers(client) -> dict[str, str]:
    token = client.post(
        "/api/v1/auth/login",
        json={"email": "ledger@example.test", "password": "pw-123456"},
    ).json()["access_token"]
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": "k-1"}


def _create_job(client, headers, key: str = "job-1") -> str:
    created = client.post(
        "/api/v1/jobs",
        headers={**headers, "Idempotency-Key": key},
        json={"mode": "structured", "goal": "统计可见行为"},
    )
    assert created.status_code == 201
    return created.json()["job_id"]


def test_model_calls_endpoint_reports_recorded_invocations(tmp_path):
    client, _app, sessions, _store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _create_job(client, headers)

    with sessions() as session, session.begin():
        write_invocations(
            session,
            job_id=UUID(job_id),
            records=[
                InvocationRecord(
                    provider="zhipu-glm",
                    model="glm-4v-flash",
                    capability="vision",
                    latency_ms=1500,
                    input_tokens=800,
                    output_tokens=100,
                    cost=0.0,
                    cost_known=True,
                ),
                InvocationRecord(
                    provider="zhipu-glm",
                    model="glm-4v-flash",
                    capability="vision",
                    status="FAILED",
                    error_code="SchemaParseError",
                    latency_ms=500,
                ),
            ],
        )

    payload = client.get(f"/api/v1/jobs/{job_id}/model-calls", headers=headers).json()

    assert payload["recorded"] is True
    assert payload["total_calls"] == 2
    assert payload["failed_calls"] == 1
    entry = payload["entries"][0]
    assert entry["provider"] == "zhipu-glm"
    assert entry["model"] == "glm-4v-flash"
    assert entry["capability"] == "vision"
    assert entry["calls"] == 2
    assert entry["failed"] == 1
    # 一次 0 元已知、一次价格未知 → 总额必须是 None。
    assert payload["cost"] is None
    assert payload["cost_known_calls"] == 1
    engine.dispose()


def test_model_calls_endpoint_distinguishes_no_record_from_zero(tmp_path):
    client, _app, _sessions, _store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _create_job(client, headers)

    payload = client.get(f"/api/v1/jobs/{job_id}/model-calls", headers=headers).json()

    assert payload["recorded"] is False
    assert payload["total_calls"] == 0
    assert payload["entries"] == []
    assert payload["cost"] is None
    engine.dispose()


def test_model_calls_endpoint_is_scoped_to_the_job(tmp_path):
    """别的任务的调用不能串进来。"""

    client, _app, sessions, _store, engine = _client(tmp_path)
    headers = _headers(client)
    # 幂等键必须不同，否则第二次创建会命中幂等、返回同一个任务，
    # 「跨任务隔离」这条用例就变成自己跟自己比。
    mine = _create_job(client, headers, "job-a")
    other = _create_job(client, headers, "job-b")
    assert mine != other

    with sessions() as session, session.begin():
        write_invocations(
            session,
            job_id=UUID(other),
            records=[InvocationRecord(provider="p", model="m", capability="vision")],
        )

    payload = client.get(f"/api/v1/jobs/{mine}/model-calls", headers=headers).json()
    assert payload["recorded"] is False

    other_payload = client.get(f"/api/v1/jobs/{other}/model-calls", headers=headers).json()
    assert other_payload["total_calls"] == 1
    engine.dispose()


def test_structured_fixture_job_still_uploadable(tmp_path):
    """保证本文件的辅助代码没把 fixture 用错（跑一次上传链路）。"""

    client, app, sessions, store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _create_job(client, headers)
    payload = FIXTURE.read_bytes()
    ticket = client.post(
        f"/api/v1/jobs/{job_id}/assets/uploads",
        headers=headers,
        json={"expected_mime": "application/json", "max_size_bytes": 5_000_000},
    ).json()
    store.put(ticket["object_key"], payload, "application/json")
    done = client.post(
        f"/api/v1/jobs/{job_id}/assets/uploads/{ticket['upload_id']}/complete",
        headers=headers,
        json={
            "expected_size_bytes": len(payload),
            "expected_sha256": hashlib.sha256(payload).hexdigest(),
        },
    )
    assert done.status_code == 200
    engine.dispose()
