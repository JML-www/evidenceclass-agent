"""The publication gate as a callable step, not just a library.

Why this module exists
----------------------
``ClaimVerifier`` has always existed, but the agent path never called it: the
only production caller was an API endpoint (``apps/api/main.py::verify_answer``),
so a report produced by the worker could be published without ever passing the
sixteen checks.  That is the gap between the project's claim ("a conclusion
without evidence cannot be published") and what the code actually did.

This module gives the graph the same gate the API uses, in one function, so both
surfaces share a single definition of "verifiable".  It adds no checks of its
own — every rule still lives in ``verifier.py``.

Honest absence
--------------
When there is no draft report to check, this returns ``None`` rather than a
passing verdict.  ``None`` means "the gate did not run", which is recorded as
such in the state; returning an empty-but-passing result would let a run that
never consulted the gate look identical to one that passed it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .claim_extraction import claims_from_answer
from .verifier import ClaimVerifier, VerificationResult


def verify_draft_report(
    report: str | None,
    *,
    workspace_id: str,
    evidence_ids: Iterable[str] = (),
    evidence_jobs: Mapping[str, str] | None = None,
    job_id: str | None = None,
    citation_ids: Iterable[str] = (),
    citation_status: Mapping[str, str] | None = None,
    citation_authorizations: Mapping[str, str] | None = None,
    citation_versions: Mapping[str, str] | None = None,
    expected_citation_versions: Mapping[str, str] | None = None,
    citation_workspaces: Mapping[str, str] | None = None,
    analysis_result: Mapping[str, object] | None = None,
    artifact_values: Mapping[str, object] | None = None,
    mode: str = "video",
    evidence_timestamps_ms: Mapping[str, int | None] | None = None,
    enabled_checks: Iterable[str] | None = None,
    verifier: ClaimVerifier | None = None,
) -> VerificationResult | None:
    """Run the deterministic gate over one drafted report.

    Returns ``None`` when the report yields no claims at all — an empty draft has
    nothing to verify, and reporting that as "publishable" would be a verdict the
    gate never reached.
    """

    if report is None or not report.strip():
        return None

    claims = claims_from_answer(
        report,
        evidence_ids=evidence_ids,
        citation_ids=citation_ids,
        mode=mode,
    )
    if not claims:
        return None

    known_evidence = {str(item) for item in evidence_ids if str(item).strip()}
    resolved_jobs: Mapping[str, str] | None = evidence_jobs
    if resolved_jobs is None and job_id is not None:
        # Every declared id is attributed to this job.  The verifier then rejects
        # any id that is not in ``known_evidence`` as unknown, so this cannot be
        # used to smuggle in another job's evidence.
        resolved_jobs = {evidence_id: job_id for evidence_id in known_evidence}

    gate = verifier or ClaimVerifier()
    return gate.verify(
        claims,
        workspace_id=workspace_id,
        job_id=job_id,
        evidence_ids=known_evidence,
        evidence_jobs=resolved_jobs,
        citation_ids=frozenset(str(item) for item in citation_ids),
        citation_workspaces=citation_workspaces,
        citation_status=citation_status,
        citation_authorizations=citation_authorizations,
        citation_versions=citation_versions,
        expected_citation_versions=expected_citation_versions,
        analysis_result=analysis_result,
        artifact_values=artifact_values,
        mode=mode,
        evidence_timestamps_ms=evidence_timestamps_ms,
        enabled_checks=enabled_checks,
    )


def summarize(result: VerificationResult | None) -> dict[str, Any] | None:
    """Reduce a verdict to the fields a checkpoint and a report need.

    ``None`` in, ``None`` out: an absent verdict stays visibly absent instead of
    collapsing into ``checked_claims: 0, publishable: True``.
    """

    if result is None:
        return None
    codes = sorted({issue.code for issue in result.issues})
    return {
        "publishable": bool(result.publishable),
        "checked_claims": int(result.checked_claims),
        "issue_count": len(result.issues),
        "issue_codes": codes,
    }
