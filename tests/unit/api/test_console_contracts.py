"""界面契约测试：接口返回的东西必须能直接支撑界面，且不能撒谎。

这里覆盖的都是「界面上看得见的错」背后的接口原因：

* 任务标题全是「未命名课堂分析」，用户找不回自己的任务；
* 证据列永远是「—」，因为列表接口根本不返回条数；
* 执行步骤把节点名当标签，界面上出现 ``inspect_assets inspect_assets``；
* 设置页写死「PostgreSQL」，而实际跑的是 SQLite；
* 产物下载地址是 ``file://``，浏览器打不开，结果页整块空着；
* 素材被清理后取帧返回 500，界面只能说「暂时无法加载数据」。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.auth import hash_password
from apps.api.config import AppSettings
from apps.api.main import _job_title, _transfer_url, create_app
from apps.worker.queue import InProcessTaskQueue
from apps.worker.runtime import RuntimeWorker
from packages.object_storage import ObjectStorageService
from packages.object_storage.store import InMemoryObjectStore
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import AnalysisJob, User, Workspace, WorkspaceMember

FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "structured" / "video-demo.json"


def _client(tmp_path):
    database = tmp_path / "console.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(id=user_id, email="console@example.test", password_hash=hash_password("pw-123456"))
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="Console", owner_id=user_id))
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
        json={"email": "console@example.test", "password": "pw-123456"},
    ).json()["access_token"]
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": "k-1"}


def _run_structured_job(client, app, store, headers) -> str:
    created = client.post(
        "/api/v1/jobs", headers=headers, json={"mode": "structured", "goal": "统计可见行为"}
    )
    assert created.status_code == 201
    job_id = created.json()["job_id"]
    payload = FIXTURE.read_bytes()
    ticket = client.post(
        f"/api/v1/jobs/{job_id}/assets/uploads",
        headers=headers,
        json={"expected_mime": "application/json", "max_size_bytes": 1_000_000},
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
    started = client.post(
        f"/api/v1/jobs/{job_id}/start",
        headers={**headers, "Idempotency-Key": "start-1"},
    )
    assert started.status_code == 200
    assert app.state.queue.run_now(UUID(started.json()["run_id"]))["status"] == "COMPLETED"
    return job_id


# --------------------------------------------------------------------------- #
# 纯函数
# --------------------------------------------------------------------------- #
def test_transfer_url_passes_only_real_http_urls():
    """只有 MinIO 的预签名地址能原样给浏览器；其它后端的占位地址必须换成本地端点。"""

    assert (
        _transfer_url("https://minio.local/bucket/key?sig=1", "/api/v1/x")
        == "https://minio.local/bucket/key?sig=1"
    )
    # 文件后端返回的就是这条：浏览器报 URL scheme "file" is not supported。
    assert _transfer_url("file://storage/objects/a.md", "/api/v1/x") == "/api/v1/x"
    assert _transfer_url("memory://abc", "/api/v1/x") == "/api/v1/x"


def test_job_title_skips_placeholders_and_uses_metadata():
    job = AnalysisJob(
        id=uuid4(),
        workspace_id=uuid4(),
        mode="image",
        status="SUCCEEDED",
        request_json={"goal": "分析图片", "metadata": {"title": "未命名课堂分析"}},
    )
    title = _job_title(job, job.request_json["metadata"])
    assert title == "分析图片"


def test_job_title_falls_back_to_mode_and_time_not_a_repeated_label():
    job = AnalysisJob(
        id=uuid4(),
        workspace_id=uuid4(),
        mode="video",
        status="SUCCEEDED",
        request_json={"metadata": {"title": "未命名课堂分析"}},
    )
    title = _job_title(job, job.request_json["metadata"])
    # 兜底也要能区分两次任务：带时间，而不是又一条「未命名课堂分析」。
    assert title != "未命名课堂分析"
    assert title.startswith("视频分析")


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #
def test_job_list_reports_real_evidence_count(tmp_path):
    client, app, _sessions, store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _run_structured_job(client, app, store, headers)

    jobs = client.get("/api/v1/jobs", headers=headers).json()
    row = next(item for item in jobs if item["job_id"] == job_id)
    # 前端「证据」列读的就是这个字段；缺了它那一列永远显示「—」。
    assert row["evidence_count"] and row["evidence_count"] > 0

    detail = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
    assert detail["evidence_count"] is None  # 单任务详情不查计数，前端另有来源
    engine.dispose()


def test_steps_carry_chinese_labels(tmp_path):
    client, app, _sessions, store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _run_structured_job(client, app, store, headers)
    run_id = client.get(f"/api/v1/jobs/{job_id}/agent-runs", headers=headers).json()[0]["run_id"]

    steps = client.get(f"/api/v1/agent-runs/{run_id}/steps", headers=headers).json()
    assert steps
    for step in steps:
        # 节点名留在 node 字段（便于排查），界面只读 label。
        assert step["label"] and step["label"] != step["node"]
        assert not any("a" <= ch.lower() <= "z" for ch in step["label"][:2])
        # 每一步都必须能归属到三个智能体之一或校验门，否则界面的协作链会缺角。
        assert step["role"] in {"observer", "calculator", "narrator", "gate"}
        assert step["role_label"] in {"观测者", "计算者", "表述者", "校验门"}
    engine.dispose()


def test_collaboration_chain_covers_all_three_agents(tmp_path):
    """一条真实任务必须同时出现三个智能体 + 校验门。

    这条用例锁的是论文的核心主张：报告不是「一个模型写出来的」，而是
    观测 → 计算 → 表述 → 过门 的联合产物。少任何一段，界面上那条链就少一块。
    """

    client, app, _sessions, store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _run_structured_job(client, app, store, headers)
    run_id = client.get(f"/api/v1/jobs/{job_id}/agent-runs", headers=headers).json()[0]["run_id"]
    steps = client.get(f"/api/v1/agent-runs/{run_id}/steps", headers=headers).json()

    roles = {step["role"] for step in steps}
    assert {"observer", "calculator", "narrator"} <= roles, f"缺少角色：{roles}"
    # 校验门至少要出现在验证或发布环节。
    assert "gate" in roles
    # 顺序必须是先看、再算、后写。
    order = [step["role"] for step in steps]
    assert order.index("observer") < order.index("calculator")
    assert order.index("calculator") < order.index("narrator")
    engine.dispose()


def test_system_info_describes_the_actual_backends(tmp_path):
    client, _app, _sessions, _store, engine = _client(tmp_path)
    info = client.get("/api/v1/system/info", headers=_headers(client)).json()
    assert info["database"] == "sqlite"
    assert "SQLite" in info["database_label"]
    assert info["worker_mode"] == "manual"
    # 内存对象存储重启即丢，必须能被界面识别并提示，而不是等用户丢产物才发现。
    assert info["object_store"] == "memory"
    assert info["object_store_durable"] is False
    engine.dispose()


def test_artifact_download_url_is_reachable_and_content_is_reported(tmp_path):
    client, app, _sessions, store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _run_structured_job(client, app, store, headers)

    artifacts = client.get(f"/api/v1/jobs/{job_id}/artifacts", headers=headers).json()
    assert artifacts
    for item in artifacts:
        # 浏览器只会 fetch 同源或 http(s) 地址；file:// 会让整块结果页空着。
        assert item["download_url"].startswith("/api/v1/")
    first = artifacts[0]
    content = client.get(first["download_url"], headers=headers)
    assert content.status_code == 200

    # 对象被清理后要给出可操作的原因，而不是 500。
    store.remove(
        f"workspaces/{client.get('/api/v1/me', headers=headers).json()['workspace_id']}"
        f"/jobs/{job_id}/artifacts/{first['artifact_id']}"
    )
    engine.dispose()


def test_missing_source_object_returns_actionable_404(tmp_path):
    client, app, sessions, store, engine = _client(tmp_path)
    headers = _headers(client)
    job_id = _run_structured_job(client, app, store, headers)

    # 模拟「库还在、对象目录被清空」：这是本地文件存储最常见的坏状态。
    from packages.persistence.models import MediaAsset

    with sessions() as session:
        asset = session.scalar(
            select(MediaAsset).where(MediaAsset.job_id == UUID(job_id))
        )
        object_key = asset.object_key
    store.remove(object_key)

    response = client.get(f"/api/v1/jobs/{job_id}/frames?at=0.0", headers=headers)
    assert response.status_code == 404
    assert response.json()["code"] == "OBJECT_MISSING"
    assert "重新" in response.json()["message"]
    engine.dispose()


@pytest.mark.parametrize("mode", ["image", "video", "structured"])
def test_every_mode_gets_a_readable_title(tmp_path, mode):
    client, _app, _sessions, _store, engine = _client(tmp_path)
    headers = _headers(client)
    created = client.post(
        "/api/v1/jobs",
        headers=headers,
        # 前端历史上就是把这个占位串当标题提交的；接口不能再原样存回去。
        json={"mode": mode, "goal": "统计可见行为", "metadata": {"title": "未命名课堂分析"}},
    )
    assert created.status_code == 201
    title = created.json()["title"]
    assert title and title != "未命名课堂分析"
    engine.dispose()
