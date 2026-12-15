"""An unknown metric must produce no advice.

Real symptom this fixes: a run with no computable denominator showed "参与度
暂无数据" next to "Add a structured participation turn with an explicit response
window."  The recommendation had nothing behind it — the exact failure mode the
engine claims to prevent.

``build_actions`` now skips a rule whose metric is unknown.  ``actionId`` keeps
the rule's original ordinal so ids stay stable across runs.
"""

from packages.evidence_engine.actions import ACTION_RULES, build_actions


def test_unknown_metric_yields_no_action():
    actions = build_actions({"focus": None}, evidence_ids=["E-1"])

    assert actions == []


def test_only_observed_metrics_produce_actions():
    actions = build_actions(
        {"focus": None, "participation": 42.0, "interaction": None},
        evidence_ids=["E-1", "E-2"],
    )

    assert [action["metricKey"] for action in actions] == ["participation"]
    assert actions[0]["currentValue"] == 42.0


def test_action_id_keeps_the_rule_ordinal_when_earlier_rules_are_skipped():
    """A stable id, so two reports do not look like different action sets."""

    actions = build_actions(
        {"focus": None, "participation": None, "interaction": 30.0},
        evidence_ids=["E-1"],
    )

    third_rule_ordinal = 3
    assert actions[0]["actionId"] == f"A-{third_rule_ordinal:03d}"


def test_all_metrics_known_still_yields_every_rule():
    metrics = {key: 50.0 for key, _, _ in ACTION_RULES}

    actions = build_actions(metrics, evidence_ids=["E-1"])

    assert len(actions) == len(ACTION_RULES)


def test_action_evidence_ids_are_capped_and_never_invented():
    """The list is a slice of real evidence ids; it is never padded."""

    actions = build_actions({"focus": 10.0}, evidence_ids=["E-1", "E-2", "E-3", "E-4"])

    assert actions[0]["evidenceIds"] == ["E-1", "E-2", "E-3"]

    empty = build_actions({"focus": 10.0}, evidence_ids=[])
    assert empty[0]["evidenceIds"] == []
