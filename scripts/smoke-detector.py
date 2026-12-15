"""Run a real detector checkpoint through the perception channel.

Why this exists
---------------
``smoke-model.py`` covers the model gateway.  This covers the other channel: a
YOLO checkpoint producing counts that obey the same evidence contract.  Having
both scripts means "the pipeline works" can be checked in two commands instead of
by running a full job and reading logs.

Two loaders are tried in order:

1. ``ultralytics`` — if installed, this is the shortest path and it also covers
   the newer ``yolo26``-style checkpoints.
2. a local yolov7 checkout — ``--yolov7-repo`` plus ``--weights``.  yolov7
   checkpoints carry pickled model objects, so they need
   ``torch.load(..., weights_only=False)``; that is why they cannot be loaded by
   the ultralytics path even when both are installed.

Usage
-----
    .venv\\Scripts\\python.exe scripts\\smoke-detector.py \\
        --weights "..\\yolov7\\YOLOv7\\runs\\train\\CrowdHumanYOLOv7\\exp\\weights\\best.pt" \\
        --yolov7-repo "..\\yolov7\\YOLOv7" \\
        --image "runs\\_archive\\stage5-visual-trials\\trial_01.png"
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.agent_runtime.detector_backend import (  # noqa: E402
    LabelMapping,
    build_detector_backend,
)
from packages.agent_runtime.perception_tools import ObserveFramesRequest  # noqa: E402
from packages.media_pipeline.detector import (  # noqa: E402
    CallableDetector,
    Detection,
    DetectorUnavailableError,
    UltralyticsDetector,
)


def _v7_detector(weights: Path, repo: Path, *, confidence: float, image_size: int):
    """Build a ``CallableDetector`` around a local yolov7 checkout."""

    if not repo.exists():
        raise DetectorUnavailableError(f"yolov7 repository not found: {repo}")

    # Check the layout before importing.  A checkout that has ``runs/`` but no
    # ``models/`` is common (weights are copied, source is not), and the raw
    # ImportError from that state says only "No module named 'models'" — which
    # sends the reader looking in the wrong place.  Name the missing file instead.
    experimental = repo / "models" / "experimental.py"
    if not experimental.exists():
        raise DetectorUnavailableError(
            f"{repo} 不是完整的 yolov7 源码目录：缺少 {experimental}。"
            "请把 yolov7 官方仓库（含 models/、utils/、cfg/）指向 --yolov7-repo；"
            "若只有权重文件，请改用 ultralytics，或用 CallableDetector 包装你自己的推理函数。"
        )

    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))

    import cv2
    import numpy as np
    import torch

    try:
        from models.experimental import attempt_load  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 - surface the real reason
        raise DetectorUnavailableError(
            f"无法从 {repo} 导入 yolov7 的 attempt_load：{type(exc).__name__}: {exc}"
        ) from exc

    # yolov7 checkpoints pickle their own model classes, so ``weights_only=True``
    # (the torch 2.6+ default) refuses them.  The file is a local checkpoint the
    # operator supplied, which is the situation where that flag is safe to relax.
    model = attempt_load(str(weights), map_location="cpu")
    model.eval()

    names = getattr(model, "names", {}) or {}

    def detect(image: bytes) -> list[Detection]:
        buffer = np.frombuffer(image, dtype=np.uint8)
        array = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        if array is None:
            raise ValueError("image bytes could not be decoded")
        height, width = array.shape[:2]

        # yolov7's canonical preprocessing: BGR -> RGB, /255, HWC -> CHW.
        rgb = array[:, :, ::-1].transpose(2, 0, 1)
        tensor = np.ascontiguousarray(rgb)
        tensor = torch.from_numpy(tensor).float().div(255.0).unsqueeze(0)
        if image_size and image_size != max(width, height):
            tensor = torch.nn.functional.interpolate(
                tensor, size=(image_size, image_size), mode="bilinear", align_corners=False
            )

        with torch.no_grad():
            prediction = model(tensor)[0]

        # Rows: x1, y1, x2, y2, objectness, class scores...
        detections: list[Detection] = []
        for row in prediction:
            if float(row[4]) < confidence:
                continue
            scores = row[5:]
            class_index = int(torch.argmax(scores).item()) if scores.numel() else 0
            score = float(scores[class_index].item()) if scores.numel() else float(row[4])
            if score < confidence:
                continue
            x1, y1, x2, y2 = (float(value) for value in row[:4].tolist())
            detections.append(
                Detection(
                    class_name=str(names.get(class_index, f"class-{class_index}")),
                    confidence=max(0.0, min(1.0, score)),
                    x1=max(0.0, min(1.0, x1 / width)),
                    y1=max(0.0, min(1.0, y1 / height)),
                    x2=max(0.0, min(1.0, x2 / width)),
                    y2=max(0.0, min(1.0, y2 / height)),
                )
            )
        return detections

    return CallableDetector(
        detect,
        name=f"yolov7:{weights.stem}",
        class_names=[str(names[key]) for key in sorted(names)],
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--yolov7-repo", default="")
    parser.add_argument("--confidence", type=float, default=0.25)
    parser.add_argument("--image-size", type=int, default=640)
    parser.add_argument(
        "--person-classes",
        default="",
        help="comma separated class names counted as 'a person is visible'",
    )
    parser.add_argument(
        "--labels",
        default="",
        help="comma separated class=label pairs, e.g. raise_hand=raise_hand",
    )
    args = parser.parse_args(argv)

    weights = Path(args.weights)
    image_path = Path(args.image)
    if not image_path.exists():
        print(f"image not found: {image_path}")
        return 2

    try:
        if args.yolov7_repo:
            detector: Any = _v7_detector(
                weights,
                Path(args.yolov7_repo),
                confidence=args.confidence,
                image_size=args.image_size,
            )
        else:
            detector = UltralyticsDetector(
                weights, confidence_threshold=args.confidence, image_size=args.image_size
            )
    except DetectorUnavailableError as exc:
        print(f"detector unavailable: {exc}")
        return 2

    person_classes = frozenset(
        item.strip() for item in args.person_classes.split(",") if item.strip()
    )
    label_for_class = {}
    for pair in (item for item in args.labels.split(",") if "=" in item):
        class_name, _, target = pair.partition("=")
        label_for_class[class_name.strip()] = target.strip()

    mapping = LabelMapping(label_for_class=label_for_class, person_classes=person_classes)
    backend = build_detector_backend(detector, mapping)

    print(f"detector      : {detector.name}")
    print(f"class names   : {list(detector.class_names)}")
    print(f"person classes: {sorted(person_classes) or '(none)'}")
    print(f"label mapping : {label_for_class or '(counts only)'}")
    print()

    started = time.perf_counter()
    result = backend.observe_frames(
        ObserveFramesRequest(frames=[(str(image_path), 0)], instruction="")
    )
    elapsed = time.perf_counter() - started

    if not result.observed:
        print("no observation produced")
        for item in result.limitations[:5]:
            print(f"  - {item}")
        return 1

    record = result.observations[0]
    print(f"latency          : {elapsed:.2f}s")
    print(f"visible_person   : {record.visible_person_count}")
    print(f"labels present   : {record.labels or '(none)'}")
    print(f"label counts     : {record.label_counts or '(none)'}")
    print(f"asset ref        : {record.asset_ref}")
    print()
    for item in record.limitations:
        print(f"  caveat: {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
