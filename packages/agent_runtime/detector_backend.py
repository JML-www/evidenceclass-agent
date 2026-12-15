"""Turn detector output into the six-label observation channel.

Why this is a separate layer from ``model_backends.ModelVisionBackend``
-----------------------------------------------------------------------
A detector and a vision-language model fail in different ways, and the whole
point of a second channel is that the failures are *not* correlated.  A detector
is deterministic given the same weights and threshold; it returns coordinates and
counts; it never explains itself.  A VLM returns prose, can hallucinate, and can
silently stop looking.

Keeping them as two backends behind one ``ObservationBackend`` protocol is what
lets the project make its central claim: *the source of an observation may be
heterogeneous, provided every source obeys the same evidence contract.*

The honesty rule this module implements
---------------------------------------
"Zero detections" and "not observed" are different states and must never be
collapsed:

* the detector ran on a frame and found nothing -> ``label_counts[x] = 0``, and a
  limitation states that this means "not detected by *this* model at *this*
  threshold", never "did not happen";
* the image could not be decoded or the model raised -> the frame produces no
  record at all, and the reason goes into ``limitations``.

A missed detection is therefore visible as a caveat rather than silently becoming
a zero, which is exactly what the metric layer needs to avoid inventing a
conclusion from a miss.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from packages.media_pipeline.detector import (
    Detection,
    ObjectDetector,
    decode_image_reference,
)
from packages.media_pipeline.vision import ALLOWED_LABELS

from .perception_tools import (
    ObservationRecord,
    ObserveFramesRequest,
    ObserveFramesResult,
    TranscribeAudioRequest,
    TranscribeAudioResult,
    display_media_ref,
)


@dataclass(frozen=True)
class LabelMapping:
    """How detector class names map onto the closed six-label vocabulary.

    The mapping is data, not code, because the weights will change.  Swapping the
    CrowdHuman person detector for a behaviour model should be a configuration
    edit, not a patch to this module.
    """

    #: detector class name -> one of ``ALLOWED_LABELS``
    label_for_class: Mapping[str, str] = field(default_factory=dict)
    #: classes that count as "a person is visible" for ``visible_person_count``
    person_classes: frozenset[str] = frozenset()

    @classmethod
    def counts_only(cls, person_classes: frozenset[str]) -> LabelMapping:
        """A detector that can only count people.

        This is the honest shape of the current CrowdHuman weights: they locate
        ``head`` / ``full body`` / ``visible body`` and nothing else.  Declaring
        that shape up front means the report says "this channel only counts", not
        "this channel found no behaviour".
        """

        return cls(label_for_class={}, person_classes=person_classes)

    def validate(self) -> None:
        unknown = sorted(set(self.label_for_class.values()) - set(ALLOWED_LABELS))
        if unknown:
            raise ValueError(
                f"label mapping targets {unknown} which are not in the six-label "
                f"vocabulary {list(ALLOWED_LABELS)}"
            )
        overlap = set(self.label_for_class) & set(self.person_classes)
        if overlap:
            # A class cannot be both "a person" and "a behaviour": the counts would
            # double-count the same box and inflate both figures.
            raise ValueError(
                f"classes {sorted(overlap)} are declared both as person and as label"
            )


class DetectorObservationBackend:
    """``ObservationBackend`` backed by an object detector."""

    def __init__(
        self,
        detector: ObjectDetector,
        mapping: LabelMapping,
        *,
        name: str | None = None,
    ) -> None:
        mapping.validate()
        self._detector = detector
        self._mapping = mapping
        self.name = name or f"detector:{detector.name}"

        declared = set(detector.class_names)
        if declared:
            # Warn-by-limitation rather than raise: a model may legitimately carry
            # extra classes the mapping ignores, and failing startup for that would
            # make every new checkpoint a code change again.
            self._undeclared = set(mapping.label_for_class) - declared
        else:
            self._undeclared = set()

    def observe_frames(self, request: ObserveFramesRequest) -> ObserveFramesResult:
        records: list[ObservationRecord] = []
        limitations: list[str] = []

        if self._undeclared:
            limitations.append(
                "label mapping names classes the detector does not declare: "
                f"{sorted(self._undeclared)}; those labels will always be 0"
            )

        for reference, timestamp_ms in request.frames:
            label = display_media_ref(reference)
            try:
                image = decode_image_reference(reference)
            except ValueError as exc:
                limitations.append(f"{label}@{timestamp_ms}: {exc}")
                continue
            try:
                detections = self._detector.detect(image)
            except Exception as exc:  # noqa: BLE001 - one bad frame must not void the run
                limitations.append(f"{label}@{timestamp_ms}: {type(exc).__name__}: {exc}")
                continue

            records.append(
                self._record(detections, label=label, timestamp_ms=timestamp_ms)
            )

        if not records and not limitations:
            limitations.append("no frame was supplied to the detector")

        return ObserveFramesResult(
            # True even when every count is zero: the detector did look.  That is
            # the difference between "looked and saw none" and "did not look".
            observed=bool(records),
            backend=self.name,
            observations=records,
            limitations=limitations,
        )

    def _record(
        self, detections: list[Detection], *, label: str, timestamp_ms: int
    ) -> ObservationRecord:
        per_class: dict[str, int] = {}
        for detection in detections:
            per_class[detection.class_name] = per_class.get(detection.class_name, 0) + 1

        counts: dict[str, int] = {}
        for class_name, target_label in self._mapping.label_for_class.items():
            # A class with no detections still yields an explicit 0, because the
            # detector was looking for it and did not find it.  That claim is worth
            # recording; it is the *absence of an observation* that must stay null.
            counts[target_label] = counts.get(target_label, 0) + per_class.get(class_name, 0)

        unmapped = sorted(set(per_class) - set(self._mapping.label_for_class)
                          - set(self._mapping.person_classes))
        frame_limitations = [
            "counts are detections by "
            f"{self._detector.name}; a missed detection is indistinguishable from a "
            "true zero at this threshold"
        ]
        if unmapped:
            frame_limitations.append(
                f"detector classes with no label mapping were ignored: {unmapped}"
            )

        person_count: int | None = None
        if self._mapping.person_classes:
            person_count = sum(
                per_class.get(class_name, 0) for class_name in self._mapping.person_classes
            )

        return ObservationRecord(
            asset_ref=label,
            timestamp_ms=timestamp_ms,
            # ``labels`` stays "what was actually present", matching the VLM path;
            # the zeros live in ``label_counts`` so a caller cannot mistake a
            # not-detected label for an observed behaviour.
            labels=[name for name, count in counts.items() if count > 0],
            label_counts=counts,
            visible_person_count=person_count,
            limitations=frame_limitations,
        )

    def transcribe_audio(self, request: TranscribeAudioRequest) -> TranscribeAudioResult:
        return TranscribeAudioResult(
            observed=False,
            backend=self.name,
            segments=[],
            limitations=[
                "a detector cannot transcribe audio; bind an ASR adapter for that"
            ],
        )


def build_detector_backend(
    detector: ObjectDetector,
    mapping: LabelMapping | None = None,
    **kwargs: Any,
) -> DetectorObservationBackend:
    """Convenience constructor with the count-only default.

    Defaulting to counts-only is deliberate: the common case in this repository is
    a person detector, and silently assuming it also reports behaviours would put
    behaviour labels into the evidence ledger that no model ever produced.
    """

    return DetectorObservationBackend(
        detector,
        mapping or LabelMapping.counts_only(frozenset()),
        **kwargs,
    )
