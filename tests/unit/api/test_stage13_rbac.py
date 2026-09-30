"""阶段 13.1 验收：A/B 两个 workspace 的越权测试矩阵。

覆盖两层防护：
1. **数据面**：B 租户的凭证不能读 A 租户的资源（越权 header 直接被拒）。
2. **资源级**：同一 workspace 内，四种角色对写端点的准入是否符合权限矩阵。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import create_app
from packages.object_storage.store import InMemoryObjectStore
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import User, Workspace, WorkspaceMember

#: 账号 → (邮箱, 角色, 所属 workspace)
ACCOUNTS: dict[str, tuple[str, str, str]] = {
    "owner_a": ("owner@a.example.test", "OWNER", "A"),
    "analyst_a": ("analyst@a.example.test", "ANALYST", "A"),
    "reviewer_a": ("reviewer@a.example.test", "REVIEWER", "A"),
    "viewer_a": ("viewer@a.example.test", "VIEWER", "A"),
    "owner_b": ("owner@b.example.test", "OWNER", "B"),
}


@pytest.fixture()
def app_env(tmp_path):
    """建两个 workspace：A 内四种角色齐备，B 是独立租户。"""

    url = f"sqlite:///{(tmp_path / 'stage13-rbac.db').as_posix()}"
    engine = create_db_engine(url)
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    workspaces = {"A": uuid4(), "B": uuid4()}

    with sessions() as session, session.begin():
        placeholder = User(id=uuid4(), email="placeholder@example.test", password_hash="x")
        session.add(placeholder)
        session.flush()
        for name, workspace_id in workspaces.items():
            session.add(
                Workspace(id=workspace_id, name=f"workspace-{name}", owner_id=placeholder.id)
            )
        session.flush()
        for _key, (email, role, scope) in ACCOUNTS.items():
            user_id = uuid4()
            session.add(
                User(id=user_id, email=email, password_hash=hash_password("password"))
            )
            session.flush()
            session.add(
                WorkspaceMember(
                    workspace_id=workspaces[scope], user_id=user_id, role=role
                )
            )

    app = create_app(
        AppSettings(database_url=url, auth_secret="stage13-secret", create_schema=False),
        session_factory=sessions,
        object_store=InMemoryObjectStore(),
    )
    client = TestClient(app)
    tokens = {
        key: _login(client, email) for key, (email, _role, _scope) in ACCOUNTS.items()
    }
    return client, workspaces, tokens


def _login(client: TestClient, email: str) -> str:
    response = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "password"}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _auth(token: str, workspace_id=None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if workspace_id is not None:
        headers["X-Workspace-ID"] = str(workspace_id)
    return headers


# --------------------------------------------------------------------- 数据面


def test_other_tenant_cannot_use_foreign_workspace_header(app_env):
    """B 的凭证带上 A 的 workspace id 必须被拒——这是最直接的跨租户越权。"""

    client, workspaces, tokens = app_env
    response = client.get(
        "/api/v1/jobs", headers=_auth(tokens["owner_b"], workspaces["A"])
    )
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


def test_other_tenant_cannot_read_foreign_job(app_env):
    """即便是自己 workspace 的合法身份，也不能按 id 直接读别人的任务。"""

    client, workspaces, tokens = app_env
    created = client.post(
        "/api/v1/jobs",
        headers=_auth(tokens["owner_a"]),
        json={"mode": "image", "goal": "跨租户读取测试"},
    )
    assert created.status_code == 201
    job_id = created.json()["job_id"]

    response = client.get(
        f"/api/v1/jobs/{job_id}", headers=_auth(tokens["owner_b"])
    )
    assert response.status_code in (403, 404)


# --------------------------------------------------------------------- 角色矩阵


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        ("owner_a", 201),
        ("analyst_a", 201),
        ("reviewer_a", 403),
        ("viewer_a", 403),
    ],
)
def test_job_create_permission_by_role(app_env, account, expected):
    """创建任务：Owner 与 Analyst 可用，Reviewer 与 Viewer 只读。"""

    client, _workspaces, tokens = app_env
    response = client.post(
        "/api/v1/jobs",
        headers=_auth(tokens[account]),
        json={"mode": "image", "goal": "角色矩阵测试"},
    )
    assert response.status_code == expected, (
        f"{account} 期望 {expected}，得到 {response.status_code}"
    )


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        ("owner_a", 200),
        ("analyst_a", 200),
        ("reviewer_a", 403),
        ("viewer_a", 403),
    ],
)
def test_job_run_permission_by_role(app_env, account, expected):
    """启动任务：Owner 与 Analyst 可用；用不存在的 job 也能区分出 403 与 404。"""

    client, _workspaces, tokens = app_env
    response = client.post(
        f"/api/v1/jobs/{uuid4()}/start", headers=_auth(tokens[account])
    )
    if expected == 403:
        assert response.status_code == 403
    else:
        # 权限通过后才轮到"任务不存在"
        assert response.status_code != 403


@pytest.mark.parametrize(
    ("account", "allowed"),
    [
        ("owner_a", True),
        ("reviewer_a", True),
        ("analyst_a", False),
        ("viewer_a", False),
    ],
)
def test_review_decision_permission_by_role(app_env, account, allowed):
    """人工复核：Reviewer 的本职，Owner 兜底；Analyst 与 Viewer 无权。"""

    client, _workspaces, tokens = app_env
    response = client.post(
        f"/api/v1/review-items/{uuid4()}/decision",
        headers=_auth(tokens[account]),
        json={"decision": "APPROVED", "reason": "矩阵测试"},
    )
    if allowed:
        assert response.status_code != 403
    else:
        assert response.status_code == 403


@pytest.mark.parametrize(
    ("account", "allowed"),
    [
        ("owner_a", True),
        ("analyst_a", False),
        ("reviewer_a", False),
        ("viewer_a", False),
    ],
)
def test_workspace_manage_permission_by_role(app_env, account, allowed):
    """成员管理只有 Owner 能做。"""

    client, _workspaces, tokens = app_env
    response = client.post(
        "/api/v1/workspace/members",
        headers=_auth(tokens[account]),
        json={"email": "viewer@a.example.test", "role": "VIEWER"},
    )
    if allowed:
        assert response.status_code != 403
    else:
        assert response.status_code == 403


@pytest.mark.parametrize("account", ["owner_a", "analyst_a", "reviewer_a", "viewer_a"])
def test_every_role_can_read_jobs(app_env, account):
    """读取能力对四个角色一致开放。"""

    client, _workspaces, tokens = app_env
    response = client.get("/api/v1/jobs", headers=_auth(tokens[account]))
    assert response.status_code == 200


# --------------------------------------------------------------------- 成员管理


def test_owner_can_grant_viewer_role(app_env):
    """Owner 把 B 的用户拉进 A，并赋予只读角色，之后对方受限于 Viewer 权限。"""

    client, _workspaces, tokens = app_env
    granted = client.post(
        "/api/v1/workspace/members",
        headers=_auth(tokens["owner_a"]),
        json={"email": "owner@b.example.test", "role": "VIEWER"},
    )
    assert granted.status_code == 201

    # 该用户此时同时属于 A（Viewer）与 B（Owner）。显式指定 A 时只读：
    switched = client.get(
        "/api/v1/jobs",
        headers=_auth(tokens["owner_b"], _workspaces["A"]),
    )
    assert switched.status_code == 200
    denied = client.post(
        "/api/v1/jobs",
        headers=_auth(tokens["owner_b"], _workspaces["A"]),
        json={"mode": "image", "goal": "以 Viewer 身份创建"},
    )
    assert denied.status_code == 403


def test_last_owner_cannot_be_demoted(app_env):
    """工作区必须始终保留至少一个 Owner，否则会失去管理能力。"""

    client, _workspaces, tokens = app_env
    members = client.get(
        "/api/v1/workspace/members", headers=_auth(tokens["owner_a"])
    ).json()
    owner = next(item for item in members if item["email"] == "owner@a.example.test")

    response = client.patch(
        f"/api/v1/workspace/members/{owner['user_id']}",
        headers=_auth(tokens["owner_a"]),
        json={"email": "owner@a.example.test", "role": "VIEWER"},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "LAST_OWNER"


def test_owner_can_promote_then_demote_after_second_owner(app_env):
    """存在第二个 Owner 后，降级原 Owner 是被允许的。"""

    client, _workspaces, tokens = app_env
    promoted = client.post(
        "/api/v1/workspace/members",
        headers=_auth(tokens["owner_a"]),
        json={"email": "analyst@a.example.test", "role": "OWNER"},
    )
    assert promoted.status_code == 201

    members = client.get(
        "/api/v1/workspace/members", headers=_auth(tokens["owner_a"])
    ).json()
    owner = next(item for item in members if item["email"] == "owner@a.example.test")
    demoted = client.patch(
        f"/api/v1/workspace/members/{owner['user_id']}",
        headers=_auth(tokens["owner_a"]),
        json={"email": "owner@a.example.test", "role": "REVIEWER"},
    )
    assert demoted.status_code == 200
    assert demoted.json()["role"] == "REVIEWER"
