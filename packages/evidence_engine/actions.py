"""Evidence-linked action and retest suggestions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

ACTION_RULES = (
    (
        "focus",
        "结合当前学习目标做一次短时注意力检查。",
        "按同一抽样口径复测，报告专注比例的差值，不自动判定达标。",
    ),
    (
        "participation",
        "安排一次有明确回应窗口的结构化参与环节。",
        "在同一课堂阶段复测参与覆盖下界，并报告差值。",
    ),
    (
        "interaction",
        "插入一次计时明确的同伴或师生互动提示。",
        "在相同机位覆盖与时长下复测互动覆盖下界。",
    ),
)


def build_actions(
    metrics: Mapping[str, float | None], evidence_ids: Sequence[str]
) -> list[dict[str, object]]:
    """Create deterministic suggestions; no action claims an unobserved improvement.

    A rule whose metric is unknown produces **no action at all**.  Emitting one
    anyway is worse than an empty list: the suggestion text reads like advice
    ("Add a structured participation turn…") while ``currentValue`` is ``null``,
    so a reader sees a recommendation with nothing behind it.  That is precisely
    the "conclusion without evidence" this engine exists to prevent, and it was
    happening on every run where a denominator was missing.

    ``actionId`` keeps the rule's original ordinal so an id stays stable across
    runs even when a neighbouring rule is skipped — renumbering would make two
    reports look like different action sets when only one metric differed.
    """

    actions = []
    for ordinal, (metric_key, suggestion, retest) in enumerate(ACTION_RULES, start=1):
        value = metrics.get(metric_key)
        if value is None:
            continue
        actions.append(
            {
                "actionId": f"A-{ordinal:03d}",
                "metricKey": metric_key,
                "currentValue": value,
                "suggestion": suggestion,
                "retest": retest,
                "evidenceIds": list(evidence_ids[:3]),
            }
        )
    return actions
