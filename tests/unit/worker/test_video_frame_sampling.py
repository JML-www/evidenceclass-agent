"""回归测试：视频素材必须先抽帧，再交给视觉模型。

修复前的 bug：worker 把整段视频编码成 ``data:video/mp4;base64,...`` 直接送给
transformers 的图片处理器，任务会在跑完所有步骤之后带着一个
「Incorrect image source」的 ValueError 失败——错误信息完全指不到真正的原因。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from apps.worker.runtime import (
    MAX_VIDEO_FRAME_SAMPLE_COUNT,
    MIN_VIDEO_FRAME_SAMPLE_COUNT,
    RuntimeWorker,
    _adaptive_frame_count,
    _perception_payload,
)

ROOT = Path(__file__).resolve().parents[3]
FFMPEG = ROOT / ".media-runtime" / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")


def test_image_source_stays_a_single_data_uri():
    """图片不走抽帧，直接编码成 data URI。"""

    refs, timestamp = RuntimeWorker._source_frames(
        raw=b"\x89PNG\r\n\x1a\nnot-a-real-png",
        asset_mime="image/png",
        asset_id=uuid4(),
    )

    assert len(refs) == 1
    assert refs[0].startswith("data:image/png;base64,")
    assert timestamp == 0


def _make_video(target_dir: Path) -> Path:
    """用 ffmpeg 造一小段测试视频（合成图案，不含任何真实课堂画面）。"""

    target = target_dir / "sample.mp4"
    subprocess.run(
        [
            str(FFMPEG),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=160x120:rate=5",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(target),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    return target


@pytest.mark.skipif(not FFMPEG.is_file(), reason="需要 .media-runtime/bin/ffmpeg.exe")
def test_video_source_is_sampled_into_png_frames(tmp_path):
    """视频必须被拆成若干张 PNG 帧，绝不能出现 data:video/... 的引用。"""

    video = _make_video(tmp_path)

    refs, timestamp = RuntimeWorker._source_frames(
        raw=video.read_bytes(), asset_mime="video/mp4", asset_id=uuid4()
    )

    assert len(refs) == MIN_VIDEO_FRAME_SAMPLE_COUNT
    for ref in refs:
        assert ref.startswith("data:image/png;base64,"), "视频帧必须以 PNG 图片形式送入模型"
        assert not ref.startswith("data:video/"), "整段视频不是合法的图片引用"
    assert timestamp >= 0


@pytest.mark.skipif(not FFMPEG.is_file(), reason="需要 .media-runtime/bin/ffmpeg.exe")
def test_sampled_frames_are_real_png_bytes(tmp_path):
    """抽出的确实是 PNG 字节，而不是空内容或错误输出。"""

    import base64

    video = _make_video(tmp_path)
    refs, _ = RuntimeWorker._source_frames(
        raw=video.read_bytes(), asset_mime="video/mp4", asset_id=uuid4()
    )

    for ref in refs:
        payload = base64.b64decode(ref.split(",", 1)[1])
        assert payload.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(payload) > 100, "抽到的帧不应是空图"


def test_frame_count_scales_with_duration():
    """抽帧密度按时长自适应：短片段用下限，长课被上限截住。"""

    assert _adaptive_frame_count(0) == MIN_VIDEO_FRAME_SAMPLE_COUNT
    assert _adaptive_frame_count(30) == MIN_VIDEO_FRAME_SAMPLE_COUNT
    # 每约 90 秒补一帧
    assert _adaptive_frame_count(10 * 60) > MIN_VIDEO_FRAME_SAMPLE_COUNT
    # 一节 45 分钟的课也不能抽到上限之外，否则一次分析会拖很久
    assert _adaptive_frame_count(45 * 60) == MAX_VIDEO_FRAME_SAMPLE_COUNT
    assert _adaptive_frame_count(10 ** 6) == MAX_VIDEO_FRAME_SAMPLE_COUNT


def _observation(frame_id: str, facts: list[str], confidence: float | None = None):
    from packages.model_gateway.contracts import (
        TeacherObservation,
        VisionObservation,
    )

    return VisionObservation(
        frame_id=frame_id,
        visible_student_count=10,
        focused=3,
        head_down_reading_or_writing=4,
        hand_raised=1,
        discussion=0,
        distracted=0,
        teacher=TeacherObservation(
            teaching=True,
            blackboard_writing=False,
            patrolling=False,
            questioning=None,
            organizing_discussion=None,
            guiding_students=False,
            using_slides=True,
        ),
        evidence=facts,
        limitations=["Cannot infer student identity"],
        confidence=confidence,
    )


def test_multi_frame_payload_keeps_per_frame_timestamps():
    """多帧观察必须各自带上自己的秒数。

    修复前的 bug：``_perception_payload`` 只接受单帧，且把 ``time`` 写成标签
    ``"current image"``；证据引擎的 ``time_to_seconds`` 对标签一律返回 None，
    于是每条证据的时间戳都是空的，界面上无法定位到视频里的任何位置。
    """

    payload = _perception_payload(
        mode="video",
        course_name="测试课",
        asset_name="demo.mp4",
        observations=[
            (_observation("1", ["Teacher writes on the blackboard"]), 0.0),
            (_observation("2", ["Students raise hands"]), 12.5),
            (_observation("3", ["Students discuss in pairs"]), 25.0),
        ],
        regions=[],
    )

    times = [frame["time"] for frame in payload["frames"]]
    assert times == [0.0, 12.5, 25.0], "每帧必须带上自己的秒数，否则证据无法定位"


def test_evidence_from_multi_frame_payload_is_locatable():
    """端到端：多帧 payload → 证据引擎 → 每条证据都带时间戳。"""

    from packages.evidence_engine import EvidenceEngineService

    payload = _perception_payload(
        mode="video",
        course_name="测试课",
        asset_name="demo.mp4",
        observations=[
            (_observation("1", ["Teacher writes on the blackboard"]), 4.0),
            (_observation("2", ["Students raise hands"]), 40.0),
        ],
        regions=[],
    )

    evidence = EvidenceEngineService().analyze_payload(payload)["evidence"]

    assert evidence, "应当产出证据"
    assert all(
        item["timestamp_start_sec"] is not None for item in evidence
    ), "每条证据都必须能定位到视频位置"
    assert {item["timestamp_start_sec"] for item in evidence} == {4.0, 40.0}


def test_missing_confidence_stays_none_instead_of_zero():
    """模型没给置信度时应当是 None（未提供），不能伪造成 0.0。"""

    payload = _perception_payload(
        mode="video",
        course_name="测试课",
        asset_name="demo.mp4",
        observations=[(_observation("1", ["Teacher stands at the front"]), 8.0)],
        regions=[],
    )

    assert payload["frames"][0]["confidence"] is None
