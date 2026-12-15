import json
from pathlib import Path

from packages.evidence_engine.metrics import aggregate_metric, evaluate_rubric, frame_metrics

ROOT = Path(__file__).resolve().parents[3]
IMAGE_FIXTURE = ROOT / "fixtures" / "structured" / "image-demo.json"


def _image_payload() -> dict:
    return json.loads(IMAGE_FIXTURE.read_text(encoding="utf-8"))


def test_frame_metrics_are_bounded_or_unknown():
    payload = _image_payload()

    values = frame_metrics(
        payload["frames"][0], payload["courseInfo"]["studentCount"], mode="image"
    )

    assert all(value is None or 0 <= value <= 100 for value in values.values())


def test_overlapping_behaviors_use_visible_student_lower_bounds():
    payload = _image_payload()

    values = frame_metrics(payload["frames"][0], fallback_total=24, mode="image")

    assert values["participation"] == round(5 / 18 * 100, 1)
    assert values["interaction"] == round(2 / 18 * 100, 1)


def test_model_confidence_never_weights_metric_aggregation():
    frames = [
        {
            "metrics": {"focus": 100.0},
            "confidence": 0.99,
            "observationDurationSeconds": 1.0,
        },
        {
            "metrics": {"focus": 0.0},
            "confidence": 0.01,
            "observationDurationSeconds": 1.0,
        },
    ]

    assert aggregate_metric(frames, "focus") == 50.0


def test_sourced_rubric_controls_score_weights_and_alert_targets():
    metrics = {
        "focus": 82.0,
        "participation": 40.0,
        "interaction": 15.0,
        "teacherGuidance": 70.0,
        "teachingRhythm": 60.0,
        "podiumShare": 61.5,
    }
    rubric = {
        "name": "Synthetic rubric",
        "version": "1.0",
        "source": "fixtures/rubric-v1",
        "weights": {
            "focus": 1,
            "participation": 0,
            "interaction": 0,
            "teacherGuidance": 0,
            "teachingRhythm": 0,
        },
        # 键名必须与 ``packages/contracts/rubric.py::RubricTarget`` 一致（minimum/maximum）。
        # 这里曾写成 {"min": ...}/{"max": ...}：生产链路走契约、产出 minimum/maximum，
        # 而旧实现读的也是 min/max，于是区间判定永远不触发、missedTargets 永远为空，
        # 偏偏因为测试输入和实现错在同一处，这一路一直显示为通过。
        "targets": {
            "interaction": {"minimum": 20},
            "podiumShare": {"maximum": 60},
        },
    }

    result = evaluate_rubric(metrics, rubric)

    assert result["overall"] == metrics["focus"]
    assert result["source"] == "fixtures/rubric-v1"
    assert result["missedTargets"] == ["interaction", "podiumShare"]


def test_unobserved_behavior_counts_yield_null_not_zero():
    """?????????????? null?????? null ??? 0%?

    ???????????????????? 0?0 ??????? 0%???
    ????????? 0??????????null ????????????
    """

    frame = {
        "visible_student_count": 30,
        "student_behaviors": {
            "focused": None,
            "head_down_reading_or_writing": None,
            "hand_raised": None,
            "discussion": None,
            "distracted": None,
        },
        "teacher_behaviors": {
            "teaching": True,
            "blackboard_writing": False,
            "patrolling": False,
            "questioning": False,
            "organizing_discussion": False,
            "guiding_students": False,
            "using_slides": True,
        },
    }

    values = frame_metrics(frame, fallback_total=0, mode="image")

    assert values["focus"] is None
    assert values["participation"] is None
    assert values["interaction"] is None
    assert values["abnormalRate"] is None
    # 教师指导这一项这里明确给出的是 False（观察到了、且确实没有指导），
    # 不是「没观测」。image 模式不产生基于时长的 0 分，所以仍是 None。
    assert values["teacherGuidance"] is None


# --- 以下四条是 2026-11 修复的防回归用例，每条对应一个曾经静默失效的缺陷 ---


def _frame(teacher: dict, *, visible: int = 30) -> dict:
    return {
        "visible_student_count": visible,
        "student_behaviors": {
            "focused": 20,
            "head_down_reading_or_writing": 5,
            "hand_raised": 2,
            "discussion": 1,
            "distracted": 0,
        },
        "teacher_behaviors": teacher,
    }


def test_missing_teacher_guidance_is_null_not_zero():
    """教师行为字段整块缺失时必须返回 None，而不是判成最低分 0。

    旧实现是 ``100.0 if observed else (0.0 if mode == "video" else None)``，
    把「模型说没有」和「模型什么都没说」合并成同一个 else 分支。video 模式下，
    字段缺失会被判成 0 分，再经 evaluate_rubric 加权计入总分——等于凭缺失证据出结论，
    与本项目 ``unknownValuePolicy: null-not-zero`` 的主张直接冲突。
    """
    values = frame_metrics(_frame({}), fallback_total=30, mode="video")

    assert values["teacherGuidance"] is None


def test_explicitly_absent_teacher_guidance_scores_zero_in_video_mode():
    """观察到了教师、且明确没有指导，video 模式下才允许是 0 分。"""
    values = frame_metrics(
        _frame({"patrolling": False, "guiding_students": False}),
        fallback_total=30,
        mode="video",
    )

    assert values["teacherGuidance"] == 0.0


def test_teacher_guidance_null_flag_is_treated_as_unobserved():
    """字段存在但值为 null，同样属于「未观测」，不能降级成 False。"""
    values = frame_metrics(
        _frame({"patrolling": None, "guiding_students": None}),
        fallback_total=30,
        mode="video",
    )

    assert values["teacherGuidance"] is None


def test_zero_observation_duration_does_not_gain_weight():
    """0 秒时长的帧权重必须是 0，不能被 ``or 1.0`` 抬成 1。

    旧实现 ``float(frame.get(...) or 1.0)`` 同时吞掉 None 与 0，于是同一份证据
    在不同调用路径下可能得到不同聚合值，破坏「同一输入必得同一输出」。
    """
    frames = [
        {"metrics": {"focus": 100.0}, "observationDurationSeconds": 0.0},
        {"metrics": {"focus": 0.0}, "observationDurationSeconds": 2.0},
    ]

    # 0 秒那一帧被排除，只剩一帧，聚合值就是它自身的 0.0
    assert aggregate_metric(frames, "focus") == 0.0


def test_aggregate_without_duration_falls_back_to_unit_weight():
    """时长字段缺失时按单位权重计入，而不是把该帧丢掉或判 0。"""
    frames = [
        {"metrics": {"focus": 100.0}},
        {"metrics": {"focus": 0.0}, "observationDurationSeconds": 1.0},
    ]

    assert aggregate_metric(frames, "focus") == 50.0
