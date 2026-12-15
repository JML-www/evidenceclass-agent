"""The bridge must map what it can and refuse to invent the rest.

The user-visible symptom that motivated this module: every metric showed 暂无数据
because the model reported no visible person count, and nothing connected the
six-label perception channel to the engine's five behaviour counts.

What is pinned here:

* the three honest mappings work;
* ``standing`` / ``teacher_at_podium`` are reported as unsupported, not smuggled
  into a neighbouring field;
* ``focused`` and ``distracted`` stay ``None`` — this channel has no source for
  them, and a ``0`` would claim a measurement nobody made;
* a *reported* zero survives as zero, because that one is a real observation.
"""

from packages.agent_runtime.label_bridge import (
    ENGINE_STUDENT_BEHAVIORS,
    UNSUPPORTED_LABELS,
    summarize_gaps,
    to_engine_frame,
)
from packages.agent_runtime.perception_tools import ObservationRecord


def _record(labels=None, counts=None, person=30, ts=0):
    return ObservationRecord(
        asset_ref="frame-1",
        timestamp_ms=ts,
        labels=list(labels or []),
        label_counts=dict(counts or {}),
        visible_person_count=person,
    )


def test_three_labels_map_to_engine_counts():
    frame = to_engine_frame(
        _record(
            counts={
                "raise_hand": 4,
                "reading_or_writing_visible": 9,
                "group_discussion_visible": 2,
            }
        )
    )

    assert frame.student_behaviors["hand_raised"] == 4
    assert frame.student_behaviors["head_down_reading_or_writing"] == 9
    assert frame.student_behaviors["discussion"] == 2
    assert frame.visible_student_count == 30


def test_focus_and_distraction_stay_unknown():
    """Nothing in the six-label vocabulary can source these two."""

    frame = to_engine_frame(_record(counts={"raise_hand": 1}))

    assert frame.student_behaviors["focused"] is None
    assert frame.student_behaviors["distracted"] is None
    assert set(frame.unsourced_fields) == {"focused", "distracted"}


def test_reported_zero_survives_as_zero():
    """A detector that looked and found none made a measurement; keep it."""

    frame = to_engine_frame(_record(counts={"raise_hand": 0}))

    assert frame.student_behaviors["hand_raised"] == 0


def test_label_without_a_count_becomes_unknown_not_zero():
    """Legacy records name a label without a number; presence is not a count."""

    frame = to_engine_frame(_record(labels=["raise_hand"], counts={}))

    assert frame.student_behaviors["hand_raised"] is None


def test_standing_and_podium_are_reported_as_unsupported():
    frame = to_engine_frame(
        _record(counts={"standing": 2, "teacher_at_podium": 1})
    )

    assert sorted(frame.unsupported_labels) == sorted(UNSUPPORTED_LABELS)
    # And they must not have leaked into any engine field.
    assert all(
        frame.student_behaviors[key] is None for key in ENGINE_STUDENT_BEHAVIORS
    )
    assert all(value is None for value in frame.teacher_behaviors.values())


def test_patrolling_maps_to_the_teacher_flag_as_a_boolean():
    frame = to_engine_frame(_record(counts={"teacher_patrolling_visible": 1}))

    assert frame.teacher_behaviors["patrolling"] is True


def test_patrolling_zero_maps_to_false_because_it_was_looked_for():
    frame = to_engine_frame(_record(counts={"teacher_patrolling_visible": 0}))

    assert frame.teacher_behaviors["patrolling"] is False


def test_payload_shape_matches_what_the_engine_reads():
    payload = to_engine_frame(_record(counts={"raise_hand": 3})).as_payload()

    assert set(payload) == {
        "visible_student_count",
        "student_behaviors",
        "teacher_behaviors",
    }
    assert set(payload["student_behaviors"]) == set(ENGINE_STUDENT_BEHAVIORS)


def test_gaps_are_summarised_for_the_report():
    records = [_record(counts={"raise_hand": 1, "standing": 2}, person=None)]

    notes = summarize_gaps(records)

    joined = " | ".join(notes)
    assert "no source for engine fields" in joined
    assert "have no engine field" in joined
    # person count is None -> the denominator gap must be stated
    assert "no denominator" in joined


def test_empty_records_are_announced_rather_than_summarised_silently():
    assert summarize_gaps([]) == ["no observation record was produced"]
