"""评测页的数字必须与数据集清单和文件一致。

这一页曾经在组件里写死「感知 52 / 检索 40 / Agent 50」，而
`evals/datasets/manifest.v1.json` 写的是 142 / 40 / 50 —— 界面上的数字与它声称的
来源对不上，属于「页面自己编一个数」。这条用例保证接口始终以文件为准。
"""

from __future__ import annotations

import json
from pathlib import Path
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

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "evals" / "datasets" / "manifest.v1.json"


def _client(tmp_path):
    database = tmp_path / "eval.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(
            User(id=user_id, email="eval@example.test", password_hash=hash_password("pw-123456"))
        )
        session.flush()
        session.add(Workspace(id=workspace_id, name="Eval", owner_id=user_id))
        session.flush()
        session.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role="OWNER"))
    store = InMemoryObjectStore()
    worker = RuntimeWorker(sessions, ObjectStorageService(store, sessions))
    app = create_app(
        AppSettings(
            database_url=f"sqlite:///{database.as_posix()}",
            auth_secret="test-secret",
            worker_mode="manual",
            create_schema=False,
        ),
        session_factory=sessions,
        object_store=store,
        task_queue=InProcessTaskQueue(worker, auto_run=False),
    )
    return TestClient(app), engine


def _headers(client) -> dict[str, str]:
    token = client.post(
        "/api/v1/auth/login",
        json={"email": "eval@example.test", "password": "pw-123456"},
    ).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_summary_reports_file_counts_not_declared_wishes(tmp_path):
    client, engine = _client(tmp_path)
    body = client.get("/api/v1/evaluation/summary", headers=_headers(client)).json()

    assert body["available"] is True
    assert body["datasets"], "清单里至少有一个数据集"

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    declared = {item["name"]: int(item["records"]) for item in manifest["datasets"]}
    for dataset in body["datasets"]:
        path = ROOT / dataset["path"]
        expected = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
        assert dataset["actual_records"] == expected
        assert dataset["declared_records"] == declared[dataset["name"]]
        # 一致就为 True；不一致必须为 False，而不是「差不多就算通过」。
        assert dataset["verified"] is (expected == declared[dataset["name"]])

    assert body["all_verified"] is True, "清单与文件当前应一致；不一致请更新清单而不是改页面"
    assert body["runs_total"] == 0
    assert body["runs"] == []
    assert body["manifest"]["synthetic"] is True
    engine.dispose()


def test_summary_requires_authentication(tmp_path):
    client, engine = _client(tmp_path)
    assert client.get("/api/v1/evaluation/summary").status_code == 401
    engine.dispose()
