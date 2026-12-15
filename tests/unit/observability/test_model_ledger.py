"""模型调用台账的契约。

这些用例固定住三条容易被「优化掉」的性质：

1. 没有记录 ≠ 没有调用。前者是 ``recorded=False``，后者是 ``total_calls=0``。
2. 成本部分已知时不能给一个总额，只能如实给出「几次是已知的」。
3. 记账失败不得让分析失败，但也不得谎报「记了几条」。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.observability.model_ledger import (
    InvocationRecord,
    summarize,
    try_write_invocations,
    write_invocations,
)
from packages.persistence.models import Base


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'ledger.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    engine.dispose()


def test_summarize_counts_success_and_failure(session_factory):
    job_id = uuid4()
    with session_factory() as session, session.begin():
        write_invocations(
            session,
            job_id=job_id,
            records=[
                InvocationRecord(
                    provider="zhipu-glm",
                    model="glm-4v-flash",
                    capability="vision",
                    latency_ms=1200,
                    input_tokens=900,
                    output_tokens=120,
                    cost=0.0,
                    cost_known=True,
                ),
                InvocationRecord(
                    provider="zhipu-glm",
                    model="glm-4v-flash",
                    capability="vision",
                    status="FAILED",
                    error_code="SchemaParseError",
                    latency_ms=800,
                ),
            ],
        )

    with session_factory() as session:
        summary = summarize(session, job_id)

    assert summary["recorded"] is True
    assert summary["total_calls"] == 2
    assert summary["failed_calls"] == 1
    entry = summary["entries"][0]
    assert entry["calls"] == 2
    assert entry["failed"] == 1
    assert entry["avg_latency_ms"] == pytest.approx(1000.0)


def test_partial_cost_is_reported_as_unknown(session_factory):
    """1 次已知 0 元 + 1 次价格未知，总额必须是 None，而不是 0。"""

    job_id = uuid4()
    with session_factory() as session, session.begin():
        write_invocations(
            session,
            job_id=job_id,
            records=[
                InvocationRecord(
                    provider="zhipu-glm",
                    model="glm-4-flash-250414",
                    capability="text",
                    cost=0.0,
                    cost_known=True,
                ),
                InvocationRecord(
                    provider="openai-compatible",
                    model="my-behaviour-model",
                    capability="text",
                    cost=None,
                    cost_known=False,
                ),
            ],
        )

    with session_factory() as session:
        summary = summarize(session, job_id)

    assert summary["total_calls"] == 2
    assert summary["cost"] is None
    assert summary["cost_known_calls"] == 1


def test_no_record_is_not_the_same_as_zero_calls(session_factory):
    with session_factory() as session:
        summary = summarize(session, uuid4())

    assert summary["recorded"] is False
    assert summary["total_calls"] == 0
    assert summary["entries"] == []
    # 没有记录时也不该给出「0 元」这种看起来确定的结论。
    assert summary["cost"] is None


def test_accounting_failure_does_not_raise(session_factory):
    """记账是诊断信息，不是分析的前置条件。"""

    def broken_factory():
        raise RuntimeError("database is locked")

    written = try_write_invocations(
        broken_factory,
        job_id=uuid4(),
        records=[InvocationRecord(provider="p", model="m")],
    )
    assert written == 0


def test_unknown_capability_falls_back_to_text(session_factory):
    """能力字段是封闭枚举：写进一个没登记的值会让分组统计凭空多一类。"""

    job_id = uuid4()
    with session_factory() as session, session.begin():
        write_invocations(
            session,
            job_id=job_id,
            records=[
                InvocationRecord(provider="p", model="m", capability="telepathy"),
            ],
        )

    with session_factory() as session:
        summary = summarize(session, job_id)

    assert summary["entries"][0]["capability"] == "text"
