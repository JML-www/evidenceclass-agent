"""The detector channel must be swappable, and must not invent behaviour labels.

Two things are pinned here, because both are easy to get subtly wrong:

* **swappability** — the pipeline must not know whether the detector is
  ultralytics, a hand-written yolov7 wrapper, or a stub.  Every test below uses a
  fake detector, which is the proof.
* **no invented labels** — a person detector that cannot see behaviours must
  produce counts only.  If a mapping is wrong, the label vocabulary check rejects
  it at construction, not at report time.
"""

import base64

import pytest

from packages.agent_runtime.detector_backend import (
    DetectorObservationBackend,
    LabelMapping,
    build_detector_backend,
)
from packages.agent_runtime.perception_tools import ObserveFramesRequest
from packages.media_pipeline.detector import (
    CallableDetector,
    Detection,
    DetectorUnavailableError,
    UltralyticsDetector,
    decode_image_reference,
)

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB/AH3"
    "w1nJAAAAAElFTkSuQmCC"
)


def _data_uri(payload: bytes = PNG_BYTES) -> str:
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


class _FakeDetector:
    """Minimal ObjectDetector; returns whatever it was told to return."""

    def __init__(self, detections, *, class_names=("full body", "raise_hand")):
        self.name = "fake-yolo"
        self.class_names = tuple(class_names)
        self._detections = detections
        self.calls = 0

    def detect(self, image: bytes):
        self.calls += 1
        if isinstance(self._detections, Exception):
            raise self._detections
        return list(self._detections)


def _det(class_name: str, confidence: float = 0.9) -> Detection:
    return Detection(
        class_name=class_name,
        confidence=confidence,
        x1=0.1,
        y1=0.1,
        x2=0.3,
        y2=0.4,
    )


# --------------------------------------------------------------------------- #
# decoding
# --------------------------------------------------------------------------- #
def test_data_uri_is_decoded():
    assert decode_image_reference(_data_uri()) == PNG_BYTES


def test_missing_path_raises_rather_than_returning_empty_bytes():
    """Empty bytes would become 'zero people detected' — the most misleading answer."""

    with pytest.raises(ValueError, match="does not exist"):
        decode_image_reference("no-such-frame.png")


def test_non_base64_data_uri_is_rejected():
    with pytest.raises(ValueError, match="base64"):
        decode_image_reference("data:image/png,notbase64")


# --------------------------------------------------------------------------- #
# label mapping
# --------------------------------------------------------------------------- #
def test_mapping_rejects_labels_outside_the_closed_vocabulary():
    with pytest.raises(ValueError, match="not in the six-label vocabulary"):
        LabelMapping(label_for_class={"head": "looking_around"}).validate()


def test_mapping_rejects_a_class_that_is_both_person_and_behaviour():
    """Double counting the same box would inflate both figures."""

    with pytest.raises(ValueError, match="both as person and as label"):
        LabelMapping(
            label_for_class={"full body": "standing"},
            person_classes=frozenset({"full body"}),
        ).validate()


# --------------------------------------------------------------------------- #
# counts-only channel (the current CrowdHuman weights)
# --------------------------------------------------------------------------- #
def test_counts_only_mapping_never_emits_behaviour_labels():
    detector = _FakeDetector([_det("full body"), _det("full body")])
    backend = build_detector_backend(
        detector, LabelMapping.counts_only(frozenset({"full body"}))
    )

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    assert result.observed is True
    record = result.observations[0]
    assert record.labels == []
    assert record.visible_person_count == 2
    assert record.label_counts == {}


def test_detector_that_found_nothing_still_counts_as_looking():
    """Zero detections is an observation; the frame is not 'not observed'."""

    backend = build_detector_backend(
        _FakeDetector([]), LabelMapping.counts_only(frozenset({"full body"}))
    )

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    assert result.observed is True
    assert result.observations[0].visible_person_count == 0
    # The caveat must travel with the zero, or a miss reads as a fact.
    assert any("missed detection" in item for item in result.observations[0].limitations)


# --------------------------------------------------------------------------- #
# behaviour channel (what a retrained model would provide)
# --------------------------------------------------------------------------- #
def test_behaviour_classes_are_counted_and_zeroed_explicitly():
    mapping = LabelMapping(label_for_class={"raise_hand": "raise_hand", "stand": "standing"})
    backend = DetectorObservationBackend(
        _FakeDetector([_det("raise_hand"), _det("raise_hand"), _det("stand")]),
        mapping,
    )

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    record = result.observations[0]
    assert record.label_counts == {"raise_hand": 2, "standing": 1}
    assert sorted(record.labels) == ["raise_hand", "standing"]


def test_a_mapped_class_with_no_detection_reports_zero_not_absence():
    mapping = LabelMapping(label_for_class={"raise_hand": "raise_hand"})
    backend = DetectorObservationBackend(_FakeDetector([]), mapping)

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    record = result.observations[0]
    assert record.label_counts == {"raise_hand": 0}
    # ``labels`` means "present", so a zero must not appear there.
    assert record.labels == []


def test_unmapped_detector_class_is_reported_as_a_limitation():
    mapping = LabelMapping(label_for_class={"raise_hand": "raise_hand"})
    backend = DetectorObservationBackend(
        _FakeDetector([_det("raise_hand"), _det("mystery_class")]), mapping
    )

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    record = result.observations[0]
    assert "mystery_class" not in record.label_counts
    assert any("no label mapping" in item for item in record.limitations)


# --------------------------------------------------------------------------- #
# failure handling
# --------------------------------------------------------------------------- #
def test_failed_frame_is_skipped_with_its_reason_kept():
    backend = build_detector_backend(_FakeDetector(RuntimeError("cuda oom")))

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    assert result.observed is False
    assert any("cuda oom" in item for item in result.limitations)


def test_each_frame_is_detected_separately():
    detector = _FakeDetector([_det("full body")])
    backend = build_detector_backend(detector)

    result = backend.observe_frames(
        ObserveFramesRequest(
            frames=[(_data_uri(), 0), (_data_uri(), 1000)], instruction=""
        )
    )

    assert detector.calls == 2
    assert [record.timestamp_ms for record in result.observations] == [0, 1000]


def test_full_size_image_is_not_written_into_the_record():
    """A base64 blob in ``asset_ref`` would store a whole frame as text."""

    backend = build_detector_backend(_FakeDetector([_det("full body")]))

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    asset_ref = result.observations[0].asset_ref
    assert asset_ref.startswith("inline:image/png:")
    assert len(asset_ref) < 64


def test_audio_request_is_refused_with_a_reason():
    backend = build_detector_backend(_FakeDetector([]))

    from packages.agent_runtime.perception_tools import TranscribeAudioRequest

    result = backend.transcribe_audio(TranscribeAudioRequest(asset_ref="a.wav"))

    assert result.observed is False
    assert any("ASR" in item for item in result.limitations)


# --------------------------------------------------------------------------- #
# swappability
# --------------------------------------------------------------------------- #
def test_callable_detector_wraps_an_arbitrary_function():
    """This is the seam a yolov7 swap uses: one function, no pipeline change."""

    def my_inference(image: bytes):
        assert image == PNG_BYTES
        return [
            {
                "class_name": "full body",
                "confidence": 0.8,
                "x1": 0.0,
                "y1": 0.0,
                "x2": 0.5,
                "y2": 0.5,
            }
        ]

    detector = CallableDetector(my_inference, name="v7-local", class_names=["full body"])
    backend = build_detector_backend(detector, LabelMapping.counts_only(frozenset({"full body"})))

    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(_data_uri(), 0)], instruction="")
    )

    assert result.observations[0].visible_person_count == 1
    assert "v7-local" in result.backend


def test_ultralytics_missing_gives_an_actionable_error(tmp_path):
    """The optional dependency must fail with a next step, not an ImportError."""

    weights = tmp_path / "best.pt"
    weights.write_bytes(b"not a real checkpoint")

    with pytest.raises(DetectorUnavailableError, match="ultralytics"):
        UltralyticsDetector(weights)


# --------------------------------------------------------------------------- #
# closed loop: registry -> tool -> detector backend
# --------------------------------------------------------------------------- #
def test_detector_backend_is_reachable_through_the_tool_registry():
    """The graph only ever calls ``observe_frames`` on the registry.

    This asserts the swap point is real: replacing the VLM backend with a detector
    requires no change to the registry, the tool contract or the node.
    """

    from packages.agent_runtime.perception_tools import (
        ObserveFramesRequest,
        build_perception_registry,
    )

    detector = _FakeDetector([_det("full body"), _det("full body")])
    backend = build_detector_backend(
        detector, LabelMapping.counts_only(frozenset({"full body"}))
    )
    registry = build_perception_registry(backend)

    call = registry.invoke(
        "observe_frames",
        ObserveFramesRequest(
            workspace_id="ws-1", frames=[(_data_uri(), 0)], instruction=""
        ),
        workspace_id="ws-1",
    )

    output = call.output
    assert output.observed is True
    assert output.observations[0].visible_person_count == 2
    assert "fake-yolo" in output.backend


def test_registry_rejects_a_request_from_another_workspace():
    """The boundary is enforced by the registry, so the backend cannot be tricked."""

    from packages.agent_runtime.perception_tools import (
        ObserveFramesRequest,
        build_perception_registry,
    )
    from packages.agent_runtime.tools import ToolRegistryError

    registry = build_perception_registry(build_detector_backend(_FakeDetector([])))

    with pytest.raises(ToolRegistryError, match="workspace boundary"):
        registry.invoke(
            "observe_frames",
            ObserveFramesRequest(
                workspace_id="ws-A", frames=[(_data_uri(), 0)], instruction=""
            ),
            workspace_id="ws-B",
        )

