"""Bridge the six-label perception channel into the metric engine's vocabulary.

Two vocabularies exist and they do not line up
----------------------------------------------
The perception channel reports six *observable* labels (``raise_hand``,
``standing``, ``reading_or_writing_visible``, ``group_discussion_visible``,
``teacher_at_podium``, ``teacher_patrolling_visible``).  The metric engine takes
five *student behaviour counts* (``focused``, ``head_down_reading_or_writing``,
``hand_raised``, ``discussion``, ``distracted``) plus seven teacher flags.

Three labels map cleanly.  The rest do not, and the whole point of this module is
to say so **without inventing a number**:

* ``standing`` has no counterpart in the engine, so it is dropped and reported as
  unsupported rather than smuggled into ``distracted``;
* ``focused`` and ``distracted`` have **no source label at all**.  They are the
  engine's remaining two student counts, and nothing in the six-label vocabulary
  can produce them.  They therefore stay ``None`` (unknown), never ``0``.

Why ``None`` and not ``0``: a zero would claim "measured, and nobody was
distracted".  Nobody measured it.  ``None`` keeps the metric undefined, which is
what the report should show.

Consequence worth stating plainly in the paper: the six-label channel alone can
support participation/interaction rates but **cannot support a focus rate**.
A focus metric needs either an extended label set or a different source.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .perception_tools import ObservationRecord

#: Student behaviour keys the metric engine reads (``metrics.frame_metrics``).
ENGINE_STUDENT_BEHAVIORS: tuple[str, ...] = (
    "focused",
    "head_down_reading_or_writing",
    "hand_raised",
    "discussion",
    "distracted",
)

#: Teacher flags the engine reads.
ENGINE_TEACHER_BEHAVIORS: tuple[str, ...] = (
    "teaching",
    "blackboard_writing",
    "patrolling",
    "questioning",
    "organizing_discussion",
    "guiding_students",
    "using_slides",
)

#: Six-label -> engine student count.  Only the honest correspondences.
LABEL_TO_STUDENT_BEHAVIOR: Mapping[str, str] = {
    "raise_hand": "hand_raised",
    "reading_or_writing_visible": "head_down_reading_or_writing",
    "group_discussion_visible": "discussion",
}

#: Six-label -> engine teacher flag.  ``teacher_at_podium`` is deliberately absent:
#: "the teacher is standing at the podium" does not mean "the teacher is teaching",
#: and mapping it to ``teaching`` would assert something the channel never observed.
LABEL_TO_TEACHER_BEHAVIOR: Mapping[str, str] = {
    "teacher_patrolling_visible": "patrolling",
}

#: Labels with no engine counterpart, kept explicit so the gap is visible in code
#: review and in the report instead of being an unexplained absence.
UNSUPPORTED_LABELS: tuple[str, ...] = (
    "standing",
    "teacher_at_podium",
)


@dataclass(frozen=True)
class EngineFrame:
    """One frame expressed in the metric engine's vocabulary."""

    visible_student_count: int | None
    student_behaviors: dict[str, int | None]
    teacher_behaviors: dict[str, bool | None]
    #: Labels that were observed but have no engine field; surfaced, never dropped
    #: silently.
    unsupported_labels: list[str] = field(default_factory=list)
    #: Engine fields nothing can fill from this channel.
    unsourced_fields: list[str] = field(default_factory=list)

    def as_payload(self) -> dict[str, Any]:
        return {
            "visible_student_count": self.visible_student_count,
            "student_behaviors": dict(self.student_behaviors),
            "teacher_behaviors": dict(self.teacher_behaviors),
        }


def to_engine_frame(record: ObservationRecord) -> EngineFrame:
    """Convert one observation record into engine fields.

    Behaviour counts default to ``None`` for anything the channel did not report.
    A label that *was* reported with count 0 stays 0 — the detector or model
    looked and found none, which is a real measurement.
    """

    counts = record.label_counts or {}
    present = set(counts) | set(record.labels)

    student: dict[str, int | None] = {key: None for key in ENGINE_STUDENT_BEHAVIORS}
    teacher: dict[str, bool | None] = {key: None for key in ENGINE_TEACHER_BEHAVIORS}
    unsupported: list[str] = []

    for label in sorted(present):
        if label in LABEL_TO_STUDENT_BEHAVIOR:
            target = LABEL_TO_STUDENT_BEHAVIOR[label]
            value = counts.get(label)
            # ``labels`` may name a behaviour without a count (older records);
            # in that case the presence is real but the number is not.
            student[target] = None if value is None else int(value)
        elif label in LABEL_TO_TEACHER_BEHAVIOR:
            target = LABEL_TO_TEACHER_BEHAVIOR[label]
            value = counts.get(label)
            # A teacher flag is a presence question, not a headcount: "was the
            # teacher seen patrolling" is answered by a positive count.
            teacher[target] = None if value is None else value > 0
        elif label in UNSUPPORTED_LABELS:
            unsupported.append(label)

    unsourced = [
        key for key in ENGINE_STUDENT_BEHAVIORS
        if key not in LABEL_TO_STUDENT_BEHAVIOR.values()
    ]

    return EngineFrame(
        visible_student_count=record.visible_person_count,
        student_behaviors=student,
        teacher_behaviors=teacher,
        unsupported_labels=unsupported,
        unsourced_fields=unsourced,
    )


def summarize_gaps(records: list[ObservationRecord]) -> list[str]:
    """Human-readable statement of what this channel cannot support.

    Returned as report limitations rather than left implicit, because a reader
    looking at "focus: 暂无数据" needs to know whether the camera missed it or the
    vocabulary never had it.
    """

    notes: list[str] = []
    if not records:
        return ["no observation record was produced"]

    first = to_engine_frame(records[0])
    if first.unsourced_fields:
        notes.append(
            "this perception channel provides no source for engine fields "
            f"{first.unsourced_fields}; they remain unknown (not zero)"
        )
    unsupported = sorted({label for record in records
                          for label in to_engine_frame(record).unsupported_labels})
    if unsupported:
        notes.append(
            f"labels {unsupported} have no engine field and were not converted"
        )
    if all(record.visible_person_count is None for record in records):
        notes.append(
            "no visible person count was reported, so every rate has no denominator "
            "and stays unknown"
        )
    return notes
