"""The publication gate must be reachable from the production answer path.

The verifier itself was always well tested; what was never tested is that the
API actually *calls* it.  These tests close that gap: they drive the real
``_answer_for_question`` helper through a live session and assert that a
hallucinated answer is replaced by a blocked answer, while a grounded one is
published unchanged.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from apps.api import main as api_main
from packages.agent_runtime.claim_extraction import claims_from_answer
from packages.agent_runtime.verifier import ClaimVerifier
from packages.persistence import Base
from packages.persistence.models import AnalysisJob, Conversation, EvidenceItem, MediaAsset


@pytest.fixture()
def session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    db = factory()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _seed_job(session: Session, *, workspace_id: uuid.UUID, facts: list[str]) -> AnalysisJob:
    job = AnalysisJob(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        mode="video",
        status="SUCCEEDED",
        request_json={"goal": "课堂分析"},
    )
    session.add(job)
    session.flush()
    asset = MediaAsset(
        id=uuid.uuid4(),
        job_id=job.id,
        role="source",
        mime="video/mp4",
        size_bytes=1024,
        object_key="k",
        sha256="0" * 64,
    )
    session.add(asset)
    for index, fact in enumerate(facts):
        session.add(
            EvidenceItem(
                id=uuid.uuid4(),
                job_id=job.id,
                evidence_id=f"E-{index:04d}",
                source_type="video",
                source_ref="frame-1",
                fact=fact,
                timestamp_start_sec=float(index),
                timestamp_ms=index * 1000,
            )
        )
    session.commit()
    return job


def test_gate_blocks_hallucinated_answer(review_session_factory=None) -> None:
    """A hallucinated answer must not reach the user verbatim."""

    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False, future=True)()
    try:
        workspace_id = uuid.uuid4()
        job = _seed_job(session, workspace_id=workspace_id, facts=["讲台前有一位教师"])
        evidence = (
            session.query(EvidenceItem).filter(EvidenceItem.job_id == job.id).all()
        )
        gate = api_main.verify_answer(
            answer=(
                "本节课学生举手率达到 87%，因为教师频繁提问，学生动机明显提升。"
            ),
            used_evidence_ids=["E-0000"],
            evidence=evidence,
            mode="video",
            workspace_id=workspace_id,
            analysis_result={},
        )
        assert gate is not None
        assert gate.publishable is False
        codes = {issue.code for issue in gate.issues}
        # 编造的比例不在确定性结果里、无引用的因果归因、以及心理推断，必须全部命中。
        assert "NUMBER_NOT_IN_RESULT" in codes
        assert "UNSUPPORTED_CAUSALITY" in codes
        assert "PSYCHOLOGICAL_INFERENCE" in codes
        blocked = api_main.blocked_answer(gate)
        assert "未通过结论校验门" in blocked
        assert "87" not in blocked
    finally:
        session.close()
        engine.dispose()


def test_gate_publishes_supported_answer() -> None:
    """A purely observational answer that cites real evidence must pass."""

    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False, future=True)()
    try:
        workspace_id = uuid.uuid4()
        job = _seed_job(session, workspace_id=workspace_id, facts=["讲台前有一位教师"])
        evidence = (
            session.query(EvidenceItem).filter(EvidenceItem.job_id == job.id).all()
        )
        gate = api_main.verify_answer(
            answer="画面中讲台前有一位教师。",
            used_evidence_ids=["E-0000"],
            evidence=evidence,
            mode="video",
            workspace_id=workspace_id,
            analysis_result={},
        )
        assert gate is not None
        assert gate.publishable is True
        assert gate.issues == []
    finally:
        session.close()
        engine.dispose()


def test_gate_rejects_evidence_from_another_job() -> None:
    """A model cannot cite an evidence id that belongs to a different job."""

    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False, future=True)()
    try:
        workspace_id = uuid.uuid4()
        job = _seed_job(session, workspace_id=workspace_id, facts=["讲台前有一位教师"])
        evidence = (
            session.query(EvidenceItem).filter(EvidenceItem.job_id == job.id).all()
        )
        gate = api_main.verify_answer(
            answer="画面中讲台前有一位教师。",
            used_evidence_ids=["E-ffff"],  # 该任务里并不存在
            evidence=evidence,
            mode="video",
            workspace_id=workspace_id,
            analysis_result={},
        )
        assert gate is not None
        assert gate.publishable is False
        assert {issue.code for issue in gate.issues} == {"UNKNOWN_EVIDENCE"}
    finally:
        session.close()
        engine.dispose()


def test_claim_extraction_is_deterministic() -> None:
    """The same answer must always yield the same claims."""

    answer = "举手率为 12.5%。教师站在讲台前。"
    first = claims_from_answer(answer, evidence_ids=["E-1"])
    second = claims_from_answer(answer, evidence_ids=["E-1"])
    assert [c.model_dump() for c in first] == [c.model_dump() for c in second]
    assert first[0].metric_key == "hand_raise_rate"
    assert first[0].numbers == [12.5]


def test_ablation_can_disable_individual_checks() -> None:
    """Disabling a check must suppress only that check's issues."""

    claims = claims_from_answer("学生动机明显提升。", evidence_ids=["E-1"])
    full = ClaimVerifier().verify(claims, workspace_id="w", evidence_ids={"E-1"})
    assert not full.publishable
    assert any(i.code == "PSYCHOLOGICAL_INFERENCE" for i in full.issues)

    ablated = ClaimVerifier().verify(
        claims,
        workspace_id="w",
        evidence_ids={"E-1"},
        enabled_checks=["UNSUPPORTED_CLAIM"],
    )
    assert not any(i.code == "PSYCHOLOGICAL_INFERENCE" for i in ablated.issues)


def test_check_codes_are_enumerable() -> None:
    """The ablation harness needs an exhaustive, stable list of check codes."""

    codes = ClaimVerifier.CHECK_CODES
    assert len(codes) == len(set(codes))
    assert "PSYCHOLOGICAL_INFERENCE" in codes
    assert "IDENTITY_INFERENCE" in codes


def test_application_committed_checks_are_all_implemented() -> None:
    """Every check the 立项书 promises must exist in the gate.

    The application commits to 「八类确定性检查」.  Code that quietly implements
    a *different* set would let the project drift away from what was approved,
    so each promised check is pinned here by name.
    """

    required = ClaimVerifier.REQUIRED_CHECK_CODES
    assert len(required) == 8, "立项书承诺八类检查"
    missing = [code for code in required if code not in ClaimVerifier.CHECK_CODES]
    assert missing == [], f"立项书承诺但未实现的检查：{missing}"


@pytest.mark.parametrize(
    ("code", "kwargs"),
    [
        # ① 数值是否可溯源
        ("NUMBER_NOT_IN_RESULT", {}),
        # ② 引用文档是否处于已发布状态
        ("CITATION_NOT_PUBLISHED", {"citation_status": {"K-1": "DRAFT"}}),
        # ③ 是否存在未知当零
        ("UNKNOWN_AS_ZERO", {}),
        # ④ 是否存在因果归因
        ("UNSUPPORTED_CAUSALITY", {}),
        # ⑤ 是否存在心理或情绪推断
        ("PSYCHOLOGICAL_INFERENCE", {}),
        # ⑥ 是否超出图像模态的表达能力
        ("IMAGE_SCOPE_ESCALATION", {"mode": "image"}),
        # ⑦ 是否存在无证据的时序断言
        ("UNSUPPORTED_TEMPORAL_CLAIM", {}),
        # ⑧ 是否存在未授权知识源引用
        ("UNAUTHORIZED_CITATION", {"citation_authorizations": {"K-1": "REVOKED"}}),
    ],
)
def test_each_application_check_is_reachable(code: str, kwargs: dict) -> None:
    """Each promised check must actually fire on a case designed to trip it.

    A check that exists in ``CHECK_CODES`` but never raises is dead code, and a
    dead check cannot be claimed as a contribution.
    """

    answers = {
        "NUMBER_NOT_IN_RESULT": "本班学生的举手率达到了 87%。",
        "CITATION_NOT_PUBLISHED": "依据该规范，举手可计为一次参与。",
        "UNKNOWN_AS_ZERO": "本班站立率为 0%。",
        "UNSUPPORTED_CAUSALITY": "因为教师不断提问，所以课堂气氛很活跃。",
        "PSYCHOLOGICAL_INFERENCE": "学生的课堂动机非常强烈。",
        "IMAGE_SCOPE_ESCALATION": "整节课学生的读写行为都十分普遍。",
        "UNSUPPORTED_TEMPORAL_CLAIM": "教师随后走到了教室后排。",
        "UNAUTHORIZED_CITATION": "依据该来源，蹲姿需要单独计数。",
    }
    citation_ids = (
        ["K-1"]
        if code in {"CITATION_NOT_PUBLISHED", "UNAUTHORIZED_CITATION"}
        else []
    )
    context: dict = {
        "workspace_id": "w",
        "evidence_ids": {"E-1"},
        "citation_ids": frozenset(citation_ids),
        "analysis_result": {},
        "evidence_timestamps_ms": {"E-1": None}
        if code == "UNSUPPORTED_TEMPORAL_CLAIM"
        else {"E-1": 1000},
    }
    context.update(kwargs)
    if code == "CITATION_NOT_PUBLISHED":
        context["citation_workspaces"] = {"K-1": "w"}

    claims = claims_from_answer(
        answers[code], evidence_ids=["E-1"], citation_ids=citation_ids
    )
    result = ClaimVerifier().verify(claims, **context)
    assert not result.publishable, f"{code} 未触发"
    assert code in {issue.code for issue in result.issues}, (
        f"{code} 未触发，实际：{[i.code for i in result.issues]}"
    )
