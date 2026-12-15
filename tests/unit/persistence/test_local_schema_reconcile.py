"""回归测试：SQLite 老库的结构漂移必须在启动时被自动校正。

背景（2026-09-26 实际事故）：模型把 ``evidence_items.confidence`` 从 NOT NULL
改成可空后，``Base.metadata.create_all()`` **不会**修改已存在的表，老库仍是
NOT NULL。于是任务跑到发布证据那一步抛出::

    IntegrityError: NOT NULL constraint failed: evidence_items.confidence

用户看到的是「上传视频直接失败」，而错误信息完全指不到「库结构过期」这个原因。
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa

from packages.persistence.local_schema import reconcile_sqlite_schema
from packages.persistence.models import Base, EvidenceItem


def _legacy_database(tmp_path):
    """造一个「旧结构」库：confidence 仍是 NOT NULL 且默认 0，并塞一行数据。"""

    engine = sa.create_engine("sqlite:///%s" % (tmp_path / "legacy.db"))
    Base.metadata.create_all(engine)
    # 把表回退成旧结构（SQLite 不支持改约束，只能重建）。
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("DROP TABLE evidence_items")
        connection.exec_driver_sql(
            """
            CREATE TABLE evidence_items (
                job_id CHAR(32) NOT NULL,
                evidence_id VARCHAR(128) NOT NULL,
                source_ref VARCHAR(1024) NOT NULL,
                fact TEXT NOT NULL,
                limitations JSON NOT NULL,
                source_type VARCHAR(64) DEFAULT 'observation' NOT NULL,
                confidence FLOAT DEFAULT 0 NOT NULL,
                timestamp_start_sec FLOAT,
                timestamp_end_sec FLOAT,
                schema_version VARCHAR(64) DEFAULT 'contracts.v0.1' NOT NULL,
                id CHAR(32) NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                PRIMARY KEY (id)
            )
            """
        )
        connection.exec_driver_sql(
            "INSERT INTO evidence_items (job_id, evidence_id, source_ref, fact, limitations,"
            " source_type, confidence, schema_version, id)"
            " VALUES ('job-1', 'E-legacy', '1', '旧证据', '[]', 'video', 0, "
            "'contracts.v0.1', 'row-1')"
        )
    return engine


def test_legacy_not_null_confidence_is_reconciled(tmp_path):
    engine = _legacy_database(tmp_path)

    applied = reconcile_sqlite_schema(engine)

    assert applied, "应当报告至少一处结构校正"
    assert "confidence" in applied[0]
    columns = {c["name"]: c for c in sa.inspect(engine).get_columns("evidence_items")}
    assert columns["confidence"]["nullable"] is True


def test_reconcile_preserves_existing_rows(tmp_path):
    engine = _legacy_database(tmp_path)

    reconcile_sqlite_schema(engine)

    with engine.begin() as connection:
        rows = connection.exec_driver_sql(
            "SELECT evidence_id, fact, confidence FROM evidence_items"
        ).fetchall()
    assert len(rows) == 1, "重建表不能丢数据"
    assert rows[0][0] == "E-legacy"
    assert rows[0][1] == "旧证据"


def test_reconcile_is_idempotent(tmp_path):
    engine = _legacy_database(tmp_path)

    first = reconcile_sqlite_schema(engine)
    second = reconcile_sqlite_schema(engine)

    assert first, "第一次应当有校正"
    assert second == [], "结构已对齐后不应再重复重建"


def test_null_confidence_can_be_written_after_reconcile(tmp_path):
    """校正之后，写入 NULL 置信度必须成功——这正是视频任务失败的那一步。"""

    engine = _legacy_database(tmp_path)
    reconcile_sqlite_schema(engine)

    factory = sa.orm.sessionmaker(engine)
    with factory() as session, session.begin():
        session.add(
            EvidenceItem(
                job_id=uuid.uuid4(),
                evidence_id="E-new",
                source_ref="2",
                fact="新证据",
                limitations=[],
                source_type="video",
                confidence=None,
                timestamp_start_sec=4.0,
                timestamp_end_sec=None,
                schema_version="contracts.v0.1",
            )
        )
    with factory() as session:
        stored = session.scalar(
            sa.select(EvidenceItem).where(EvidenceItem.evidence_id == "E-new")
        )
        assert stored is not None
        assert stored.confidence is None


# —— 缺列自愈（2026-09-28 实际事故）——————————————————————————
#
# 现象：模型给 evidence_items 加了溯源字段后，老库没有这些列，任务跑到发布证据
# 那一步抛 ``OperationalError: table evidence_items has no column named timestamp_ms``。
# 界面把它显示成 ``OperationalError``，并提示「请检查媒体格式和大小，再重新运行」，
# 用户反复重传都无法成功——因为真正的原因是库结构过期。
#
# 关键点：这类漂移**没有**可空性变化，因此不会触发重建；必须单独用
# ``ALTER TABLE ADD COLUMN`` 补列，否则永远修不上。

#: 模型后来新增、老库缺失的溯源列。
_PROVENANCE_COLUMNS = (
    "timestamp_ms",
    "camera_id",
    "region_id",
    "label",
    "visible_person_count",
    "sampling_policy_version",
    "observation_policy_version",
    "model_revision",
    "content_hash",
)


def _database_missing_provenance(tmp_path):
    """建一个完整库，再把溯源列删掉，模拟「代码比库新」的状态。"""

    engine = sa.create_engine("sqlite:///%s" % (tmp_path / "stale.db"))
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        for column in _PROVENANCE_COLUMNS:
            connection.exec_driver_sql(
                f"ALTER TABLE evidence_items DROP COLUMN {column}"
            )
    return engine


def test_missing_columns_are_added(tmp_path):
    """老库缺列必须被自动补上，而不是等到任务运行时报错。"""

    engine = _database_missing_provenance(tmp_path)
    before = {c["name"] for c in sa.inspect(engine).get_columns("evidence_items")}
    assert set(_PROVENANCE_COLUMNS) - before, "前置条件：这些列应当缺失"

    applied = reconcile_sqlite_schema(engine)

    after = {c["name"] for c in sa.inspect(engine).get_columns("evidence_items")}
    assert not (set(_PROVENANCE_COLUMNS) - after), "缺列应当被补齐"
    assert any("timestamp_ms" in item for item in applied)


def test_missing_column_reconcile_is_idempotent(tmp_path):
    """补列之后再次启动不应重复补列，也不应触发重建。"""

    engine = _database_missing_provenance(tmp_path)

    first = reconcile_sqlite_schema(engine)
    second = reconcile_sqlite_schema(engine)

    assert first, "第一次应当有补列"
    assert second == [], "结构已对齐后不应再动表"


def test_evidence_with_provenance_can_be_written_after_reconcile(tmp_path):
    """端到端复现用户事故：自愈之后，带溯源字段的证据写入必须成功。

    修复前这一步抛 ``OperationalError``；这正是「上传视频直接失败」的真正原因。
    """

    engine = _database_missing_provenance(tmp_path)
    reconcile_sqlite_schema(engine)

    factory = sa.orm.sessionmaker(engine)
    with factory() as session, session.begin():
        session.add(
            EvidenceItem(
                job_id=uuid.uuid4(),
                evidence_id="E-heal",
                source_ref="frame-42",
                fact="讲台前有一位教师",
                limitations=[],
                source_type="video",
                confidence=None,
                timestamp_start_sec=1.5,
                timestamp_end_sec=None,
                schema_version="contracts.v0.1",
                timestamp_ms=1500,
                camera_id="cam-1",
                region_id="front",
                label="teacher_present",
                visible_person_count=1,
                sampling_policy_version="v1",
                observation_policy_version="obs-v1",
                model_revision="qwen3.5-0.8b",
                content_hash="a" * 64,
            )
        )
    with factory() as session:
        stored = session.scalar(
            sa.select(EvidenceItem).where(EvidenceItem.evidence_id == "E-heal")
        )
        assert stored is not None
        assert stored.timestamp_ms == 1500
        assert stored.camera_id == "cam-1"
        assert stored.content_hash == "a" * 64


def test_reconcile_preserves_rows_when_adding_columns(tmp_path):
    """补列不能丢数据。"""

    engine = _database_missing_provenance(tmp_path)
    # 用补列前的列集先写一行（此时溯源列还不存在）。
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO evidence_items"
            " (id, job_id, evidence_id, source_ref, fact, limitations, source_type,"
            "  schema_version, created_at, updated_at)"
            " VALUES ('row-1', 'job-1', 'E-legacy', '1', '旧证据', '[]', 'video',"
            "  'contracts.v0.1', '2026-01-01', '2026-01-01')"
        )

    reconcile_sqlite_schema(engine)

    with engine.begin() as connection:
        rows = connection.exec_driver_sql(
            "SELECT evidence_id, fact, timestamp_ms FROM evidence_items"
            " WHERE id = 'row-1'"
        ).fetchall()
    assert rows == [("E-legacy", "旧证据", None)], "补列不能丢数据，新列应为 NULL"


def test_generated_ddl_is_valid_for_string_server_defaults(tmp_path):
    """字符串 server_default 必须加引号，否则 ADD COLUMN 直接语法错误。

    模型里的 ``server_default="contracts.v0.1"`` 展开成 ``DEFAULT contracts.v0.1``
    会被 SQLite 当成列引用，报 ``near ".": syntax error``。带点的默认值尤其容易
    暴露这个错误，所以这条测试专门盯住它。
    """

    engine = _database_missing_provenance(tmp_path)
    with engine.begin() as connection:
        # schema_version 的 server_default 是带点的字符串值。
        connection.exec_driver_sql(
            "ALTER TABLE evidence_items DROP COLUMN schema_version"
        )

    applied = reconcile_sqlite_schema(engine)

    assert any("schema_version" in item for item in applied)
    with engine.begin() as connection:
        ddl = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'evidence_items'"
        ).fetchone()[0]
    assert "DEFAULT 'contracts.v0.1'" in ddl
