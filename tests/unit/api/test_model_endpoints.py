"""自建模型端点：保存之后必须能真的被选中、被装配、被调用。

这组用例守的是「换基底模型不用改代码」这条承诺。它最容易在三个地方悄悄失效：

1. 端点存进去了，但下拉里没有它（目录没把行展开成条目）；
2. 下拉里有它，但一选就被判成「目录中没有这个模型」（校验没看自建条目）；
3. 密钥跟着目录一起返回给浏览器（本该只回 ``has_api_key``）。
"""

from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import create_app
from apps.worker.queue import InProcessTaskQueue
from apps.worker.runtime import RuntimeWorker
from packages.object_storage import ObjectStorageService
from packages.object_storage.store import InMemoryObjectStore
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import User, Workspace, WorkspaceMember


def _client(tmp_path):
    database = tmp_path / "endpoints.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(
                id=user_id,
                email="endpoint@example.test",
                password_hash=hash_password("pw-123456"),
            )
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="Endpoint", owner_id=user_id))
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
    return TestClient(app), sessions, engine


def _headers(client) -> dict[str, str]:
    token = client.post(
        "/api/v1/auth/login",
        json={"email": "endpoint@example.test", "password": "pw-123456"},
    ).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _create_endpoint(client, headers, **overrides):
    body = {
        "label": "本机 vLLM",
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key": "sk-local-secret",
        "text_model": "qwen2.5-7b-instruct",
        "vision_model": "qwen2.5-vl-7b",
    }
    body.update(overrides)
    return client.post("/api/v1/model-endpoints", headers=headers, json=body)


def test_create_endpoint_never_returns_the_key(tmp_path):
    client, _sessions, engine = _client(tmp_path)
    headers = _headers(client)

    created = _create_endpoint(client, headers)

    assert created.status_code == 201
    payload = created.json()
    assert payload["label"] == "本机 vLLM"
    assert payload["has_api_key"] is True
    # 密钥明文绝不能出现在响应里。
    assert "api_key" not in payload
    assert "sk-local-secret" not in created.text
    engine.dispose()


def test_endpoint_appears_in_catalog_and_is_selectable(tmp_path):
    """完整链路：保存 → 出现在目录 → 选中成功。少了任何一步都会让用户卡住。"""

    client, _sessions, engine = _client(tmp_path)
    headers = _headers(client)
    endpoint = _create_endpoint(client, headers).json()

    catalog = client.get("/api/v1/models", headers=headers).json()
    vision_ids = [item["id"] for item in catalog["vision_models"]]
    custom_id = f"custom:{endpoint['id']}:vision"
    assert custom_id in vision_ids

    entry = next(item for item in catalog["vision_models"] if item["id"] == custom_id)
    assert entry["endpoint_id"] == endpoint["id"]
    # 本机回环地址不算数据出境，否则 local_only 策略下它根本用不了。
    assert entry["external"] is False
    assert entry["provider"] == "openai-compatible-loopback"

    selected = client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": None, "vision_model": custom_id},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["selected_vision_model"] == custom_id
    engine.dispose()


def test_remote_endpoint_counts_as_external(tmp_path):
    """指向公网主机的自建端点必须被当作数据出境，否则隐私边界就没了。"""

    client, _sessions, engine = _client(tmp_path)
    headers = _headers(client)
    endpoint = _create_endpoint(
        client, headers, label="云端网关", base_url="https://gateway.example.com/v1"
    ).json()

    catalog = client.get("/api/v1/models", headers=headers).json()
    custom_id = f"custom:{endpoint['id']}:vision"
    entry = next(item for item in catalog["vision_models"] if item["id"] == custom_id)
    assert entry["external"] is True
    assert entry["provider"] == "openai-compatible"
    engine.dispose()


def test_endpoint_without_any_model_name_is_rejected(tmp_path):
    client, _sessions, engine = _client(tmp_path)
    headers = _headers(client)

    response = _create_endpoint(
        client, headers, text_model=None, vision_model=None
    )

    assert response.status_code == 422
    assert "至少填写一个模型名" in response.text
    engine.dispose()


def test_duplicate_label_is_rejected_with_actionable_message(tmp_path):
    client, _sessions, engine = _client(tmp_path)
    headers = _headers(client)
    assert _create_endpoint(client, headers).status_code == 201

    again = _create_endpoint(client, headers)

    assert again.status_code == 409
    assert "同名端点" in again.text
    engine.dispose()


def test_endpoint_in_use_cannot_be_deleted(tmp_path):
    """删除正在使用的端点，会让之后每一次分析在装配阶段失败。"""

    client, _sessions, engine = _client(tmp_path)
    headers = _headers(client)
    endpoint = _create_endpoint(client, headers).json()
    custom_id = f"custom:{endpoint['id']}:vision"
    client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": None, "vision_model": custom_id},
    )

    blocked = client.delete(f"/api/v1/model-endpoints/{endpoint['id']}", headers=headers)
    assert blocked.status_code == 409
    assert "正被选为当前模型" in blocked.text

    # 改回默认之后就允许删除。
    client.put(
        "/api/v1/models", headers=headers, json={"chat_model": None, "vision_model": None}
    )
    removed = client.delete(f"/api/v1/model-endpoints/{endpoint['id']}", headers=headers)
    assert removed.status_code == 204

    catalog = client.get("/api/v1/models", headers=headers).json()
    assert all(item["id"] != custom_id for item in catalog["vision_models"])
    engine.dispose()


def test_base_url_must_be_http(tmp_path):
    """服务端会主动向这个地址发请求，``file://`` 等于开了一个读本地文件的入口。"""

    client, _sessions, engine = _client(tmp_path)
    headers = _headers(client)

    response = _create_endpoint(client, headers, base_url="file:///etc/passwd")

    assert response.status_code == 422
    engine.dispose()
