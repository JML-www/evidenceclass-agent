"""Shared presentation-only helpers."""

from __future__ import annotations

from typing import Any

#: 指标键 → 中文名。渲染层唯一的一份，避免三个渲染器各写一套译名。
#:
#: 这些名字刻意保留「覆盖下界」「观察率」这类限定词：它们说的是方法边界，
#: 不是修辞。去掉限定词会让一个下界看起来像精确比例。
METRIC_LABELS: dict[str, str] = {
    "focus": "可见专注比例",
    "participation": "可见参与覆盖下界",
    "interaction": "可见互动覆盖下界",
    "teacherGuidance": "教师指导观察率",
    "abnormalRate": "需关注行为覆盖下界",
}


def metric_label(key: str) -> str:
    """取指标中文名；未登记的键原样返回，便于第一时间发现遗漏。"""

    return METRIC_LABELS.get(key, key)


def display_value(value: Any, suffix: str = "") -> str:
    if value is None:
        # 「未知」而不是 0：分母缺失时指标是算不出来，不是算出来为零。
        return "未知"
    if isinstance(value, float):
        return f"{value:.1f}{suffix}"
    return f"{value}{suffix}"
