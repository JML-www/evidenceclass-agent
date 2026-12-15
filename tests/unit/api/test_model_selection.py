"""模型选择接口的行为契约。

这个接口把「用哪个模型」从环境变量搬到了工作区设置里。它出错的方式有两种，
都很安静：一是**写进去了但没生效**（改了策略/模型，跑任务时用的还是旧的）；
二是**不该写的人能写**（普通成员改掉了整个工作区的模型）。两类都在这里钉住。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import create_app
from apps.worker.queue import InProcessTaskQueue
from packages.object_storage.store import InMemoryObjectStore
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import User, Workspace, WorkspaceMember
from packages.persistence.policies import resolve_models


@pytest.fixture(autouse=True)
def _isolate_adapter_cache():
    """每个用例前后清空适配器缓存。

    缓存是按 ``(provider, model, capability)`` 分桶的模块级状态；不清空的话，
    上一个用例里「没有 API Key」构建出的行为会漏到下一个用例。
    """

    from apps.worker.runtime_bootstrap import clear_adapter_cache

    clear_adapter_cache()
    yield
    clear_adapter_cache()


def _build(tmp_path, *, role: str = "OWNER"):
    database = tmp_path / "models.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(
                id=user_id,
                email="models@example.test",
                password_hash=hash_password("correct horse"),
            )
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="Models", owner_id=user_id))
        session.flush()
        session.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=role))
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
        json={"email": "models@example.test", "password": "correct horse"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    return client, sessions, workspace_id, headers, engine


def test_catalog_lists_free_text_and_vision_models_with_current_selection(tmp_path):
    """目录接口必须一次给全：可选模型 + 当前选择 + 能不能真的调。"""

    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)
    body = client.get("/api/v1/models", headers=headers).json()
    engine.dispose()

    text_ids = {item["id"] for item in body["text_models"]}
    vision_ids = {item["id"] for item in body["vision_models"]}

    assert {"glm-4-flash-250414", "glm-4.7-flash"} <= text_ids
    assert {"glm-4v-flash", "glm-4.6v-flash"} <= vision_ids
    # 实测不可用的模型不该出现在选择器里。
    assert "glm-4.5-flash" not in text_ids
    # 纯文本模型绝不能出现在视觉候选里。
    assert "glm-4.7-flash" not in vision_ids

    # 只能用免费模型：接口暴露的每一条都必须是免费的。
    for item in body["text_models"] + body["vision_models"]:
        assert item["free"] is True, f"{item['id']} 不是免费模型，不该出现在界面里"

    # 未选择时回落到默认，且明确区分「已选」与「跟随默认」。
    assert body["selected_chat_model"] is None
    assert body["selected_vision_model"] is None
    assert body["chat_model"] == "glm-4-flash-250414"
    assert body["vision_model"] == "glm-4v-flash"

    # 必须带上运行环境，否则用户选完云端模型才会发现没有 Key。
    assert "glm_api_key_configured" in body
    assert body["egress_policy"] == "local_only"


def test_paid_model_cannot_be_selected_even_if_asked_for_explicitly(tmp_path):
    """「只能用免费」是产品约束，接口层面也要挡住付费模型。"""

    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)
    response = client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": "glm-4.7", "vision_model": None},
    )
    engine.dispose()

    assert response.status_code == 422
    assert response.json()["code"] == "MODEL_NOT_SELECTABLE"


def test_selection_is_persisted_and_read_back(tmp_path):
    """写进去必须真的落库，并且能被读回。"""

    client, sessions, workspace_id, headers, engine = _build(tmp_path)

    response = client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": "glm-4-flash-250414", "vision_model": "glm-4.6v-flash"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["chat_model"] == "glm-4-flash-250414"
    assert body["selected_chat_model"] == "glm-4-flash-250414"

    with sessions() as session:
        assert resolve_models(session, workspace_id) == ("glm-4-flash-250414", "glm-4.6v-flash")

    # 再读一次接口，确认不是只在响应里回显。
    again = client.get("/api/v1/models", headers=headers).json()
    engine.dispose()
    assert again["chat_model"] == "glm-4-flash-250414"
    assert again["vision_model"] == "glm-4.6v-flash"


def test_null_selection_goes_back_to_following_the_default(tmp_path):
    """传 null 表示「改回跟随默认」，而不是「保持原值」。

    NULL 与「选了一个具体模型」必须能区分，否则界面无法如实显示当前是
    「跟随默认」还是「已固定为 X」。
    """

    client, sessions, workspace_id, headers, engine = _build(tmp_path)
    client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": "glm-4-flash-250414", "vision_model": "glm-4.6v-flash"},
    )
    response = client.put(
        "/api/v1/models", headers=headers, json={"chat_model": None, "vision_model": None}
    )
    engine.dispose()

    assert response.status_code == 200
    body = response.json()
    assert body["selected_chat_model"] is None
    assert body["selected_vision_model"] is None
    # 生效值回到默认。
    assert body["chat_model"] == "glm-4-flash-250414"
    assert body["vision_model"] == "glm-4v-flash"


def test_selecting_a_text_model_as_the_vision_model_is_rejected_with_422(tmp_path):
    """能力写错必须当场 422，并说清该选什么。

    如果放过去，错误会推迟到跑任务时才由 Provider 抛出，排查成本高得多。
    """

    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)
    response = client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": "glm-4.7-flash", "vision_model": "glm-4.7-flash"},
    )
    engine.dispose()

    assert response.status_code == 422
    # 错误响应是扁平结构：code / message / retryable / request_id / details。
    body = response.json()
    assert body["code"] == "MODEL_NOT_SELECTABLE"
    assert "glm-4.6v-flash" in body["message"]


def test_unknown_model_id_is_rejected(tmp_path):
    """手写的模型 ID 要在本地被拦下，不能原样发给 Provider。"""

    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)
    response = client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": "glm-99-turbo", "vision_model": None},
    )
    engine.dispose()

    assert response.status_code == 422
    assert "glm-99-turbo" in response.json()["message"]


def test_only_owner_can_change_the_model_selection(tmp_path):
    """普通成员不能改整个工作区用的模型——这属于工作区级配置。"""

    client, _sessions, _workspace_id, headers, engine = _build(tmp_path, role="VIEWER")
    response = client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": "glm-4-flash-250414", "vision_model": None},
    )
    engine.dispose()

    assert response.status_code == 403


def test_check_reports_egress_block_instead_of_a_fake_success(tmp_path, monkeypatch):
    """自检被出境策略拦住时，必须说「没执行」，不能报成功也不能报成模型坏了。

    报成「模型不可用」会让人去查 Key 和模型 ID，而真正要改的是出境策略。
    """

    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    monkeypatch.setenv("GLM_API_KEY", "test-only-key")
    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)

    response = client.post(
        "/api/v1/models/check",
        headers=headers,
        json={"model": "glm-4.7-flash", "capability": "text"},
    )
    engine.dispose()

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "出境策略" in body["detail"]
    assert "自检未执行" in body["detail"]


def test_check_without_api_key_explains_what_is_missing(tmp_path, monkeypatch):
    """没配 Key 时要说清缺什么、去哪里配，而不是丢一个类型名。"""

    for name in ("GLM_API_KEY", "ZHIPU_API_KEY", "ZHIPUAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)

    response = client.post(
        "/api/v1/models/check",
        headers=headers,
        json={"model": "glm-4.7-flash", "capability": "text"},
    )
    engine.dispose()

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    assert "API Key" in body["detail"]


def test_check_rejects_a_model_that_does_not_match_the_capability(tmp_path):
    """自检同样要过能力校验，不能拿纯文本模型去测视觉链路。"""

    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)
    response = client.post(
        "/api/v1/models/check",
        headers=headers,
        json={"model": "glm-4.7-flash", "capability": "vision"},
    )
    engine.dispose()

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "视觉" in response.json()["detail"]


def test_offline_model_can_be_selected_and_probed_without_any_key(tmp_path, monkeypatch):
    """选的必须是**视觉模型**：离线占位不联网，任何策略下都能跑通。

    这条同时证明了「不配 Key 也能把链路跑起来」这条退路是通的。
    """

    for name in ("GLM_API_KEY", "ZHIPU_API_KEY", "ZHIPUAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    client, _sessions, _workspace_id, headers, engine = _build(tmp_path)

    update = client.put(
        "/api/v1/models",
        headers=headers,
        json={"chat_model": "offline-deterministic", "vision_model": "offline-deterministic"},
    )
    assert update.status_code == 200

    response = client.post(
        "/api/v1/models/check",
        headers=headers,
        json={"model": "offline-deterministic", "capability": "vision"},
    )
    engine.dispose()

    body = response.json()
    assert body["ok"] is True, body["detail"]
    assert body["model"] == "offline-deterministic"


def test_connectivity_probe_image_is_actually_decodable():
    """自检用的图片必须是**能真正解码**的合法图片。

    这里出过一次真实的坑：自检图片原本是一个硬编码的 base64 常量，它的 PNG 魔数
    是对的，但 IDAT/CRC 是坏的。Provider 于是回「图片输入格式/解析错误」——看起来
    像 Provider 或适配器出了问题，实际是**我们自己的测试素材**坏了，而它能伪装成
    产品缺陷。因此改为用 Pillow 现场生成，并把「能解码」钉在测试里。
    """

    import base64
    import io

    from apps.worker.runtime_bootstrap import _probe_image_uri

    uri = _probe_image_uri()
    assert uri.startswith("data:image/png;base64,")
    raw = base64.b64decode(uri.split(",", 1)[1])

    # 只有魔数对了不算数——必须能整幅解码。
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    image = Image.open(io.BytesIO(raw))
    image.load()  # 坏数据流会在这一步抛错
    assert image.size == (64, 64)
    # 尺寸不能过小：部分视觉模型对小图会直接拒绝。
    assert min(image.size) >= 32
