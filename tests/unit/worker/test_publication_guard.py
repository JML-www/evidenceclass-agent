"""The worker must actually consult the publication gate before publishing.

The defect this covers was structural, not algorithmic: ``ClaimVerifier`` had all
sixteen checks and passed them, but ``apps/worker/runtime.py`` never imported it.
Reports were rendered from the engine result and published directly, so the
project's central promise held for chat answers and not for reports.

These tests pin the guard's own behaviour (pure, no DB) and the two things that
must never regress:

* a fabricated number in the model's evidence text blocks publication;
* a report with no claims is recorded as *unchecked*, never as passed.
"""

import pytest

from apps.worker.publication_guard import (
    ReportBlocked,
    compose_report_text,
    guard_report,
)


def _guard(text: str, *, analysis=None, evidence=("E-1",), mode="video"):
    return guard_report(
        text,
        workspace_id="ws-1",
        job_id="job-1",
        evidence_ids=evidence,
        analysis_result=analysis if analysis is not None else {"hand_raise_rate": 12.5},
        mode=mode,
    )


class _Observation:
    def __init__(self, evidence):
        self.evidence = evidence


def test_model_text_is_joined_into_one_verifiable_document():
    text = compose_report_text(
        [_Observation(["教室里有学生坐在课桌前"]), _Observation(["后排有两名学生站立。"])]
    )

    # A terminator is added when missing so two statements stay two claims.
    assert text.count("。") == 2
    assert "教室里有学生坐在课桌前" in text
    assert "后排有两名学生站立" in text


def test_fabricated_number_blocks_publication():
    """The model asserting a rate nobody computed must not reach the artifacts."""

    result = _guard("本班学生的举手率达到了 96.4%。")

    assert result.checked is True
    assert result.publishable is False
    assert "NUMBER_NOT_IN_RESULT" in result.issue_codes


def test_supported_statement_passes():
    result = _guard("本班学生的举手率为 12.5%。")

    assert result.checked is True
    assert result.publishable is True
    assert result.issue_codes == ()


def test_psychological_inference_blocks_publication():
    result = _guard("学生的注意力明显不集中。")

    assert result.publishable is False
    assert "PSYCHOLOGICAL_INFERENCE" in result.issue_codes


def test_text_without_claims_is_unchecked_not_passed():
    """An empty report yields no verdict; ``publishable=False`` + ``checked=False``."""

    result = _guard("")

    assert result.checked is False
    assert result.publishable is False


def test_blocked_error_carries_a_review_code_and_the_issue_list():
    """The user must be told to review, not to contact support."""

    with pytest.raises(ReportBlocked) as excinfo:
        raise ReportBlocked("blocked", issue_codes=["NUMBER_NOT_IN_RESULT"])

    assert excinfo.value.code == "NEEDS_HUMAN_REVIEW"
    assert excinfo.value.issue_codes == ("NUMBER_NOT_IN_RESULT",)
