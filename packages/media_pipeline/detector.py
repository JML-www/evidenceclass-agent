"""Detector-agnostic object detection, so the perception channel is swappable.

Why a protocol instead of a YOLO wrapper
----------------------------------------
The weights will change.  Today it may be a CrowdHuman person detector, tomorrow
a classroom-behaviour model, next week a different YOLO version entirely.  If the
graph knew about `ultralytics` or about yolov7's `attempt_load`, every swap would
be a code change in the pipeline.

So this module defines the smallest thing a detector must do — take image bytes,
return boxes with class names and confidences — and provides:

* ``CallableDetector``  — wrap *any* function.  This is the escape hatch: a new
  model needs one lambda, not a patch to the pipeline.
* ``UltralyticsDetector`` — the common case, imported lazily so the dependency
  stays optional.

Coverage is deliberately split from this module: a detector says *what* it found,
never whether that counts as a valid classroom observation.  That mapping lives in
``detector_backend`` where the six-label vocabulary is enforced.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


class DetectorUnavailableError(RuntimeError):
    """Raised when a detector cannot be constructed, with an actionable hint."""

    code = "DETECTOR_UNAVAILABLE"


@dataclass(frozen=True)
class Detection:
    """One detected box.

    Coordinates are normalised to ``0..1`` so the value does not depend on the
    source resolution — a frame downscaled for inference and the original frame
    then describe the same box.
    """

    class_name: str
    confidence: float
    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self) -> None:
        if not self.class_name.strip():
            raise ValueError("detection class_name must be non-empty")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError("detection confidence must be within 0..1")
        for name, value in (
            ("x1", self.x1),
            ("y1", self.y1),
            ("x2", self.x2),
            ("y2", self.y2),
        ):
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"detection {name} must be within 0..1")
        if self.x2 < self.x1 or self.y2 < self.y1:
            raise ValueError("detection box must satisfy x2 >= x1 and y2 >= y1")


class ObjectDetector(Protocol):
    """What every detector must provide."""

    name: str
    class_names: tuple[str, ...]

    def detect(self, image: bytes) -> list[Detection]: ...


def decode_image_reference(reference: str) -> bytes:
    """Turn a media reference into bytes.

    Two forms are accepted because the two callers differ: the graph passes
    whatever the worker stored (``data:`` URI for inline frames, or a local path
    during development).  An unsupported form raises instead of returning empty
    bytes — an empty image silently becomes "zero people detected", which is the
    most misleading answer a detector can give.
    """

    if reference.startswith("data:"):
        header, _, payload = reference.partition(",")
        if ";base64" not in header:
            raise ValueError("only base64 data URIs are supported")
        try:
            return base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("data URI payload is not valid base64") from exc
    path = Path(reference)
    if not path.exists():
        raise ValueError(f"image reference does not exist: {reference}")
    return path.read_bytes()


class CallableDetector:
    """Adapt an arbitrary detection function to :class:`ObjectDetector`.

    The callable receives image bytes and returns either :class:`Detection`
    objects or plain dicts with the same fields.  Wrapping the user's own
    inference code this way means a new model — including a yolov7 build with a
    bespoke preprocessing step — needs no change to this repository.
    """

    def __init__(
        self,
        detect: Callable[[bytes], Sequence[Detection | dict[str, Any]]],
        *,
        name: str,
        class_names: Sequence[str] = (),
    ) -> None:
        if not name.strip():
            raise ValueError("detector name must be non-empty")
        self._detect = detect
        self.name = name
        self.class_names = tuple(class_names)

    def detect(self, image: bytes) -> list[Detection]:
        raw = self._detect(image)
        detections: list[Detection] = []
        for item in raw:
            detections.append(item if isinstance(item, Detection) else Detection(**item))
        return detections


class UltralyticsDetector:
    """Detector backed by the ``ultralytics`` package (optional dependency).

    Imported lazily: ``ultralytics`` pulls in torch and a fair amount of tooling,
    and the graph must stay importable on a machine that only runs the
    deterministic engine.
    """

    def __init__(
        self,
        weights: str | Path,
        *,
        confidence_threshold: float = 0.25,
        image_size: int = 640,
        device: str | None = None,
        name: str | None = None,
    ) -> None:
        try:
            from ultralytics import YOLO  # noqa: PLC0415 - optional dependency
        except ImportError as exc:  # pragma: no cover - depends on the machine
            raise DetectorUnavailableError(
                "ultralytics 未安装，无法加载 .pt 检测权重。"
                "请执行 pip install ultralytics，"
                "或改用 CallableDetector 包装你已有的推理代码。"
            ) from exc

        weights_path = Path(weights)
        if not weights_path.exists():
            raise DetectorUnavailableError(f"detector weights not found: {weights_path}")

        self._model = YOLO(str(weights_path))
        self._threshold = confidence_threshold
        self._image_size = image_size
        self._device = device
        self.name = name or f"ultralytics:{weights_path.stem}"
        names = getattr(self._model, "names", {}) or {}
        self.class_names = tuple(str(names[key]) for key in sorted(names))

    def detect(self, image: bytes) -> list[Detection]:
        import cv2  # noqa: PLC0415 - ships with ultralytics, lazy for the same reason
        import numpy as np  # noqa: PLC0415

        buffer = np.frombuffer(image, dtype=np.uint8)
        decoded = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        if decoded is None:
            raise ValueError("image bytes could not be decoded")
        height, width = decoded.shape[:2]

        kwargs: dict[str, Any] = {
            "source": decoded,
            "verbose": False,
            "conf": self._threshold,
            "imgsz": self._image_size,
        }
        if self._device:
            kwargs["device"] = self._device
        result = self._model.predict(**kwargs)[0]

        names = getattr(result, "names", {}) or {}
        detections: list[Detection] = []
        for box in result.boxes:
            x1, y1, x2, y2 = (float(value) for value in box.xyxy[0].tolist())
            detections.append(
                Detection(
                    class_name=str(names.get(int(box.cls[0].item()), "unknown")),
                    confidence=float(box.conf[0].item()),
                    x1=max(0.0, min(1.0, x1 / width)),
                    y1=max(0.0, min(1.0, y1 / height)),
                    x2=max(0.0, min(1.0, x2 / width)),
                    y2=max(0.0, min(1.0, y2 / height)),
                )
            )
        return detections
