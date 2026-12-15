"""Plain Markdown report renderer（中文版）。"""

from __future__ import annotations

from typing import Any

from .common import display_value, metric_label


def render_markdown(result: dict[str, Any]) -> str:
    """Render a readable report from canonical values only."""
    mode_label = "视频（多帧抽样）" if result["analysisMode"] == "video" else "图片（单帧）"
    lines = [
        "# 课堂证据分析报告",
        "",
        f"- 任务：`{result['taskId']}`",
        f"- 分析模式：{mode_label}（`{result['analysisMode']}`）",
        "- 测量边界：只陈述描述性观察，不主张识别准确率与教学效果",
        "",
        "## 描述性指标",
        "",
        "| 指标 | 取值 |",
        "|---|---:|",
    ]
    for key, value in result["summary"]["metrics"].items():
        lines.append(f"| {metric_label(key)} | {display_value(value, '%')} |")
    lines.extend(
        [
            "",
            f"综合指数：{display_value(result['summary']['overall'])}"
            "（未提供评价量表时不合成总分）",
            "",
            "## 证据台账",
            "",
        ]
    )
    if result["evidence"]:
        for item in result["evidence"]:
            lines.append(
                f"- **{item['evidence_id']}**（{item['source_ref']}）：{item['fact']}"
            )
    else:
        lines.append("- 本次没有产生可用证据。")
    lines.extend(["", "## 改进行动与复测", ""])
    if result["actions"]:
        for action in result["actions"]:
            current = display_value(action["currentValue"], "%")
            lines.append(
                f"- **{action['actionId']} · {metric_label(action['metricKey'])}（{current}）**："
                f"{action['suggestion']}复测方式：{action['retest']}"
            )
    else:
        lines.append("- 本次没有可执行建议（可算指标不足）。")
    return "\n".join(lines) + "\n"
