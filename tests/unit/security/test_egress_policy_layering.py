"""回归测试：出境策略必须是**三层**的，且部署默认真的能生效。

背景（2026-09-30 实际事故）：

``workspace_policies.egress_policy`` 原本是 ``NOT NULL DEFAULT 'local_only'``。
于是「库里是 local_only」既可能是用户真的选了最严格档，也可能只是建行时抄了
默认值——**两者在数据里不可区分**。后果不是显示问题，而是功能失效：部署级
环境变量 ``EVIDENCECLASS_EGRESS_POLICY`` 被这份数据永远盖住，成了死配置。
服务端明明设成 ``media_external_allowed``，任务仍在 ``EGRESS_DENIED`` 上失败，
而且界面显示「当前 local_only」，完全看不出这是谁定的。

本文件锁住三件事：

1. 三层顺序：工作区显式配置 > 部署默认（环境变量）> local_only；
2. 「清除工作区设置」是一次独立操作，之后服务端调整默认值仍对它生效；
3. 老库里被默认值污染的行只复位一次，不会把用户后来真的选择「仅本地」抹掉。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa

from apps.api.main import _bootstrap_schema
from packages.model_gateway.egress import ENV_VAR, EgressDenied
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import User, Workspace
from packages.persistence.policies import (
    SOURCE_DEPLOYMENT,
    SOURCE_WORKSPACE,
    read_egress_policy,
    set_egress_policy,
    set_models,
)


@pytest.fixture(autouse=True)
def _no_deployment_default(monkeypatch):
    """默认在「部署未配置」状态下跑，避免宿主机的环境变量渗进断言。"""

    monkeypatch.delenv(ENV_VAR, raising=False)


def _workspace(tmp_path, name="policy.db"):
    engine = create_db_engine(f"sqlite:///{(tmp_path / name).as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    workspace_id = uuid4()
    with sessions() as session, session.begin():
        user = User(id=uuid4(), email="policy@w.example.test", password_hash="x")
        session.add(user)
        session.flush()
        session.add(Workspace(id=workspace_id, name="W", owner_id=user.id))
    return sessions, workspace_id, engine


def test_deployment_default_applies_when_workspace_has_no_setting(tmp_path, monkeypatch):
    """部署默认必须**真的**生效——这正是事故里失效的那一环。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    sessions, workspace_id, engine = _workspace(tmp_path)

    with sessions() as session:
        state = read_egress_policy(session, workspace_id)

    assert state.effective == "media_external_allowed"
    assert state.source == SOURCE_DEPLOYMENT
    assert state.explicit is None
    engine.dispose()


def test_workspace_setting_wins_over_deployment_default(tmp_path, monkeypatch):
    """工作区显式配置优先于部署默认（否则用户改不动自己的隐私边界）。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    sessions, workspace_id, engine = _workspace(tmp_path)

    with sessions() as session, session.begin():
        set_egress_policy(session, workspace_id, "local_only")
    with sessions() as session:
        state = read_egress_policy(session, workspace_id)

    assert state.effective == "local_only"
    assert state.explicit == "local_only"
    assert state.source == SOURCE_WORKSPACE
    engine.dispose()


def test_clearing_the_workspace_setting_falls_back_to_deployment(tmp_path, monkeypatch):
    """清除工作区设置后，服务端之后再调整默认值应当继续对它生效。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    sessions, workspace_id, engine = _workspace(tmp_path)

    with sessions() as session, session.begin():
        set_egress_policy(session, workspace_id, "local_only")
    with sessions() as session, session.begin():
        state = set_egress_policy(session, workspace_id, None)

    assert state.explicit is None
    assert state.effective == "media_external_allowed"
    assert state.source == SOURCE_DEPLOYMENT

    # 服务端把默认值改回最严格档，跟随中的工作区应当立刻跟着收紧。
    monkeypatch.setenv(ENV_VAR, "local_only")
    with sessions() as session:
        assert read_egress_policy(session, workspace_id).effective == "local_only"
    engine.dispose()


def test_missing_deployment_default_fails_closed(tmp_path):
    """配置缺失必须落到 local_only——读不到配置绝不能等于放行。"""

    sessions, workspace_id, engine = _workspace(tmp_path)
    with sessions() as session:
        state = read_egress_policy(session, workspace_id)

    assert state.effective == "local_only"
    assert state.source == SOURCE_DEPLOYMENT
    engine.dispose()


def test_invalid_deployment_value_fails_closed(tmp_path, monkeypatch):
    """写错的值不能变成放行：解析失败一律回到 local_only。"""

    monkeypatch.setenv(ENV_VAR, "allow_everything")
    sessions, workspace_id, engine = _workspace(tmp_path)

    with sessions() as session:
        assert read_egress_policy(session, workspace_id).effective == "local_only"
    engine.dispose()


def test_selecting_a_model_does_not_pin_the_egress_policy(tmp_path, monkeypatch):
    """选模型会创建策略行，但那不代表用户对出境策略做过选择。

    这是事故的第二半：行被创建时若写死默认值，「未选择」就被固化成了
    「选了 local_only」，之后部署默认再怎么调都盖不动。
    """

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    sessions, workspace_id, engine = _workspace(tmp_path)

    with sessions() as session, session.begin():
        set_models(
            session,
            workspace_id,
            chat_model="glm-4-flash-250414",
            vision_model="glm-4v-flash",
        )
    with sessions() as session:
        state = read_egress_policy(session, workspace_id)

    assert state.explicit is None, "选模型不应写入出境策略"
    assert state.effective == "media_external_allowed"
    engine.dispose()


def test_denied_message_says_where_to_change_it(tmp_path):
    """拦截信息必须可操作：只说「不允许」，用户不知道去哪改。"""

    sessions, workspace_id, engine = _workspace(tmp_path)
    with sessions() as session, session.begin():
        set_egress_policy(session, workspace_id, "local_only")

    with sessions() as session:
        from packages.model_gateway.egress import guard_external_call

        with pytest.raises(EgressDenied) as excinfo:
            guard_external_call(
                "media",
                policy=read_egress_policy(session, workspace_id).effective,
                provider="zhipu-glm",
                detail="课堂影像观察",
            )

    message = str(excinfo.value)
    assert "数据出境策略" in message
    assert ENV_VAR in message
    engine.dispose()


# --------------------------------------------------------------------------- 老库


def _legacy_database(tmp_path):
    """造一个「旧结构」库：egress_policy 是 NOT NULL DEFAULT 'local_only'。"""

    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'legacy-policy.db').as_posix()}")
    Base.metadata.create_all(engine)
    workspace_id = uuid4()
    sessions = make_session_factory(engine)
    with sessions() as session, session.begin():
        user = User(id=uuid4(), email="legacy@w.example.test", password_hash="x")
        session.add(user)
        session.flush()
        session.add(Workspace(id=workspace_id, name="旧工作区", owner_id=user.id))

    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        # 回退成旧结构：SQLite 改不了列约束，只能重建。
        connection.exec_driver_sql("DROP TABLE workspace_policies")
        connection.exec_driver_sql(
            """
            CREATE TABLE workspace_policies (
                workspace_id CHAR(32) NOT NULL,
                egress_policy VARCHAR(32) DEFAULT 'local_only' NOT NULL,
                chat_model VARCHAR(64),
                vision_model VARCHAR(64),
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                PRIMARY KEY (workspace_id)
            )
            """
        )
        connection.exec_driver_sql(
            "INSERT INTO workspace_policies (workspace_id, egress_policy) "
            "VALUES (?, 'local_only')",
            (workspace_id.hex,),
        )
    return engine, workspace_id


def test_legacy_defaulted_policy_row_is_reset_and_made_nullable(tmp_path, monkeypatch):
    """老库里那个与默认值不可区分的 local_only 必须被复位成「未设置」。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    engine, workspace_id = _legacy_database(tmp_path)

    _bootstrap_schema(engine)

    columns = {c["name"]: c for c in sa.inspect(engine).get_columns("workspace_policies")}
    assert columns["egress_policy"]["nullable"] is True
    with engine.begin() as connection:
        stored = connection.exec_driver_sql(
            "SELECT egress_policy FROM workspace_policies WHERE workspace_id = ?",
            (workspace_id.hex,),
        ).scalar_one()
    assert stored is None
    engine.dispose()


def test_legacy_reset_happens_only_once(tmp_path, monkeypatch):
    """复位只能做一次：否则每次重启都会抹掉用户新语义下真的选的「仅本地」。"""

    monkeypatch.setenv(ENV_VAR, "media_external_allowed")
    engine, workspace_id = _legacy_database(tmp_path)
    _bootstrap_schema(engine)

    sessions = make_session_factory(engine)
    with sessions() as session, session.begin():
        set_egress_policy(session, workspace_id, "local_only")

    # 再启动一次：标记已存在，不能把这个明确的用户选择也一起清掉。
    _bootstrap_schema(engine)

    with sessions() as session:
        state = read_egress_policy(session, workspace_id)
    assert state.explicit == "local_only"
    assert state.effective == "local_only"
    assert state.source == SOURCE_WORKSPACE
    engine.dispose()
