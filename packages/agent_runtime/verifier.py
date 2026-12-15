"""Evidence-first publication checks for Agent-generated claims."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from pydantic import BaseModel, ConfigDict, Field


class AgentClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    claim_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    kind: str = "OBSERVATION"
    evidence_ids: list[str] = []
    citation_ids: list[str] = []
    numbers: list[float] = []
    scope: str = "segment"
    metric_key: str | None = None


class VerificationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    claim_id: str
    code: str
    message: str


class VerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    publishable: bool
    checked_claims: int
    issues: list[VerificationIssue] = []


class ClaimVerifier:
    """Deterministic publication gate for Agent-generated claims.

    Every check is a pure function of the claims and the caller-supplied context:
    no model call, no clock, no randomness.  ``enabled_checks`` exists so the gate
    can be ablated check-by-check (see ``evals/run_verifier_eval.py``); when it is
    ``None`` every implemented check runs.
    """

    _number = re.compile(r"(?<![A-Za-z])[-+]?\d+(?:\.\d+)?%?")
    # Causal vocabulary.  Broadened beyond the original four connectives so that
    # common paraphrase ("反映出", "意味着", "说明") cannot slip past the gate.
    _causal = re.compile(
        r"\b(because|causes?|therefore|due to|leads? to|results? in|implies?|indicates?)\b"
        r"|由于|因为|导致|因此|所以|说明|表明|反映出|可见其|意味着|从而|进而",
        re.I,
    )
    # Psychological / internal-state vocabulary.  The gate exists because these
    # states are not observable in a camera frame, so the list must cover the
    # words a model actually reaches for.
    _psychological = re.compile(
        r"\b(motivation|intent|attitude|engagement quality|interest|attention level"
        r"|learning outcome|ability|potential)\b"
        r"|心理|动机|态度|认真程度|积极性|投入度|厌学|学习效果|能力|潜力|兴趣|主动性"
        # 固定短语「注意力不集中」会被插入副词绕过（「注意力明显不集中」曾实测通过），
        # 因此允许中间最多 4 个字符。只覆盖断言式的状态词，不含「注意力水平无法判断」
        # 这类免责表述——那些是模型在自陈局限，不该被当成推断。
        r"|注意力.{0,4}(?:不集中|分散|涣散|下降|不专注)",
        re.I,
    )
    # Identity / ranking vocabulary.  The product boundary forbids conclusions
    # that point at a named individual, so this check covers the ways prose
    # singles someone out rather than only the words the input filter blocks.
    _identity = re.compile(
        r"\b(student\s+[A-Z0-9]|named student|rank(?:ed|ing)?\s+(?:first|last|\d))"
        r"|该生|这名学生|这位学生|某个学生|学生个体|个人排名|排名第一|排名最后|绩效|处分|诊断",
        re.I,
    )
    # Temporal / sequencing vocabulary.  A claim that asserts *when* something
    # happened, or that one thing happened before/after another, cannot be read
    # off a single sampled frame or a summary clip — it needs an ordered,
    # timestamped evidence chain.  The 立项书 names this check explicitly
    # (「是否存在无证据的时序断言」), so it is separate from causality.
    _temporal = re.compile(
        r"\b(before|after|afterwards|then|subsequently|initially|finally"
        r"|at the beginning|at the end|in the first|in the last|minute\s*\d+)\b"
        r"|随后|之后|之前|先前|起初|最初|起初|最后|先.{0,6}再|先.{0,6}然后"
        r"|一开始|一开始时|前半节|后半节|上半小时|下半小时|第\d+分钟|分钟时"
        r"|持续了|维持了|时的|期间|正值|正值此时|紧接着|随即",
        re.I,
    )

    #: Every check code this verifier can raise.  Kept as a class attribute so
    #: callers and the ablation harness can enumerate the gate exhaustively.
    #: The first eight are the checks named in the project application
    #: (「八类确定性检查」); the remaining eight extend them.
    CHECK_CODES: tuple[str, ...] = (
        "NUMBER_NOT_IN_RESULT",
        "CITATION_NOT_PUBLISHED",
        "CITATION_VERSION_MISMATCH",
        "UNKNOWN_AS_ZERO",
        "UNSUPPORTED_CAUSALITY",
        "PSYCHOLOGICAL_INFERENCE",
        "IMAGE_SCOPE_ESCALATION",
        "UNSUPPORTED_TEMPORAL_CLAIM",
        "UNAUTHORIZED_CITATION",
        "UNKNOWN_EVIDENCE",
        "CROSS_JOB_EVIDENCE",
        "UNKNOWN_CITATION",
        "CROSS_WORKSPACE_CITATION",
        "UNSUPPORTED_CLAIM",
        "ARTIFACT_VALUE_MISMATCH",
        "IDENTITY_INFERENCE",
    )

    #: The eight checks the project application commits to.  Kept separately so
    #: a reviewer can verify the 立项书 promise item by item.
    REQUIRED_CHECK_CODES: tuple[str, ...] = (
        "NUMBER_NOT_IN_RESULT",
        "CITATION_NOT_PUBLISHED",
        "UNKNOWN_AS_ZERO",
        "UNSUPPORTED_CAUSALITY",
        "PSYCHOLOGICAL_INFERENCE",
        "IMAGE_SCOPE_ESCALATION",
        "UNSUPPORTED_TEMPORAL_CLAIM",
        "UNAUTHORIZED_CITATION",
    )

    def verify(
        self,
        claims: Iterable[AgentClaim],
        *,
        workspace_id: str,
        job_id: str | None = None,
        evidence_ids: set[str] | frozenset[str] = frozenset(),
        citation_ids: set[str] | frozenset[str] = frozenset(),
        evidence_jobs: Mapping[str, str] | None = None,
        citation_workspaces: Mapping[str, str] | None = None,
        analysis_result: Mapping[str, object] | None = None,
        mode: str = "video",
        artifact_values: Mapping[str, object] | None = None,
        enabled_checks: Iterable[str] | None = None,
        citation_status: Mapping[str, str] | None = None,
        citation_authorizations: Mapping[str, str] | None = None,
        citation_versions: Mapping[str, str] | None = None,
        expected_citation_versions: Mapping[str, str] | None = None,
        evidence_timestamps_ms: Mapping[str, int | None] | None = None,
        ordered_evidence_required: bool = True,
    ) -> VerificationResult:
        claims = list(claims)
        issues: list[VerificationIssue] = []
        analysis_numbers = self._numbers(analysis_result or {})
        artifact_numbers = self._numbers(artifact_values or {})
        enabled = set(self.CHECK_CODES) if enabled_checks is None else set(enabled_checks)

        def on(code: str) -> bool:
            return code in enabled

        for claim in claims:
            if on("UNKNOWN_EVIDENCE") or on("CROSS_JOB_EVIDENCE"):
                for evidence_id in claim.evidence_ids:
                    if evidence_id not in evidence_ids:
                        if on("UNKNOWN_EVIDENCE"):
                            issues.append(
                                VerificationIssue(
                                    claim_id=claim.claim_id,
                                    code="UNKNOWN_EVIDENCE",
                                    message=f"unknown evidence {evidence_id}",
                                )
                            )
                    elif (
                        on("CROSS_JOB_EVIDENCE")
                        and job_id is not None
                        and evidence_jobs is not None
                        and evidence_jobs.get(evidence_id) != job_id
                    ):
                        issues.append(
                            VerificationIssue(
                                claim_id=claim.claim_id,
                                code="CROSS_JOB_EVIDENCE",
                                message=f"evidence {evidence_id} belongs to another job",
                            )
                        )
            citation_checks = (
                "UNKNOWN_CITATION",
                "CROSS_WORKSPACE_CITATION",
                "CITATION_NOT_PUBLISHED",
                "CITATION_VERSION_MISMATCH",
                "UNAUTHORIZED_CITATION",
            )
            if any(on(code) for code in citation_checks):
                for citation_id in claim.citation_ids:
                    # Existence is decided by the *authoritative* registry, never
                    # by the declared list.  ``citation_ids`` is what the model
                    # claims it used — deriving existence from it would make the
                    # check self-satisfying and let every hallucinated citation
                    # through.
                    if citation_workspaces is not None:
                        owned = citation_workspaces.get(citation_id)
                        exists = owned is not None
                    else:
                        owned = None
                        # Without a registry the caller's set is the best
                        # available validity oracle.
                        exists = citation_id in citation_ids

                    if not exists:
                        if on("UNKNOWN_CITATION"):
                            issues.append(
                                VerificationIssue(
                                    claim_id=claim.claim_id,
                                    code="UNKNOWN_CITATION",
                                    message=f"unknown citation {citation_id}",
                                )
                            )
                        continue

                    if (
                        on("CROSS_WORKSPACE_CITATION")
                        and owned is not None
                        and owned != workspace_id
                    ):
                        issues.append(
                            VerificationIssue(
                                claim_id=claim.claim_id,
                                code="CROSS_WORKSPACE_CITATION",
                                message=f"citation {citation_id} belongs to another workspace",
                            )
                        )

                    # 立项书要求「引用文档是否处于已发布状态」与「文档标识版本页
                    # 码一致」。仅当调用方提供了状态注册表时才判定——未提供即表示
                    # 该链路不声明发布生命周期，不能凭缺失字段臆断违规。
                    if citation_status is not None and on("CITATION_NOT_PUBLISHED"):
                        status = citation_status.get(citation_id)
                        if status is not None and status.upper() != "PUBLISHED":
                            issues.append(
                                VerificationIssue(
                                    claim_id=claim.claim_id,
                                    code="CITATION_NOT_PUBLISHED",
                                    message=(
                                        f"citation {citation_id} is {status}, not PUBLISHED"
                                    ),
                                )
                            )

                    # 授权状态：未授权来源不得进入结论。授权与发布是两件独立
                    # 的事——一份文档可以已发布但其授权被撤销，也可以已授权
                    # 但尚未发布。因此这里读独立的授权注册表，而不是复用发布
                    # 状态，否则两条检查会互相遮蔽、消融时无法分别归因。
                    if citation_authorizations is not None and on("UNAUTHORIZED_CITATION"):
                        authorization = citation_authorizations.get(citation_id)
                        if authorization is not None and authorization.upper() in {
                            "UNAUTHORIZED",
                            "REVOKED",
                            "EXPIRED",
                            "DENIED",
                        }:
                            issues.append(
                                VerificationIssue(
                                    claim_id=claim.claim_id,
                                    code="UNAUTHORIZED_CITATION",
                                    message=(
                                        f"citation {citation_id} is {authorization}, "
                                        "so it may not be cited"
                                    ),
                                )
                            )

                    # 版本一致性：模型引用的版本必须与注册表当前版本一致，
                    # 否则模型引用的可能是已被 supersede 的旧版本。
                    if (
                        citation_versions is not None
                        and expected_citation_versions is not None
                        and on("CITATION_VERSION_MISMATCH")
                    ):
                        cited = citation_versions.get(citation_id)
                        expected = expected_citation_versions.get(citation_id)
                        if cited is not None and expected is not None and cited != expected:
                            issues.append(
                                VerificationIssue(
                                    claim_id=claim.claim_id,
                                    code="CITATION_VERSION_MISMATCH",
                                    message=(
                                        f"citation {citation_id} declares version {cited}, "
                                        f"registry has {expected}"
                                    ),
                                )
                            )
            if (
                on("UNSUPPORTED_CLAIM")
                and claim.kind in {"KNOWLEDGE", "OBSERVATION", "METRIC"}
                and not claim.evidence_ids
                and not claim.citation_ids
            ):
                issues.append(
                    VerificationIssue(
                        claim_id=claim.claim_id,
                        code="UNSUPPORTED_CLAIM",
                        message="claim has no evidence or citation",
                    )
                )
            if on("NUMBER_NOT_IN_RESULT") and any(
                number not in analysis_numbers and number not in artifact_numbers
                for number in claim.numbers
            ):
                issues.append(
                    VerificationIssue(
                        claim_id=claim.claim_id,
                        code="NUMBER_NOT_IN_RESULT",
                        message="claim number is absent from AnalysisResult",
                    )
                )
            if on("IMAGE_SCOPE_ESCALATION") and mode == "image" and claim.scope == "lesson":
                issues.append(
                    VerificationIssue(
                        claim_id=claim.claim_id,
                        code="IMAGE_SCOPE_ESCALATION",
                        message="image evidence cannot support whole-lesson claims",
                    )
                )
            if (
                on("UNSUPPORTED_CAUSALITY")
                and self._causal.search(claim.text)
                and not claim.citation_ids
            ):
                issues.append(
                    VerificationIssue(
                        claim_id=claim.claim_id,
                        code="UNSUPPORTED_CAUSALITY",
                        message="causal explanation lacks supporting citation",
                    )
                )
            # 无证据的时序断言：断言「何时发生」或「先后顺序」需要一条有序、
            # 带时间戳的证据链。单帧或未带时间戳的证据无法支撑，因此当模型
            # 使用时序措辞而所引证据缺少时间戳时即拦截。
            if on("UNSUPPORTED_TEMPORAL_CLAIM") and self._temporal.search(claim.text):
                if not claim.evidence_ids:
                    issues.append(
                        VerificationIssue(
                            claim_id=claim.claim_id,
                            code="UNSUPPORTED_TEMPORAL_CLAIM",
                            message="temporal assertion has no supporting evidence",
                        )
                    )
                elif evidence_timestamps_ms is not None and ordered_evidence_required:
                    stamps = [
                        evidence_timestamps_ms.get(eid) for eid in claim.evidence_ids
                    ]
                    if any(stamp is None for stamp in stamps):
                        issues.append(
                            VerificationIssue(
                                claim_id=claim.claim_id,
                                code="UNSUPPORTED_TEMPORAL_CLAIM",
                                message=(
                                    "temporal assertion cites evidence without a timestamp, "
                                    "so the ordering cannot be verified"
                                ),
                            )
                        )
            if on("PSYCHOLOGICAL_INFERENCE") and self._psychological.search(claim.text):
                issues.append(
                    VerificationIssue(
                        claim_id=claim.claim_id,
                        code="PSYCHOLOGICAL_INFERENCE",
                        message="observable behaviour cannot be upgraded to psychology",
                    )
                )
            if on("IDENTITY_INFERENCE") and self._identity.search(claim.text):
                issues.append(
                    VerificationIssue(
                        claim_id=claim.claim_id,
                        code="IDENTITY_INFERENCE",
                        message="claim identifies or ranks an individual",
                    )
                )
            if claim.metric_key is not None:
                metric_value = self._lookup(analysis_result or {}, claim.metric_key)
                if on("UNKNOWN_AS_ZERO") and metric_value is None and 0.0 in claim.numbers:
                    issues.append(
                        VerificationIssue(
                            claim_id=claim.claim_id,
                            code="UNKNOWN_AS_ZERO",
                            message="unknown metric was rendered as zero",
                        )
                    )
                if (
                    on("ARTIFACT_VALUE_MISMATCH")
                    and metric_value is not None
                    and artifact_values is not None
                ):
                    artifact_metric_values = {
                        name: self._lookup(value, claim.metric_key)
                        for name, value in artifact_values.items()
                        if isinstance(value, Mapping)
                    }
                    if any(
                        value is not None and value != metric_value
                        for value in artifact_metric_values.values()
                    ):
                        issues.append(
                            VerificationIssue(
                                claim_id=claim.claim_id,
                                code="ARTIFACT_VALUE_MISMATCH",
                                message=(
                                    "report, JSON, CSV, or page value differs from AnalysisResult"
                                ),
                            )
                        )
        return VerificationResult(publishable=not issues, checked_claims=len(claims), issues=issues)

    @classmethod
    def _numbers(cls, value: object) -> set[float]:
        text = repr(value)
        numbers: set[float] = set()
        for raw in cls._number.findall(text):
            try:
                numbers.add(float(raw.rstrip("%")))
            except ValueError:
                continue
        return numbers

    @staticmethod
    def _lookup(value: Mapping[str, object], dotted_key: str) -> object | None:
        current: object = value
        for part in dotted_key.split("."):
            if not isinstance(current, Mapping) or part not in current:
                return None
            current = current[part]
        return current
