"""阶段 13.5 回归：工作区策略必须**真的影响行为**。

早期实现里 `PUT /api/v1/workspace/policy` 能把策略写进数据库，
但没有任何模型调用点去读它——策略改了等于没改。本文件锁住这一点。
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from apps.worker.runtime import RuntimeWorker
from packages.model_gateway import EgressDenied
from packages.model_gateway.egress import ENV_VAR
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import User, Workspace
from packages.persistence.policies import set_egress_policy


@pytest.fixture(autouse=True)
def _no_deployment_default(monkeypatch):
    """本文件断言的是「工作区没配置」的行为，因此必须清掉部署默认。

    出境策略是分层的（工作区显式配置 > 部署默认 > local_only）。宿主机若设了
    ``EVIDENCECLASS_EGRESS_POLICY``，不隔离就会让这里的断言依赖运行环境。
    """

    monkeypatch.delenv(ENV_VAR, raising=False)


class _ExternalVisionStub:
    """冒充外部视觉 Provider：provider 不在本机白名单里。"""

    provider = "openai-compatible"


class _LocalVisionStub:
    """本机进程内的模型。"""

    provider = "local-qwen-temporary"


def _worker_env(tmp_path):
    url = f"sqlite:///{(tmp_path / 'egress-worker.db').as_posix()}"
    engine = create_db_engine(url)
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    workspace_id = uuid4()
    with sessions() as session, session.begin():
        user = User(id=uuid4(), email="egress@w.example.test", password_hash="x")
        session.add(user)
        session.flush()
        session.add(Workspace(id=workspace_id, name="W", owner_id=user.id))
    return sessions, workspace_id, engine


def test_external_vision_is_blocked_by_default_workspace_policy(tmp_path):
    """工作区没有配置策略时按 local_only 处理，外部视觉模型必须被拦住。"""

    sessions, workspace_id, engine = _worker_env(tmp_path)
    worker = RuntimeWorker(sessions, None, vision_model=_ExternalVisionStub())

    with pytest.raises(EgressDenied) as excinfo:
        worker._assert_egress_allowed(workspace_id=workspace_id, detail="测试")
    assert excinfo.value.policy == "local_only"
    engine.dispose()


def test_workspace_policy_change_actually_takes_effect(tmp_path):
    """改成 media_external_allowed 后同一调用应当放行——证明确实读了工作区配置。"""

    sessions, workspace_id, engine = _worker_env(tmp_path)
    worker = RuntimeWorker(sessions, None, vision_model=_ExternalVisionStub())

    with sessions() as session, session.begin():
        set_egress_policy(session, workspace_id, "media_external_allowed")

    worker._assert_egress_allowed(workspace_id=workspace_id, detail="测试")
    engine.dispose()


def test_text_only_policy_still_blocks_vision(tmp_path):
    """允许文本外发不等于允许把课堂影像外发。"""

    sessions, workspace_id, engine = _worker_env(tmp_path)
    worker = RuntimeWorker(sessions, None, vision_model=_ExternalVisionStub())

    with sessions() as session, session.begin():
        set_egress_policy(session, workspace_id, "text_external_allowed")

    with pytest.raises(EgressDenied):
        worker._assert_egress_allowed(workspace_id=workspace_id, detail="测试")
    engine.dispose()


def test_local_vision_never_needs_egress_permission(tmp_path):
    """本地模型不出境，即使策略是 local_only 也照常工作。"""

    sessions, workspace_id, engine = _worker_env(tmp_path)
    worker = RuntimeWorker(sessions, None, vision_model=_LocalVisionStub())

    with sessions() as session, session.begin():
        set_egress_policy(session, workspace_id, "local_only")

    worker._assert_egress_allowed(workspace_id=workspace_id, detail="测试")
    engine.dispose()


def test_unknown_provider_is_treated_as_external(tmp_path):
    """没登记 provider 的适配器按外部处理（fail closed），不能默默放行。"""

    class _AnonymousVision:
        pass  # 连 provider 属性都没有

    sessions, workspace_id, engine = _worker_env(tmp_path)
    worker = RuntimeWorker(sessions, None, vision_model=_AnonymousVision())

    with pytest.raises(EgressDenied):
        worker._assert_egress_allowed(workspace_id=workspace_id, detail="测试")
    engine.dispose()
