"""工作区出境策略接口的行为契约。

这个接口最容易出的错是**看起来改了、其实没改**：界面显示某个值，而模型调用
按另一个值判断。所以响应里必须同时给出「生效值」「显式值」「生效值来源」——
缺任何一个，「当前为什么是 local_only」就只能靠读代码回答。

另一类是权限：改政策会改变整个工作区的隐私边界，普通成员不应能改。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import create_app
from apps.worker.queue import InProcessTaskQueue
from packages.model_gateway.egress import ENV_VAR
from packages.object_storage.store import InMemoryObjectStore
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import User, Workspace, WorkspaceMember


@pytest.fixture(autouse=True)
def _no_deployment_default(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)


def _build(tmp_path, *, role: str = "OWNER"):
    database = tmp_path / "policy.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(
                id=user_id,
                email="policy@example.test",
                password_hash=hash_password("correct horse"),
            )
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="Policy", owner_id=user_id))
        session.flush()
        session.add(
            WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=role)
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
    client = TestClient(app)
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "policy@example.test", "password": "correct horse"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    return client, headers, engine


def test_get_reports_effective_value_and_its_source(tmp_path, monkeypatch):
    """未设置工作区值时，生效值来自部署默认，且必须如实标出来源。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    client, headers, engine = _build(tmp_path)

    response = client.get("/api/v1/workspace/policy", headers=headers)
    engine.dispose()

    assert response.status_code == 200
    body = response.json()
    assert body["egress_policy"] == "media_external_allowed"
    assert body["egress_policy_explicit"] is None
    assert body["egress_policy_source"] == "deployment"
    assert body["deployment_egress_policy"] == "media_external_allowed"


def test_put_sets_an_explicit_value_that_wins(tmp_path, monkeypatch):
    """显式设置后来源必须变成 workspace，生效值跟着变。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    client, headers, engine = _build(tmp_path)

    response = client.put(
        "/api/v1/workspace/policy", headers=headers, json={"egress_policy": "local_only"}
    )
    engine.dispose()

    assert response.status_code == 200
    body = response.json()
    assert body["egress_policy"] == "local_only"
    assert body["egress_policy_explicit"] == "local_only"
    assert body["egress_policy_source"] == "workspace"


def test_put_null_clears_the_workspace_setting(tmp_path, monkeypatch):
    """传 null 是「清除」，不是「保持不变」：之后应回到跟随部署默认。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    client, headers, engine = _build(tmp_path)
    client.put(
        "/api/v1/workspace/policy", headers=headers, json={"egress_policy": "local_only"}
    )

    response = client.put(
        "/api/v1/workspace/policy", headers=headers, json={"egress_policy": None}
    )
    engine.dispose()

    assert response.status_code == 200
    body = response.json()
    assert body["egress_policy_explicit"] is None
    assert body["egress_policy"] == "media_external_allowed"
    assert body["egress_policy_source"] == "deployment"


def test_put_requires_the_field_so_a_sloppy_client_cannot_clear_it(tmp_path):
    """漏传字段必须是 422，不能被当成「清除」而悄悄放宽隐私边界。"""

    client, headers, engine = _build(tmp_path)
    response = client.put("/api/v1/workspace/policy", headers=headers, json={})
    engine.dispose()

    assert response.status_code == 422


def test_put_rejects_an_unknown_value(tmp_path):
    client, headers, engine = _build(tmp_path)
    response = client.put(
        "/api/v1/workspace/policy", headers=headers, json={"egress_policy": "wide_open"}
    )
    engine.dispose()

    assert response.status_code == 422


def test_non_owner_cannot_change_the_egress_policy(tmp_path, monkeypatch):
    """改政策会改变整个工作区的隐私边界，非 Owner 必须被挡住。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    client, headers, engine = _build(tmp_path, role="VIEWER")

    read = client.get("/api/v1/workspace/policy", headers=headers)
    write = client.put(
        "/api/v1/workspace/policy", headers=headers, json={"egress_policy": "local_only"}
    )
    engine.dispose()

    assert read.status_code == 200, "只读成员应当能看"
    assert write.status_code == 403, "只读成员不能改"
