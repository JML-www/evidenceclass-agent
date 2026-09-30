"""阶段 13.2 验收：文件安全测试矩阵。

对应教程要求的五类测试：路径穿越、伪文件、超大文件、HTML 注入、越权下载。
其中越权下载在 tests/unit/object_storage/test_object_storage.py 已有一条，
这里补上上传侧与 API 侧的角度。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from packages.evidence_engine.renderers import render_html
from packages.object_storage import (
    InMemoryObjectStore,
    ObjectStorageService,
    StorageValidationError,
)
from packages.object_storage.service import StorageResourceNotFound
from packages.object_storage.store import validate_object_key
from packages.persistence import Base, create_db_engine, make_session_factory
from packages.persistence.models import AnalysisJob, MediaAsset, User, Workspace

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-pixels"


def _setup(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'filesafety.db').as_posix()}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    user_id, workspace_a, workspace_b, job_a = uuid4(), uuid4(), uuid4(), uuid4()
    with sessions() as session, session.begin():
        session.add(User(id=user_id, email="safety@example.test", password_hash="test-only"))
        session.flush()
        session.add_all(
            [
                Workspace(id=workspace_a, name="A", owner_id=user_id),
                Workspace(id=workspace_b, name="B", owner_id=user_id),
            ]
        )
        session.flush()
        session.add(
            AnalysisJob(id=job_a, workspace_id=workspace_a, mode="image", status="CREATED")
        )
    store = InMemoryObjectStore()
    service = ObjectStorageService(store, sessions)
    return engine, sessions, store, service, workspace_a, workspace_b, job_a


def _publish(store, ticket, data: bytes, mime: str = "image/png"):
    store.put(ticket.object_key, data, mime)


# ------------------------------------------------------------------ 1. 路径穿越


@pytest.mark.parametrize(
    "key",
    [
        "../secrets.env",
        "workspaces/../../etc/passwd",
        "..",
        "workspaces/./job/media",
        "/absolute/path",
        "C:/windows/system32/config",
        "workspaces//double",
        "",
        "   ",
    ],
)
def test_object_key_rejects_traversal_shapes(key):
    """会逃出命名空间的对象键必须在写入前被拒。"""

    with pytest.raises(ValueError):
        validate_object_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "temporary/11111111-1111-1111-1111-111111111111/uploads/abc",
        "workspaces/22222222-2222-2222-2222-222222222222/jobs/x/media/y",
        "plain-key",
    ],
)
def test_object_key_accepts_service_generated_keys(key):
    """服务端自己生成的键形态必须照常可用。"""

    assert validate_object_key(key) == key


def test_store_refuses_traversal_key_even_when_called_directly():
    """即便绕过服务层直接写存储，恶意键也会被拒——纵深防御的意义就在这里。"""

    store = InMemoryObjectStore()
    with pytest.raises(ValueError):
        store.put("../escape.png", b"x", "image/png")
    store.put("safe/a.png", b"x", "image/png")
    with pytest.raises(ValueError):
        store.copy("safe/a.png", "../../escape.png")


# ------------------------------------------------------------------ 2. 伪文件


def test_declared_png_with_non_png_bytes_is_rejected(tmp_path):
    engine, sessions, store, service, workspace_a, _workspace_b, job_a = _setup(tmp_path)
    ticket = service.issue_upload(
        workspace_id=workspace_a, job_id=job_a, expected_mime="image/png", max_size_bytes=4096
    )
    payload = b"MZ\x90\x00 this is an executable, not a PNG"
    _publish(store, ticket, payload)
    with pytest.raises(StorageValidationError, match="declared MIME"):
        service.complete_upload(
            ticket,
            expected_size_bytes=len(payload),
            expected_sha256=hashlib.sha256(payload).hexdigest(),
        )
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(MediaAsset)) == 0
    engine.dispose()


def test_declared_jpeg_with_png_bytes_is_rejected(tmp_path):
    """图片之间也不能互相冒充：扩展名/声明都不可信，只有字节算数。"""

    engine, _sessions, store, service, workspace_a, _workspace_b, job_a = _setup(tmp_path)
    ticket = service.issue_upload(
        workspace_id=workspace_a, job_id=job_a, expected_mime="image/jpeg", max_size_bytes=4096
    )
    _publish(store, ticket, PNG, "image/jpeg")
    with pytest.raises(StorageValidationError):
        service.complete_upload(
            ticket,
            expected_size_bytes=len(PNG),
            expected_sha256=hashlib.sha256(PNG).hexdigest(),
        )
    engine.dispose()


def test_mime_outside_allowlist_cannot_even_start_an_upload(tmp_path):
    engine, _sessions, _store, service, workspace_a, _workspace_b, job_a = _setup(tmp_path)
    with pytest.raises(StorageValidationError, match="not allowed"):
        service.issue_upload(
            workspace_id=workspace_a,
            job_id=job_a,
            expected_mime="application/x-msdownload",
            max_size_bytes=4096,
        )
    engine.dispose()


# ------------------------------------------------------------------ 3. 超大文件


def test_upload_exceeding_size_limit_is_rejected(tmp_path):
    engine, sessions, store, service, workspace_a, _workspace_b, job_a = _setup(tmp_path)
    ticket = service.issue_upload(
        workspace_id=workspace_a, job_id=job_a, expected_mime="image/png", max_size_bytes=1024
    )
    oversized = PNG + b"\x00" * 4096
    _publish(store, ticket, oversized)
    with pytest.raises(StorageValidationError, match="exceeds"):
        service.complete_upload(
            ticket,
            expected_size_bytes=len(oversized),
            expected_sha256=hashlib.sha256(oversized).hexdigest(),
        )
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(MediaAsset)) == 0
    engine.dispose()


# ------------------------------------------------------------------ 4. 完整性


def test_sha256_mismatch_is_rejected(tmp_path):
    """字节被替换时，哈希对不上——不能只信客户端报的大小。"""

    engine, _sessions, store, service, workspace_a, _workspace_b, job_a = _setup(tmp_path)
    ticket = service.issue_upload(
        workspace_id=workspace_a, job_id=job_a, expected_mime="image/png", max_size_bytes=4096
    )
    _publish(store, ticket, PNG)
    with pytest.raises(StorageValidationError, match="SHA-256"):
        service.complete_upload(
            ticket,
            expected_size_bytes=len(PNG),
            expected_sha256=hashlib.sha256(b"something else").hexdigest(),
        )
    engine.dispose()


def test_expired_ticket_is_rejected(tmp_path):
    engine, _sessions, store, service, workspace_a, _workspace_b, job_a = _setup(tmp_path)
    ticket = service.issue_upload(
        workspace_id=workspace_a,
        job_id=job_a,
        expected_mime="image/png",
        max_size_bytes=4096,
        expires=timedelta(seconds=-1),
    )
    _publish(store, ticket, PNG)
    with pytest.raises(StorageValidationError, match="expired"):
        service.complete_upload(
            ticket,
            expected_size_bytes=len(PNG),
            expected_sha256=hashlib.sha256(PNG).hexdigest(),
        )
    assert ticket.expires_at < datetime.now(timezone.utc) + timedelta(seconds=1)
    engine.dispose()


# ------------------------------------------------------------------ 5. 越权


def test_cannot_issue_upload_for_job_in_another_workspace(tmp_path):
    """拿 B 的 workspace 去给 A 的任务开上传票据，必须失败。"""

    engine, _sessions, _store, service, _workspace_a, workspace_b, job_a = _setup(tmp_path)
    with pytest.raises((StorageResourceNotFound, StorageValidationError)):
        service.issue_upload(
            workspace_id=workspace_b,
            job_id=job_a,
            expected_mime="image/png",
            max_size_bytes=4096,
        )
    engine.dispose()


def test_download_url_is_scoped_to_its_workspace(tmp_path):
    """换一个 workspace 就取不到签名 URL，拿不到别人的媒体。"""

    engine, _sessions, store, service, workspace_a, workspace_b, job_a = _setup(tmp_path)
    ticket = service.issue_upload(
        workspace_id=workspace_a, job_id=job_a, expected_mime="image/png", max_size_bytes=4096
    )
    _publish(store, ticket, PNG)
    asset = service.complete_upload(
        ticket,
        expected_size_bytes=len(PNG),
        expected_sha256=hashlib.sha256(PNG).hexdigest(),
    )

    url = service.download_url(workspace_id=workspace_a, asset_id=asset.id)
    assert str(asset.id) in url
    with pytest.raises(StorageResourceNotFound):
        service.download_url(workspace_id=workspace_b, asset_id=asset.id)
    engine.dispose()


# ------------------------------------------------------------------ HTML 注入


def test_html_renderer_escapes_every_user_controlled_field():
    """报告里的用户文本（证据、建议、任务名）都来自不可信输入，必须转义。"""

    payload = '<script>alert("xss")</script>'
    result = {
        "analysisMode": payload,
        "taskId": payload,
        "summary": {"metrics": {payload: payload}},
        "evidence": [{"evidence_id": payload, "source_ref": payload, "fact": payload}],
        "actions": [
            {
                "actionId": payload,
                "metricKey": payload,
                "currentValue": payload,
                "suggestion": payload,
                "retest": payload,
            }
        ],
    }

    html = render_html(result)

    assert "<script>" not in html, "未转义的 script 标签会直接执行"
    assert "&lt;script&gt;" in html
    assert html.count("&lt;script&gt;") >= 8, "每个用户可控字段都应被转义"


def test_html_renderer_escapes_attribute_breaking_payloads():
    payload = '"><img src=x onerror=alert(1)>'
    result = {
        "analysisMode": "image",
        "taskId": payload,
        "summary": {"metrics": {"focus": 80}},
        "evidence": [{"evidence_id": "EV-1", "source_ref": payload, "fact": payload}],
        "actions": [],
    }

    html = render_html(result)

    assert "<img src=x" not in html
    assert "&quot;&gt;&lt;img" in html or "&lt;img" in html
