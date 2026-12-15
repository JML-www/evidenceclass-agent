"""账号体系与多工作空间的行为测试。

覆盖四件事：
1. 注册后能直接登录，登录响应的 workspace 是自动建的那个；
2. 一个账号可以建多个工作空间，并能通过 ``X-Workspace-ID`` 切换；
3. 切换工作空间后看不到别的工作空间的资源（隔离必须真的生效）；
4. 忘记密码：申请 → 拿码 → 改密 → 用新密码登录。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from apps.api.config import AppSettings
from apps.api.main import create_app
from packages.object_storage.store import InMemoryObjectStore
from packages.persistence import Base, create_db_engine, make_session_factory


@pytest.fixture()
def client(tmp_path):
    url = f"sqlite:///{(tmp_path / 'accounts.db').as_posix()}"
    engine = create_db_engine(url)
    Base.metadata.create_all(engine)
    settings = AppSettings(
        database_url=url,
        auth_secret="test-secret",
        # 本地模式：验证码随响应返回，测试才能拿到它走完改密流程。
        expose_reset_code=True,
    )
    app = create_app(
        settings=settings,
        session_factory=make_session_factory(engine),
        object_store=InMemoryObjectStore(),
    )
    with TestClient(app) as test_client:
        yield test_client


def _register(client: TestClient, email: str, workspace: str = "默认工作区") -> dict:
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "password123", "workspace_name": workspace},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _auth(token: str, workspace_id: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if workspace_id:
        headers["X-Workspace-ID"] = workspace_id
    return headers


def test_register_creates_a_workspace_and_token(client):
    body = _register(client, "owner@example.test")

    assert body["access_token"]
    assert body["workspace_id"], "注册必须自动建一个工作空间"

    me = client.get("/api/v1/me", headers=_auth(body["access_token"]))
    assert me.status_code == 200
    assert me.json()["email"] == "owner@example.test"
    assert me.json()["role"] == "OWNER"


def test_one_account_can_create_and_switch_workspaces(client):
    body = _register(client, "multi@example.test", workspace="第一个空间")
    token = body["access_token"]

    created = client.post(
        "/api/v1/workspaces", json={"name": "第二个空间"}, headers=_auth(token)
    )
    assert created.status_code == 201, created.text
    second_id = created.json()["workspace_id"]

    listed = client.get("/api/v1/workspaces", headers=_auth(token))
    assert listed.status_code == 200
    names = [item["name"] for item in listed.json()]
    assert names == ["第一个空间", "第二个空间"], "列表要按创建时间排序并包含全部空间"
    assert [item["is_current"] for item in listed.json()] == [True, False]

    # 切到第二个空间：同一个令牌 + X-Workspace-ID 即可，不需要重新登录。
    me = client.get(
        "/api/v1/me", headers=_auth(token, workspace_id=second_id)
    )
    assert me.status_code == 200
    assert me.json()["workspace_id"] == second_id
    assert me.json()["workspace_name"] == "第二个空间"


def test_workspace_switch_isolates_jobs(client):
    body = _register(client, "isolate@example.test", workspace="A 空间")
    token = body["access_token"]
    workspace_a = body["workspace_id"]
    workspace_b = client.post(
        "/api/v1/workspaces", json={"name": "B 空间"}, headers=_auth(token)
    ).json()["workspace_id"]

    created = client.post(
        "/api/v1/jobs",
        json={"mode": "image", "goal": "A 空间的任务"},
        headers=_auth(token, workspace_id=workspace_a),
    )
    assert created.status_code in (200, 201), created.text

    in_a = client.get("/api/v1/jobs", headers=_auth(token, workspace_id=workspace_a))
    in_b = client.get("/api/v1/jobs", headers=_auth(token, workspace_id=workspace_b))

    assert len(in_a.json()) == 1
    assert in_b.json() == [], "切换工作空间后不能看到另一个空间的资源"


def test_workspace_switch_rejects_foreign_workspace(client):
    """别人的 workspace id 不能拿来当 header 用。"""

    body = _register(client, "outsider@example.test")
    other = _register(client, "stranger@example.test", workspace="别人的空间")

    response = client.get(
        "/api/v1/me", headers=_auth(body["access_token"], workspace_id=other["workspace_id"])
    )
    assert response.status_code in (403, 404), response.text


def test_password_reset_flow(client):
    _register(client, "reset@example.test")

    requested = client.post(
        "/api/v1/auth/password-reset/request", json={"email": "reset@example.test"}
    )
    assert requested.status_code == 202
    code = requested.json()["code"]
    assert code and len(code) == 6
    assert requested.json()["delivery"] == "local"

    confirmed = client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"email": "reset@example.test", "code": code, "new_password": "brandnew456"},
    )
    assert confirmed.status_code == 200, confirmed.text

    # 旧密码失效，新密码可用。
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"email": "reset@example.test", "password": "password123"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"email": "reset@example.test", "password": "brandnew456"},
        ).status_code
        == 200
    )


def test_password_reset_code_is_single_use(client):
    _register(client, "once@example.test")
    code = client.post(
        "/api/v1/auth/password-reset/request", json={"email": "once@example.test"}
    ).json()["code"]

    first = client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"email": "once@example.test", "code": code, "new_password": "firstpass1"},
    )
    assert first.status_code == 200

    second = client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"email": "once@example.test", "code": code, "new_password": "secondpass2"},
    )
    assert second.status_code == 400, "同一个验证码不能用第二次"


def test_password_reset_request_does_not_leak_registration(client):
    """未注册的邮箱也必须返回同样的 202，否则接口就成了账号探测器。"""

    response = client.post(
        "/api/v1/auth/password-reset/request", json={"email": "nobody@example.test"}
    )
    assert response.status_code == 202
    assert response.json()["status"] == "accepted"
    assert response.json()["code"] is None


def test_wrong_reset_code_is_rejected(client):
    _register(client, "wrong@example.test")
    client.post("/api/v1/auth/password-reset/request", json={"email": "wrong@example.test"})

    response = client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"email": "wrong@example.test", "code": "000000", "new_password": "whatever12"},
    )
    assert response.status_code == 400


def test_login_is_throttled_after_repeated_failures(client):
    """????????????????????"""

    _register(client, "throttle@example.test")
    for _ in range(5):
        response = client.post(
            "/api/v1/auth/login",
            json={"email": "throttle@example.test", "password": "wrong-password"},
        )
        assert response.status_code == 401

    blocked = client.post(
        "/api/v1/auth/login",
        json={"email": "throttle@example.test", "password": "wrong-password"},
    )
    assert blocked.status_code == 429

    # ????????????????????????
    correct = client.post(
        "/api/v1/auth/login",
        json={"email": "throttle@example.test", "password": "password123"},
    )
    assert correct.status_code == 429
