"""Block publication of a report whose own claims its evidence cannot support.

Why this lives in the worker
----------------------------
``ClaimVerifier`` was already enforcing sixteen checks — but only on the Q&A
endpoint.  The worker published its five artifacts straight from the engine result
without ever consulting the gate, so the project's central promise ("a conclusion
without evidence cannot be published") held for chat answers and **not** for the
reports the platform actually produces.

This module is the missing call.  It takes the free text the model contributed
(its ``evidence`` statements, which become evidence facts) and subjects it to the
same gate, against the same analysis result, before a single byte is published.

What gets checked, and what does not
------------------------------------
Only model-authored prose is checked.  Numbers and rates computed by
``EvidenceEngineService`` are not claims — they are arithmetic over evidence, and
re-verifying them would be checking the calculator's honesty rather than the
model's.  Limitations are excluded too: "I could not see the back rows" is a
caveat, not an assertion.

Failure mode
------------
A blocked report raises :class:`ReportBlocked`, whose ``code`` is
``NEEDS_HUMAN_REVIEW``.  That matters for the user: the job is classified as
"a human should look at this", not as an unclassified infrastructure fault, which
would tell them to contact support for something they can fix by re-recording.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from packages.agent_runtime.publication_gate import summarize, verify_draft_report


class ReportBlocked(RuntimeError):
    """Raised when the publication gate rejects a model-authored report."""

    code = "NEEDS_HUMAN_REVIEW"

    def __init__(self, message: str, *, issue_codes: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.issue_codes = tuple(sorted(set(issue_codes)))


@dataclass(frozen=True)
class ReportGuardResult:
    #: ``False`` when the report contained no claims at all; nothing was checked.
    checked: bool
    publishable: bool
    checked_claims: int = 0
    issue_codes: tuple[str, ...] = field(default_factory=tuple)


def compose_report_text(observations: Iterable[Any]) -> str:
    """Collect the model's factual statements into one verifiable text.

    Each element is a ``VisionObservation``-shaped object with an ``evidence``
    list.  Sentence terminators are preserved so claim splitting behaves the same
    way it does for an answer — otherwise two statements would be checked as one
    and only the first problem would surface.
    """

    parts: list[str] = []
    for observation in observations:
        for statement in getattr(observation, "evidence", ()) or ():
            text = str(statement).strip()
            if text:
                parts.append(text if text.endswith(("。", ".", "！", "?", "；")) else f"{text}。")
    return "".join(parts)


def guard_report(
    report_text: str,
    *,
    workspace_id: str,
    job_id: str | None,
    evidence_ids: Iterable[str],
    analysis_result: Mapping[str, object] | None,
    mode: str,
    artifact_values: Mapping[str, object] | None = None,
) -> ReportGuardResult:
    """Run the gate over model-authored report text. Pure: no I/O, no clock."""

    verdict = verify_draft_report(
        report_text,
        workspace_id=workspace_id,
        evidence_ids=evidence_ids,
        job_id=job_id,
        analysis_result=analysis_result,
        artifact_values=artifact_values,
        mode=mode,
    )
    summary = summarize(verdict)
    if summary is None:
        # No claims means nothing was asserted — that is not a pass, but there is
        # also nothing to block.  The caller records that the gate did not run.
        return ReportGuardResult(checked=False, publishable=False)

    return ReportGuardResult(
        checked=True,
        publishable=bool(summary["publishable"]),
        checked_claims=int(summary["checked_claims"]),
        issue_codes=tuple(summary["issue_codes"]),
    )
