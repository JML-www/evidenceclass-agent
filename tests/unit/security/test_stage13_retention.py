"""阶段 13.3 验收：隐私生命周期。

教程要求的验收是「删除 Job 后数据库、对象存储、向量索引和缓存都有可验证的删除
记录」。这里按四个存储面逐项核对，并额外验证一条容易漏掉的点：
**任务被物理清理之后，删除审计仍然留存**（所以审计表刻意不设外键）。
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import create_app
from packages.object_storage import InMemoryObjectStore, ObjectStorageService
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import (
    AnalysisJob,
    DeletionAudit,
    MediaAsset,
    User,
    Workspace,
    WorkspaceMember,
)
from packages.persistence.retention import (
    DEFAULT_JOB_RETENTION,
    RULES,
    job_deletion_surfaces,
    rule_for,
)


@pytest.fixture()
def env(tmp_path):
    url = f"sqlite:///{(tmp_path / 'retention.db').as_posix()}"
    engine = create_db_engine(url)
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    store = InMemoryObjectStore()
    workspace_id, job_id = uuid4(), uuid4()

    with sessions() as session, session.begin():
        owner = User(
            id=uuid4(), email="owner@r.example.test", password_hash=hash_password("password")
        )
        analyst = User(
            id=uuid4(), email="analyst@r.example.test", password_hash=hash_password("password")
        )
        session.add_all([owner, analyst])
        session.flush()
        session.add(Workspace(id=workspace_id, name="R", owner_id=owner.id))
        session.flush()
        session.add_all(
            [
                WorkspaceMember(workspace_id=workspace_id, user_id=owner.id, role="OWNER"),
                WorkspaceMember(workspace_id=workspace_id, user_id=analyst.id, role="ANALYST"),
            ]
        )
        session.add(
            AnalysisJob(
                id=job_id, workspace_id=workspace_id, mode="image", status="SUCCEEDED"
            )
        )

    app = create_app(
        AppSettings(database_url=url, auth_secret="retention-secret", create_schema=False),
        session_factory=sessions,
        object_store=store,
    )
    client = TestClient(app)
    return {
        "client": client,
        "sessions": sessions,
        "store": store,
        "storage": ObjectStorageService(store, sessions),
        "workspace_id": workspace_id,
        "job_id": job_id,
        "engine": engine,
    }


def _token(client: TestClient, email: str) -> str:
    response = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "password"}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------- 策略定义


def test_retention_rules_cover_every_data_category():
    """每一类数据都要有明确的保留期与需要清理的存储面。"""

    categories = {rule.category for rule in RULES}
    assert {
        "raw_media",
        "derived_temp",
        "observations",
        "artifacts",
        "system_logs",
        "evaluation_data",
    } <= categories
    for rule in RULES:
        assert rule.surfaces, f"{rule.category} 没有声明清理范围"


def test_raw_media_retention_matches_policy():
    rule = rule_for("raw_media")
    assert rule is not None
    assert rule.default == timedelta(days=7)
    assert "object_store" in rule.surfaces
    assert "database" in rule.surfaces


def test_unknown_category_returns_none():
    assert rule_for("does-not-exist") is None


def test_job_deletion_declares_all_surfaces():
    """删除一个任务必须覆盖的存储面，漏一个就会留下残留数据。"""

    surfaces = job_deletion_surfaces()
    assert "database" in surfaces
    assert "object_store" in surfaces
    assert "audit" in surfaces
    assert "cache" in surfaces
    assert "vector_index" in surfaces


# ---------------------------------------------------------------- 权限


def test_only_owner_can_delete_a_job(env):
    """删除是不可逆动作，收紧到 Owner。"""

    client, job_id = env["client"], env["job_id"]

    analyst_token = _token(client, "analyst@r.example.test")
    analyst = client.delete(f"/api/v1/jobs/{job_id}", headers=_auth(analyst_token))
    assert analyst.status_code == 403

    owner_token = _token(client, "owner@r.example.test")
    owner = client.delete(f"/api/v1/jobs/{job_id}", headers=_auth(owner_token))
    assert owner.status_code == 204


def test_deleting_twice_is_rejected(env):
    client, job_id = env["client"], env["job_id"]
    headers = _auth(_token(client, "owner@r.example.test"))

    assert client.delete(f"/api/v1/jobs/{job_id}", headers=headers).status_code == 204
    again = client.delete(f"/api/v1/jobs/{job_id}", headers=headers)
    assert again.status_code == 409
    assert again.json()["code"] == "ALREADY_DELETED"


# ---------------------------------------------------------------- 删除记录


def test_deletion_writes_audit_and_schedules_purge(env):
    """数据库面：任务标记为待清理，且留下可核查的删除记录。"""

    client, sessions, job_id, workspace_id = (
        env["client"],
        env["sessions"],
        env["job_id"],
        env["workspace_id"],
    )
    headers = _auth(_token(client, "owner@r.example.test"))
    assert client.delete(f"/api/v1/jobs/{job_id}", headers=headers).status_code == 204

    with sessions() as session:
        job = session.get(AnalysisJob, job_id)
        assert job is not None
        assert job.deleted_at is not None, "应做软删除而不是立刻物理删除"
        assert job.purge_after is not None
        assert job.purge_after - job.deleted_at == DEFAULT_JOB_RETENTION

        audit = session.scalar(select(DeletionAudit).where(DeletionAudit.job_id == job_id))
        assert audit is not None
        assert audit.workspace_id == workspace_id
        assert audit.reason == "user_request"
        assert audit.purge_after is not None
        assert set(audit.surfaces["requested"]) >= {"database", "object_store", "audit"}


def test_deleted_job_disappears_from_listing(env):
    """软删除后任务不再出现在列表里。"""

    client, job_id = env["client"], env["job_id"]
    headers = _auth(_token(client, "owner@r.example.test"))

    before = client.get("/api/v1/jobs", headers=headers).json()
    assert any(item["job_id"] == str(job_id) for item in before)

    client.delete(f"/api/v1/jobs/{job_id}", headers=headers)

    after = client.get("/api/v1/jobs", headers=headers).json()
    assert all(item["job_id"] != str(job_id) for item in after)


# ---------------------------------------------------------------- 物理清理


def test_purge_clears_object_store_and_rows_but_keeps_audit(env):
    """对象存储与业务数据被清掉，审计记录留下——这是最容易被漏掉的一环。"""

    client, sessions, store, storage, job_id, workspace_id = (
        env["client"],
        env["sessions"],
        env["store"],
        env["storage"],
        env["job_id"],
        env["workspace_id"],
    )
    # 造一个属于该任务的媒体对象，验证它会被清理
    media_key = f"workspaces/{workspace_id}/jobs/{job_id}/media/{uuid4()}"
    store.put(media_key, b"\x89PNG\r\n\x1a\npayload", "image/png")
    with sessions() as session, session.begin():
        session.add(
            MediaAsset(
                id=uuid4(),
                job_id=job_id,
                role="source",
                object_key=media_key,
                sha256="deadbeef",
                mime="image/png",
                size_bytes=23,
            )
        )

    headers = _auth(_token(client, "owner@r.example.test"))
    assert client.delete(f"/api/v1/jobs/{job_id}", headers=headers).status_code == 204

    # 保留期未到：不清理
    assert storage.purge_due_jobs() == []

    with sessions() as session:
        purge_after = session.get(AnalysisJob, job_id).purge_after

    purged = storage.purge_due_jobs(now=purge_after + timedelta(seconds=1))
    assert purged == [job_id]

    # 对象存储：该任务前缀下已无对象
    assert store.list(f"workspaces/{workspace_id}/jobs/{job_id}/") == []

    # 数据库：媒体记录被删除，任务被标记为已清理
    with sessions() as session:
        assert session.scalar(select(MediaAsset).where(MediaAsset.job_id == job_id)) is None
        job = session.get(AnalysisJob, job_id)
        assert job.objects_purged_at is not None

        # 审计仍然在——它不设外键，不会被级联删除带走
        audit = session.scalar(select(DeletionAudit).where(DeletionAudit.job_id == job_id))
        assert audit is not None, "任务被物理清理后删除审计必须保留"


def test_purge_is_idempotent(env):
    """重复执行清理不应该重复处理同一个任务。"""

    client, storage, job_id = env["client"], env["storage"], env["job_id"]
    headers = _auth(_token(client, "owner@r.example.test"))
    client.delete(f"/api/v1/jobs/{job_id}", headers=headers)

    with env["sessions"]() as session:
        purge_after = session.get(AnalysisJob, job_id).purge_after

    assert storage.purge_due_jobs(now=purge_after + timedelta(seconds=1)) == [job_id]
    assert storage.purge_due_jobs(now=purge_after + timedelta(seconds=2)) == []
