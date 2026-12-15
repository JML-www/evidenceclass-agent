"""Self-contained offline HTML renderer（中文版）。

约束（与 skill 的驾驶舱契约一致）：
* 单文件、离线可用、不引用任何图片（无 `<img>`、无 base64、无本地路径）；
* 只展示描述性指标与证据，不出现准确率/可靠性百分比；
* 三视口（1440/900/390）不重叠、不横向溢出。
"""

from __future__ import annotations

from html import escape
from typing import Any

from .common import display_value, metric_label


def render_html(result: dict[str, Any]) -> str:
    """Render a dependency-free dashboard that uses canonical result values."""
    metric_rows = "".join(
        "<tr><th>{}</th><td>{}</td></tr>".format(
            escape(metric_label(key)), escape(display_value(value, "%"))
        )
        for key, value in result["summary"]["metrics"].items()
    )
    evidence_items = (
        "".join(
            "<li><strong>{}</strong> <span class=\"ref\">{}</span><p>{}</p></li>".format(
                escape(item["evidence_id"]),
                escape(item["source_ref"]),
                escape(item["fact"]),
            )
            for item in result["evidence"]
        )
        or "<li>本次没有产生可用证据。</li>"
    )
    action_items = (
        "".join(
            "<li><strong>{} · {}（{}）</strong><p>{}</p>"
            '<p class="retest">复测：{}</p></li>'.format(
                escape(action["actionId"]),
                escape(metric_label(action["metricKey"])),
                escape(display_value(action["currentValue"], "%")),
                escape(action["suggestion"]),
                escape(action["retest"]),
            )
            for action in result["actions"]
        )
        or "<li>本次没有可执行建议（可算指标不足三条）。</li>"
    )
    mode = escape(result["analysisMode"])
    mode_label = "视频（多帧抽样）" if result["analysisMode"] == "video" else "图片（单帧）"
    task_id = escape(result["taskId"])
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>灵眸智课 · 课堂证据报告 {task_id}</title>
  <style>
    :root {{ color-scheme: light; }}
    body {{ font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
      max-width: 960px; margin: 2rem auto; padding: 0 1rem; color: #172033;
      line-height: 1.65; }}
    h1 {{ font-size: 1.5rem; margin-bottom: .4rem; }}
    h2 {{ font-size: 1.1rem; margin-top: 2rem; }}
    .meta {{ color: #5b6478; font-size: .9rem; }}
    .boundary {{ background: #fff5d6; border-left: 4px solid #c27a00;
      padding: .8rem; border-radius: 2px; font-size: .9rem; }}
    table {{ border-collapse: collapse; width: 100%; }}
    th, td {{ border-bottom: 1px solid #d8deea; padding: .55rem; text-align: left; }}
    th {{ font-weight: 500; color: #3d465c; }}
    td {{ text-align: right; font-variant-numeric: tabular-nums; }}
    ol {{ padding-left: 1.2rem; }}
    li {{ margin-bottom: .8rem; }}
    li p {{ margin: .2rem 0 0; }}
    .ref {{ color: #7c8494; font-size: .85rem; }}
    .retest {{ color: #3d465c; }}
    @media (max-width: 640px) {{
      body {{ margin: 1rem auto; }}
      th, td {{ padding: .45rem; font-size: .9rem; }}
    }}
  </style>
</head>
<body>
  <h1>课堂证据分析</h1>
  <p class="meta">任务 <code>{task_id}</code> · 模式 {mode_label}（<code>{mode}</code>）</p>
  <p class="boundary">本报告只陈述可直接观察到的描述性事实，不主张模型识别准确率，
    也不主张任何教学效果。</p>
  <h2>描述性指标</h2>
  <table>{metric_rows}</table>
  <h2>证据</h2>
  <ol>{evidence_items}</ol>
  <h2>改进行动与复测</h2>
  <ol>{action_items}</ol>
</body>
</html>
"""
