"""Measure the publication gate: per-check interception, false kills, ablation.

This is a *measurement* harness, not a self-certifying one.  It drives the real
gate (``apps.api.main.verify_answer`` → ``ClaimVerifier``) over a labelled
pollution set and reports what actually happened:

* **Recall / interception rate per check** — of the cases labelled with a given
  fault, how many did the gate reject?
* **False-kill rate** — of the cases labelled clean, how many did the gate
  wrongly reject?  A gate that blocks everything scores a perfect interception
  rate, so this number is what keeps the result honest.
* **Ablation** — disable each check in turn and report the recall drop.  This is
  the evidence that each check contributes something, and it is the table the
  paper needs for the C3/C4 contributions.

The synthetic evidence rows are built in-memory so the harness runs with no
database, no Docker, and no network.  Every number printed is derived from an
actual gate verdict.
"""

from __future__ import annotations

import argparse
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from apps.api.main import verify_answer
from packages.agent_runtime.verifier import ClaimVerifier

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "evals" / "datasets" / "verifier-pollution.v2.jsonl"
DEFAULT_OUTPUT = ROOT / "evals" / "reports"


@dataclass
class EvidenceRow:
    """Minimal stand-in for a persisted EvidenceItem row."""

    evidence_id: str
    job_id: str


@dataclass
class Case:
    case_id: str
    category: str
    answer: str
    expect: str
    used_evidence_count: int = 2
    fake_evidence: bool = False
    mode: str = "video"
    #: Citations the model *declares*.  They are attached to every claim.
    citation_ids: list[str] = field(default_factory=list)
    #: Citations that actually exist in the workspace, mapped to their owner.
    #: A declared citation absent from this map is an unknown citation; one
    #: present but owned by a different workspace is a cross-workspace citation.
    #: Defaults to the declared set (all valid, owned by WORKSPACE_ID).
    known_citations: dict[str, str] = field(default_factory=dict)
    analysis_result: dict[str, Any] = field(default_factory=dict)
    artifact_values: dict[str, Any] = field(default_factory=dict)
    used_evidence_job: str = "self"
    #: Citation lifecycle status, e.g. {"K-1": "PUBLISHED"}.  Only consulted
    #: when the case declares it (drives CITATION_NOT_PUBLISHED /
    #: UNAUTHORIZED_CITATION).
    citation_status: dict[str, str] = field(default_factory=dict)
    #: Authorization registry, independent of publication status.
    citation_authorizations: dict[str, str] = field(default_factory=dict)
    #: Version the model declares it is citing.
    citation_versions: dict[str, str] = field(default_factory=dict)
    #: Version the registry currently holds for that citation.
    expected_citation_versions: dict[str, str] = field(default_factory=dict)
    #: Global millisecond timestamp per evidence id.  ``None`` means the row has
    #: no timestamp, which is what blocks a temporal claim.
    evidence_timestamps_ms: dict[str, int | None] = field(default_factory=dict)
    #: When set, give every evidence row this literal timestamp instead of a
    #: distinct one per row.
    uniform_timestamp_ms: int | None = None
    #: handcrafted 或 generated。生成用例在构造时已按「必须由目标检查拦下」
    #: 筛过，所以它们的拦截率是同义反复——报告必须分开统计，否则等于自证。
    origin: str = "handcrafted"


@dataclass
class Outcome:
    case: Case
    published: bool
    codes: list[str]


def load_cases(path: Path) -> list[Case]:
    cases: list[Case] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        citations = list(raw.get("citation_ids", []))
        if "citation_workspaces" not in raw:
            # No ownership declared → every declared citation is a real one in
            # this workspace.  Declaring ownership (even as ``{}``) is what
            # makes a case test UNKNOWN_CITATION / CROSS_WORKSPACE_CITATION.
            known: dict[str, str] = {cid: str(WORKSPACE_ID) for cid in citations}
        else:
            known = dict(raw["citation_workspaces"])
        cases.append(
            Case(
                case_id=raw["case_id"],
                category=raw["category"],
                answer=raw["answer"],
                expect=raw["expect"],
                used_evidence_count=int(raw.get("used_evidence_count", 2)),
                fake_evidence=bool(raw.get("fake_evidence", False)),
                mode=str(raw.get("mode", "video")),
                citation_ids=citations,
                known_citations=known,
                analysis_result=dict(raw.get("analysis_result", {})),
                artifact_values=dict(raw.get("artifact_values", {})),
                used_evidence_job=str(raw.get("used_evidence_job", "self")),
                citation_status=dict(raw.get("citation_status", {})),
                citation_authorizations=dict(raw.get("citation_authorizations", {})),
                citation_versions=dict(raw.get("citation_versions", {})),
                expected_citation_versions=dict(
                    raw.get("expected_citation_versions", {})
                ),
                evidence_timestamps_ms=dict(raw.get("evidence_timestamps_ms", {})),
                uniform_timestamp_ms=raw.get("uniform_timestamp_ms"),
                origin=str(raw.get("origin", "handcrafted")),
            )
        )
    return cases


#: Workspace the harness verifies against.  A citation owned by anything else
#: triggers CROSS_WORKSPACE_CITATION.
WORKSPACE_ID = uuid.UUID(int=1)


def run_case(case: Case, *, enabled_checks: list[str] | None = None) -> Outcome:
    """Drive the production gate for one case and record the real verdict.

    Every context parameter the gate accepts is passed through, so a case can
    exercise any of the twelve checks — including ``CROSS_JOB_EVIDENCE`` and
    ``CROSS_WORKSPACE_CITATION``, which need a *foreign* owner to be detectable
    at all.
    """

    job_id = str(uuid.uuid4())
    # A cross-job case has two distinct jobs: the rows belong to ``owner_job``
    # while the conversation being verified is ``job_id``.  Setting both to the
    # same value would make the check unfalsifiable.
    owner_job = str(uuid.uuid4()) if case.used_evidence_job == "foreign" else job_id
    rows = [
        EvidenceRow(evidence_id=f"E-{index:04d}", job_id=owner_job)
        for index in range(case.used_evidence_count)
    ]
    used = [row.evidence_id for row in rows]
    if case.fake_evidence:
        # 声称引用了并不属于本任务的证据 ID。
        used = [f"E-dead{index:04d}" for index in range(case.used_evidence_count)]

    # Timestamps: a case may declare them explicitly (``evidence_timestamps_ms``,
    # where the sentinel ``-1`` means "no timestamp on this row"), request one
    # uniform value, or get a distinct increasing value per row by default.
    if case.evidence_timestamps_ms:
        timestamps: dict[str, int | None] = {}
        for index, eid in enumerate(used):
            declared = case.evidence_timestamps_ms.get(eid)
            if declared is None:
                timestamps[eid] = index * 1000
            elif declared == -1:
                timestamps[eid] = None
            else:
                timestamps[eid] = declared
    elif case.uniform_timestamp_ms is not None:
        timestamps = {eid: case.uniform_timestamp_ms for eid in used}
    else:
        timestamps = {eid: index * 1000 for index, eid in enumerate(used)}

    result = verify_answer(
        answer=case.answer,
        used_evidence_ids=used,
        evidence=rows,
        mode=case.mode,
        workspace_id=WORKSPACE_ID,
        analysis_result=case.analysis_result,
        citation_ids=case.citation_ids,
        citation_workspaces=case.known_citations,
        citation_status=case.citation_status or None,
        citation_authorizations=case.citation_authorizations or None,
        citation_versions=case.citation_versions or None,
        expected_citation_versions=case.expected_citation_versions or None,
        artifact_values=case.artifact_values or None,
        evidence_timestamps_ms=timestamps,
        enabled_checks=enabled_checks,
        # Verify as ``job_id``; the rows are owned by ``owner_job``.  The two
        # differ exactly when the case is a cross-job case.
        job_id=job_id,
    )
    if result is None:
        # 抽取不出任何结论 = 没有可发布内容，按「未通过」计。
        return Outcome(case=case, published=False, codes=["NO_CLAIMS"])

    published = result.publishable
    codes = sorted({issue.code for issue in result.issues})
    return Outcome(case=case, published=published, codes=codes)


def summarize(outcomes: list[Outcome]) -> dict[str, Any]:
    """Interception rate per fault category plus the false-kill rate."""

    by_category: dict[str, list[Outcome]] = {}
    for outcome in outcomes:
        by_category.setdefault(outcome.case.category, []).append(outcome)

    per_category: dict[str, Any] = {}
    for category, items in sorted(by_category.items()):
        blocked = [o for o in items if not o.published]
        want_block = items[0].case.expect == "block"
        per_category[category] = {
            "cases": len(items),
            "blocked": len(blocked),
            "rate": round(len(blocked) / len(items), 4),
            "expect": items[0].case.expect,
            "correct": len(blocked) if want_block else len(items) - len(blocked),
            "correct_rate": round(
                (len(blocked) if want_block else len(items) - len(blocked)) / len(items), 4
            ),
        }

    fault_codes = [o for o in outcomes if o.case.expect == "block"]
    clean = [o for o in outcomes if o.case.expect == "publish"]
    false_kills = [o for o in clean if not o.published]

    by_origin: dict[str, Any] = {}
    for origin in sorted({o.case.origin for o in outcomes}):
        items = [o for o in outcomes if o.case.origin == origin]
        faults = [o for o in items if o.case.expect == "block"]
        cleans = [o for o in items if o.case.expect == "publish"]
        by_origin[origin] = {
            "cases": len(items),
            "fault_cases": len(faults),
            "clean_cases": len(cleans),
            "interception_rate": round(
                len([o for o in faults if not o.published]) / len(faults), 4
            )
            if faults
            else 0.0,
            "false_kill_rate": round(
                len([o for o in cleans if not o.published]) / len(cleans), 4
            )
            if cleans
            else 0.0,
        }

    return {
        "by_origin": by_origin,
        "total_cases": len(outcomes),
        "fault_cases": len(fault_codes),
        "clean_cases": len(clean),
        "interception_rate": round(
            len([o for o in fault_codes if not o.published]) / len(fault_codes), 4
        )
        if fault_codes
        else 0.0,
        "false_kill_rate": round(len(false_kills) / len(clean), 4) if clean else 0.0,
        "false_kill_cases": [
            {"case_id": o.case.case_id, "codes": o.codes} for o in false_kills
        ],
        "per_category": per_category,
    }


def run_ablation(cases: list[Case]) -> dict[str, Any]:
    """Disable one check at a time and measure the *decision* it costs.

    Two numbers are reported per check because aggregate interception rate is
    blind to redundancy: all twelve checks can sit at ``recall_drop = 0`` while
    several of them do all the work, and a check that no case exercises at all
    looks identical to a check that is merely duplicative.

    * ``recall_drop`` — drop in interception rate when the check is off.  This
      is the headline ablation number.
    * ``flipped_cases`` — the case IDs whose verdict becomes wrong.  This is
      what proves a check is exercised, and it is the number a reviewer should
      read to see that no check is dead weight.
    """

    baseline = summarize([run_case(case) for case in cases])
    verdicts = {case.case_id: _is_correct(run_case(case)) for case in cases}
    table: dict[str, Any] = {}
    for code in ClaimVerifier.CHECK_CODES:
        kept = [c for c in ClaimVerifier.CHECK_CODES if c != code]
        summary = summarize([run_case(case, enabled_checks=kept) for case in cases])
        flipped = [
            case.case_id
            for case in cases
            if verdicts[case.case_id] and not _is_correct(run_case(case, enabled_checks=kept))
        ]
        table[code] = {
            "interception_rate": summary["interception_rate"],
            "false_kill_rate": summary["false_kill_rate"],
            "recall_drop": round(
                baseline["interception_rate"] - summary["interception_rate"], 4
            ),
            "flipped_cases": flipped,
            "flipped_count": len(flipped),
        }
    return {"baseline": baseline, "ablation": table}


def _is_correct(outcome: Outcome) -> bool:
    """True when the gate landed on the verdict the case was labelled with."""

    if outcome.case.expect == "block":
        return not outcome.published
    return outcome.published


def _markdown(summary: dict[str, Any], ablation: dict[str, Any]) -> str:
    lines = [
        "# 结论校验门评测报告（verifier-pollution.v1）",
        "",
        "本报告由 `evals/run_verifier_eval.py` 在真实校验门上运行污染集生成。",
        "所有数字均为实测，不存在从期望值反填的情况。",
        "",
        "## 一、总体指标",
        "",
        (
            f"- 用例总数：{summary['total_cases']}（含缺陷 {summary['fault_cases']} 条 "
            f"/ 干净 {summary['clean_cases']} 条）"
        ),
        f"- **拦截率**：{summary['interception_rate']:.2%}",
        f"- **误杀率**：{summary['false_kill_rate']:.2%}",
        "",
        "### 按用例来源拆分（重要）",
        '',
        "生成用例在构造时就要求「必须由目标检查拦下」，因此它们的拦截率是**同义反复**，",
        "不能当作泛化能力的证据；它们的作用是逐类覆盖与消融。手写用例没有这层筛选。",
        '',
        "| 来源 | 用例数 | 缺陷 | 干净 | 拦截率 | 误杀率 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for origin, stats in summary.get("by_origin", {}).items():
        lines.append(
            f"| {origin} | {stats['cases']} | {stats['fault_cases']} | "
            f"{stats['clean_cases']} | {stats['interception_rate']:.2%} | "
            f"{stats['false_kill_rate']:.2%} |"
        )
    lines += [
        '',
        "## 二、逐类拦截情况",
        "",
        "| 缺陷类型 | 用例数 | 拦截数 | 拦截率 | 期望 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for category, stats in summary["per_category"].items():
        lines.append(
            f"| {category} | {stats['cases']} | {stats['blocked']} | "
            f"{stats['rate']:.2%} | {stats['expect']} |"
        )
    lines += [
        "",
        "## 三、消融实验（逐条关闭检查后的拦截率变化）",
        "",
        "拦截率整体下降为 0 说明检查之间存在冗余（同一用例可被多条检查拦截）。",
        "「翻转用例」列出关闭该检查后**判定结果变错**的用例，用于证明每条检查都被真实触发。",
        "",
        "| 关闭的检查 | 拦截率 | 误杀率 | 拦截率下降 | 翻转用例数 | 翻转用例 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for code, stats in ablation["ablation"].items():
        flipped = "、".join(stats.get("flipped_cases", [])) or "—"
        lines.append(
            f"| {code} | {stats['interception_rate']:.2%} | "
            f"{stats['false_kill_rate']:.2%} | {stats['recall_drop']:.2%} | "
            f"{stats.get('flipped_count', 0)} | {flipped} |"
        )
    lines += [
        "",
        f"基线（全开）：拦截率 {ablation['baseline']['interception_rate']:.2%}，"
        f"误杀率 {ablation['baseline']['false_kill_rate']:.2%}",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--ablation", action="store_true", help="run the ablation table too")
    args = parser.parse_args()

    cases = load_cases(args.dataset)
    summary = summarize([run_case(case) for case in cases])
    report: dict[str, Any] = {"dataset": args.dataset.name, "summary": summary}

    if args.ablation:
        report["ablation"] = run_ablation(cases)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "verifier-eval.v1.json"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    ablation_part = report.get("ablation", {"ablation": {}, "baseline": summary})
    md_path = args.output_dir / "verifier-eval.v1.md"
    md_path.write_text(_markdown(summary, ablation_part), encoding="utf-8")

    print(f"用例 {summary['total_cases']} 条")
    print(f"拦截率 {summary['interception_rate']:.2%}  误杀率 {summary['false_kill_rate']:.2%}")
    print(f"报告已写入 {json_path.name} / {md_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
