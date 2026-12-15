"""A 100% focus rate must say what it rests on.

Evidence from a real run (2026-11-12, local 0.8B model):

    visible_student_count = 10
    focused               = 10
    head_down / hand_raised / discussion / distracted = None
    evidence = "教室里有一名教师站在讲台前，正在向学生展示投影屏幕上的内容"

The model described a teacher at a podium and simultaneously reported ten focused
students.  The engine computed 注意力 = 100 and the report presented it as a
measurement.  A earlier run showed the same signature (visible 15, focused 14) and
a 2026-09 run too (visible 15, focused 14), so this is not a one-off: the model
defaults to "everyone visible is focused" instead of classifying behaviour.

The check below does not rewrite the number — it attaches a limitation, because
the honest fix is to say what the number rests on, not to quietly replace the
model's output with our own guess.
"""

from types import SimpleNamespace

from apps.worker.runtime import _unsupported_focus_note


def _obs(**kwargs):
    base = {
        "visible_student_count": 10,
        "focused": 10,
        "head_down_reading_or_writing": None,
        "hand_raised": None,
        "discussion": None,
        "distracted": None,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_all_focused_with_no_breakdown_is_flagged():
    note = _unsupported_focus_note(_obs())

    assert note is not None
    assert "focused=10" in note
    assert "visible_student_count=10" in note


def test_zero_focused_with_no_breakdown_is_flagged_too():
    """The mirrored case is equally unsupported."""

    assert _unsupported_focus_note(_obs(focused=0)) is not None


def test_partial_focus_is_not_flagged():
    assert _unsupported_focus_note(_obs(focused=7)) is None


def test_a_reported_complement_makes_the_count_supported():
    """If the model classified anything else, it did look at behaviour."""

    assert _unsupported_focus_note(_obs(focused=10, discussion=0)) is None
    assert _unsupported_focus_note(_obs(focused=10, hand_raised=2)) is None


def test_missing_focused_is_not_flagged():
    assert _unsupported_focus_note(_obs(focused=None)) is None


def test_missing_or_zero_total_is_not_flagged():
    assert _unsupported_focus_note(_obs(visible_student_count=None)) is None
    assert _unsupported_focus_note(_obs(visible_student_count=0, focused=0)) is None


def test_note_is_written_where_the_report_can_see_it():
    """The note must land in the frame limitations, not only in a log line."""

    from apps.worker.runtime import _perception_payload

    observation = SimpleNamespace(
        frame_id="f-1",
        visible_student_count=10,
        focused=10,
        head_down_reading_or_writing=None,
        hand_raised=None,
        discussion=None,
        distracted=None,
        teacher=SimpleNamespace(
            teaching=True,
            blackboard_writing=False,
            patrolling=False,
            questioning=False,
            organizing_discussion=False,
            guiding_students=False,
            using_slides=True,
        ),
        evidence=["教室里有一名教师站在讲台前"],
        limitations=[],
        confidence=None,
    )

    payload = _perception_payload(
        mode="image",
        course_name="demo",
        asset_name="a.png",
        observations=[(observation, 0.0)],
        regions=[],
    )

    limitations = payload["frames"][0]["limitations"]
    assert any("专注率应视为模型自评" in item for item in limitations)
