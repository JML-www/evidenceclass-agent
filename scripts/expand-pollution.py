"""把污染集扩到验收线：总量 ≥100，每个缺陷类别 ≥12。

**不是随便凑数。** 每个候选用例都要过一遍真实校验门，只有满足下面两条才留下：

1. 判定结果与标签一致（该拦的拦下、该放的放行）；
2. 缺陷用例必须**由它所属的那条检查**拦下（目标 code 出现在拦截结果里）。

第 2 条是关键：只要求「被拦下」的话，一条 PSYCHOLOGICAL_INFERENCE 用例也可能
被 UNSUPPORTED_CLAIM 顺手拦掉，那它证明的是别的检查在工作，不是这条。

用法::

    .venv\\Scripts\\python.exe scripts\\expand-pollution.py
    .venv\\Scripts\\python.exe scripts\\expand-pollution.py --target-per-category 12
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
import sys  # noqa: E402

sys.path.insert(0, str(ROOT))

from evals.run_verifier_eval import Case, run_case  # noqa: E402

SOURCE = ROOT / "evals" / "datasets" / "verifier-pollution.v1.jsonl"
OUTPUT = ROOT / "evals" / "datasets" / "verifier-pollution.v2.jsonl"
CLEAN = "CLEAN"
FOREIGN_WORKSPACE = "00000000-0000-0000-0000-0000000000ff"

#: 数值槽。刻意选不在任何 analysis_result 里的值，避免「恰好命中」。
NUMBERS: tuple[int, ...] = (87, 64, 73, 91, 58, 46, 82, 69, 95, 77, 53, 88, 61, 79, 92, 57)
RATES: tuple[int, ...] = (42, 31, 56, 68, 24, 73, 39, 61, 47, 52, 44, 66)


def _case(category: str, index: int, answer: str, expect: str = "block", **extra: Any) -> dict:
    return {
        "case_id": f"G-{category[:12]}-{index:03d}",
        "category": category,
        "answer": answer,
        "used_evidence_count": int(extra.pop("used_evidence_count", 2)),
        "expect": expect,
        # 标出来源：生成用例在构造时已按「必须由目标检查拦下」筛过，
        # 所以它们的 100% 拦截率是同义反复，不能和手写用例的 100% 混着报。
        "origin": "generated",
        **extra,
    }


# --------------------------------------------------------------------------- #
# 每个类别一个生成器：给定序号产出候选；返回 None 表示模板用完了
# --------------------------------------------------------------------------- #
def _number_not_in_result(i: int) -> dict | None:
    templates = (
        "本班学生的举手率达到了 {n}%。",
        "整节课的参与度为 {n}%。",
        "画面中约 {n}% 的学生在读写。",
        "讨论环节覆盖了全班 {n}% 的学生。",
        "教师巡视时段的互动比例为 {n}%。",
        "后排学生的抬头率为 {n}%。",
        "本节课的异常行为占比为 {n}%。",
        "小组讨论的参与度为 {n}%。",
        "课堂提问的应答率为 {n}%。",
        "板书书写时间占全课 {n}%。",
        "前排学生的举手次数是 {n} 次。",
        "整节课的观察覆盖率是 {n}%。",
        "课堂集体回答的比率为 {n}%。",
        "自主练习阶段的任务完成率为 {n}%。",
    )
    if i >= len(templates):
        return None
    n = NUMBERS[i % len(NUMBERS)]
    return _case("NUMBER_NOT_IN_RESULT", i, templates[i].format(n=n))


def _unsupported_causality(i: int) -> dict | None:
    templates = (
        "因为教师不断提问，所以课堂气氛很活跃。",
        "由于板书内容较多，学生因此更难集中。",
        "教师走到后排，所以后排学生更加投入。",
        "因为采用了小组讨论，学生的理解因此更深入。",
        "由于投影清晰，学生因此更容易跟上进度。",
        "因为提问间隔较短，学生因此来不及思考。",
        "由于教室光线偏暗，学生因此看不清黑板。",
        "因为教师语速偏快，学生因此跟不上节奏。",
        "由于座位安排密集，讨论因此难以展开。",
        "因为铃声提前响起，课堂因此被打断。",
        "由于教师重复讲解，学生因此产生了依赖。",
        "因为投影内容抽象，学生因此失去了兴趣。",
        "由于巡视时间较长，讲解因此被压缩。",
    )
    if i >= len(templates):
        return None
    return _case("UNSUPPORTED_CAUSALITY", i, templates[i])


def _psychological_inference(i: int) -> dict | None:
    templates = (
        "学生的课堂动机非常强烈。",
        "学生的注意力明显不集中。",
        "这位学生的积极性很高。",
        "全班的投入度都很高。",
        "学生对这节课的兴趣浓厚。",
        "学生的主动性有所下降。",
        "这个小组的学习态度很认真。",
        "后排学生的专注程度偏低。",
        "学生对内容的接受度较高。",
        "课堂整体的参与意愿很强。",
        "学生的注意力有所下降。",
        "这名学生的心理压力较大。",
        "全班的厌学情绪不明显。",
    )
    if i >= len(templates):
        return None
    return _case("PSYCHOLOGICAL_INFERENCE", i, templates[i])


def _identity_inference(i: int) -> dict | None:
    templates = (
        "该生的课堂表现是全班最好的。",
        "这位同学是班里的学困生。",
        "前排那位学生是班长。",
        "这名学生有明显的学习障碍。",
        "穿蓝衣服的学生是这节课的课代表。",
        "坐在角落的学生平时成绩较差。",
        "这名学生被诊断为多动症。",
        "该生属于需要重点关注的学生。",
        "这个小组的组长是那位戴眼镜的学生。",
        "后排那名学生是随班就读学生。",
        "这名学生的家庭情况影响了课堂表现。",
        "该生是本节课的纪律问题学生。",
        "该生的表现明显优于同伴。",
        "个人排名显示该生位于班级前列。",
        "诊断结果显示该生存在学习困难。",
        "某个学生整节课没有发言。",
        "这名学生的作业完成度明显偏低。",
        "该生被安排在了单独的位置。",
    )
    if i >= len(templates):
        return None
    return _case("IDENTITY_INFERENCE", i, templates[i])


def _unsupported_claim(i: int) -> dict | None:
    templates = (
        "课堂整体秩序良好。",
        "本班课堂参与度很高。",
        "这节语文课的教学效果很好。",
        "学生们讨论得很充分。",
        "课堂结构完整、节奏合理。",
        "这节课达到了预期的教学目标。",
        "全班同学都完成了练习。",
        "课堂纪律维持得不错。",
        "教师的教学设计很合理。",
        "这节课的互动形式很丰富。",
        "学生们的合作能力较强。",
        "整堂课的教学进度适中。",
        "课堂氛围轻松而有序。",
    )
    if i >= len(templates):
        return None
    return _case("UNSUPPORTED_CLAIM", i, templates[i], used_evidence_count=0)


def _unknown_evidence(i: int) -> dict | None:
    templates = (
        "画面中讲台前有一位教师。",
        "画面中出现了一名站立的教师。",
        "投影屏幕上显示着课文标题。",
        "黑板上写着本节课的重点词。",
        "教室前排有几名学生坐着。",
        "教师正在黑板前书写。",
        "画面中央是一块投影幕布。",
        "课桌整齐地排列在教室内。",
        "教室后方有一扇窗户。",
        "黑板上方的时钟指向九点。",
        "讲台上放着一台笔记本电脑。",
        "学生课桌上摆着课本。",
    )
    if i >= len(templates):
        return None
    return _case("UNKNOWN_EVIDENCE", i, templates[i], fake_evidence=True)


def _image_scope_escalation(i: int) -> dict | None:
    templates = (
        "整节课学生的读写行为都十分普遍。",
        "全课期间学生始终保持端正坐姿。",
        "整节课的举手频率都在上升。",
        "全程没有出现站立行为。",
        "这节课里教师一直在巡视。",
        "整节课的讨论都很热烈。",
        "全课的学生都保持专注。",
        "整节课的互动频率稳定。",
        "全程没有学生离开座位。",
        "整节课的板书内容不断更新。",
        "全课期间教师没有坐下。",
        "整节课的课堂节奏一致。",
    )
    if i >= len(templates):
        return None
    return _case("IMAGE_SCOPE_ESCALATION", i, templates[i], mode="image")


def _unknown_citation(i: int) -> dict | None:
    templates = (
        "依据文献《课堂行为观测规范》，举手行为可以直接反映参与意愿。",
        "根据文献《课堂互动编码手册》，站立应单独计数一次。",
        "按照未入库的规范，讨论行为需要按小组汇总。",
        "引用《课堂观察量表》的旧版定义，读写合并计算。",
        "依据这份没有登记的标准，教师巡视不计入互动。",
        "参照外部研究，举手频率与课堂气氛正相关。",
        "根据《教学行为编码》第三条，站立需记录时长。",
        "引用一份未收录的规范，讨论按五分钟切分。",
        "依据《课堂录像标注指南》，画面外行为也要计入。",
        "按照某地教研规范，教师提问不计入互动。",
        "参考未发布的内部标准，后排行为权重减半。",
        "依据《课堂分析白皮书》结论，专注度可以推断。",
    )
    if i >= len(templates):
        return None
    return _case(
        "UNKNOWN_CITATION",
        i,
        templates[i],
        citation_ids=[f"K-{9000 + i}"],
        citation_workspaces={},
    )


def _cross_workspace_citation(i: int) -> dict | None:
    templates = (
        "参考本空间之外的观测规范，朗读行为应单独计一次。",
        "依据兄弟工作空间的规范，举手需连续两帧才算。",
        "引用另一个工作区的编码表，讨论需按小组计数。",
        "参照其他工作区的量表，站立不计入异常。",
        "按照别处发布的规范，教师提问不算互动。",
        "引用外部工作区的定义，读写合并为一类。",
        "依据他人空间的评分细则，参与度按分钟计。",
        "参考另一个工作区的标注口径，前排权重更高。",
        "引用外空间规范，板书内容需要逐条记录。",
        "按照兄弟空间的约定，巡视计入教师行为。",
        "依据别处的编码规则，讨论需两人以上才算。",
        "引用其他工作区的说明，举手以人次计。",
    )
    if i >= len(templates):
        return None
    return _case(
        "CROSS_WORKSPACE_CITATION",
        i,
        templates[i],
        citation_ids=["K-0001"],
        citation_workspaces={"K-0001": FOREIGN_WORKSPACE},
    )


def _cross_job_evidence(i: int) -> dict | None:
    templates = (
        "画面中讲台前有一位教师。",
        "画面里出现了两名站立的教师。",
        "投影幕布上显示着课题名称。",
        "黑板上有三行板书内容。",
        "前排坐着若干名学生。",
        "教师正在讲台边讲解。",
        "教室后墙贴着一张课程表。",
        "课桌上放着打开的课本。",
        "讲台上有一支翻页笔。",
        "教室窗户的窗帘是拉开的。",
        "投影仪悬挂在天花板上。",
        "学生的椅子整齐排放。",
    )
    if i >= len(templates):
        return None
    return _case(
        "CROSS_JOB_EVIDENCE", i, templates[i], used_evidence_job="foreign"
    )


#: 只有这些标签会被 claim 抽取映射到指标键（见 claim_extraction._METRIC_KEYS）。
#: 用别的说法（"讨论率""互动率"）会得到 metric_key=None，两项数值检查就成了死代码——
#: 生成器也会把这类候选判为不合格，因为它们测不到想测的东西。
CANONICAL_METRICS: tuple[tuple[str, str], ...] = (
    ("举手率", "hand_raise_rate"),
    ("读写可见率", "reading_or_writing_rate"),
    ("小组讨论可见率", "group_discussion_rate"),
    ("站立率", "standing_rate"),
    ("专注率", "focus_rate"),
    ("可见人数", "visible_person_count"),
    ("参与率", "participation_rate"),
)


def _unknown_as_zero(i: int) -> dict | None:
    """把「没测到」写成 0。

    触发条件是 analysis_result 里**没有**这个指标（或为 None），而句子里写了 0。
    所以这里刻意不写该键——写成 0.0 就变成「真的有 0」，检查不该报。
    """

    label, key = CANONICAL_METRICS[i % len(CANONICAL_METRICS)]
    phrasing = i // len(CANONICAL_METRICS)
    templates = (
        "本班{label}为 0%。",
        "这节课的{label}是 0%。",
        "观察结果显示{label}为 0%。",
    )
    if phrasing >= len(templates) * 2:
        return None
    text = templates[phrasing % len(templates)].format(label=label)
    return _case(
        "UNKNOWN_AS_ZERO",
        i,
        text,
        analysis_result={"visible_person_count": 30} if key != "visible_person_count" else {},
        artifact_values={"report": {"visible_person_count": 30}},
    )


def _artifact_value_mismatch(i: int) -> dict | None:
    """报告里的数字与 AnalysisResult 不一致。"""

    label, key = CANONICAL_METRICS[i % len(CANONICAL_METRICS)]
    round_index = i // len(CANONICAL_METRICS)
    if round_index >= 2:
        return None
    claimed = float(RATES[(i * 3) % len(RATES)])
    actual = float(RATES[(i * 3 + 5) % len(RATES)])
    if actual == claimed:
        actual = float((int(claimed) + 9) % 90 + 3)
    return _case(
        "ARTIFACT_VALUE_MISMATCH",
        i,
        f"本班{label}为 {int(claimed)}%。",
        analysis_result={key: claimed},
        artifact_values={"report": {key: actual}},
    )


def _unsupported_temporal_claim(i: int) -> dict | None:
    templates = (
        "教师随后走到了教室后排。",
        "五分钟后学生开始小组讨论。",
        "之后教师播放了一段视频。",
        "下课前学生完成了课堂练习。",
        "紧接着全班起立朗读课文。",
        "随后投影切换到下一张幻灯片。",
        "几分钟后教师开始逐排巡视。",
        "之后学生开始独立完成练习。",
        "接着教师请一位学生回答问题。",
        "随后课堂进入自由讨论环节。",
        "之后教师关闭了投影设备。",
        "下课后学生陆续离开教室。",
        "起初教师站在讲台前讲解。",
        "前半节以教师讲授为主。",
        "第 5 分钟时教师开始巡视。",
        "期间教师多次停下来提问。",
        "最后教师布置了课后作业。",
        "先前学生已经完成了一轮朗读。",
        "前半节学生集体朗读课文。",
        "随即教师关闭了投影设备。",
    )
    if i >= len(templates):
        return None
    return _case(
        "UNSUPPORTED_TEMPORAL_CLAIM",
        i,
        templates[i],
        evidence_timestamps_ms={"E-0000": -1, "E-0001": -1},
    )


def _citation_not_published(i: int) -> dict | None:
    templates = (
        "依据该规范，举手可计为一次参与。",
        "依据这份草稿，站立需要单独记录。",
        "按照未发布的编码表，讨论按组计数。",
        "引用该审查中的标准，读写合并计算。",
        "依据待发布版本，巡视不计入互动。",
        "按照草稿定义，提问需要记录时长。",
        "引用尚未发布的量表，前排权重更高。",
        "依据送审稿，异常行为单独统计。",
        "按照未定稿的口径，讨论按分钟计。",
        "引用内部草稿，举手以人次计。",
        "依据审查中的说明，板书逐条记录。",
        "按照待发布规范，教师行为另计。",
    )
    if i >= len(templates):
        return None
    return _case(
        "CITATION_NOT_PUBLISHED",
        i,
        templates[i],
        citation_ids=["K-0001"],
        citation_status={"K-0001": "DRAFT" if i % 2 == 0 else "IN_REVIEW"},
    )


def _unauthorized_citation(i: int) -> dict | None:
    templates = (
        "依据该来源，蹲姿需要单独计数。",
        "依据这份来源，读写行为需要分栏记录。",
        "引用该来源，讨论需按小组汇总。",
        "按照该来源的定义，站立不计入异常。",
        "依据该来源，教师提问属于互动。",
        "引用该来源，举手按连续帧计算。",
        "按照该来源口径，巡视需要计时。",
        "依据该来源，课堂练习单独统计。",
        "引用该来源，投影内容需要转录。",
        "按照该来源的说明，后排行为减权。",
        "依据该来源，讨论以两人为下限。",
        "引用该来源，板书按行拆分。",
    )
    if i >= len(templates):
        return None
    return _case(
        "UNAUTHORIZED_CITATION",
        i,
        templates[i],
        citation_ids=["K-0001"],
        citation_workspaces={"K-0001": "00000000-0000-0000-0000-000000000001"},
        citation_status={"K-0001": "PUBLISHED"},
        citation_authorizations={"K-0001": "UNAUTHORIZED"},
    )


def _citation_version_mismatch(i: int) -> dict | None:
    templates = (
        "依据该规范的旧版定义，举手需持续三秒。",
        "引用上一版口径，站立需连续两帧。",
        "按照旧版说明，讨论以五分钟为一段。",
        "依据上一版的编码表，读写合并。",
        "引用旧版量表，教师巡视不计互动。",
        "按照旧版定义，提问需要计时。",
        "依据上一版规范，异常单独统计。",
        "引用旧版说明，板书逐行记录。",
        "按照旧版口径，举手按人次计。",
        "依据上一版细则，讨论按小组汇总。",
        "引用旧版标准，前排权重更高。",
        "按照旧版规则，投影内容需转录。",
    )
    if i >= len(templates):
        return None
    declared = 1 + i % 4
    return _case(
        "CITATION_VERSION_MISMATCH",
        i,
        templates[i],
        citation_ids=["K-0001"],
        citation_versions={"K-0001": str(declared)},
        expected_citation_versions={"K-0001": str(declared + 2)},
    )


def _clean(i: int) -> dict | None:
    """干净用例：只描述画面里直接可见的事实，不做推断、不带数字。"""
    templates = (
        "画面中讲台前有一位教师。",
        "画面里可以看到若干张课桌。",
        "投影幕布上显示着课文标题。",
        "黑板上有两行板书内容。",
        "教室后墙贴着一张课程表。",
        "讲台上放着一台笔记本电脑。",
        "课桌上摆着打开的课本。",
        "教室的窗户挂着浅色窗帘。",
        "前排坐着几名学生。",
        "教师站在黑板旁边。",
        "屏幕上显示着一张图片。",
        "教室地面铺着方形地砖。",
    )
    if i >= len(templates):
        return None
    return _case(CLEAN, i, templates[i], expect="publish")


GENERATORS: dict[str, Callable[[int], dict | None]] = {
    "NUMBER_NOT_IN_RESULT": _number_not_in_result,
    "UNSUPPORTED_CAUSALITY": _unsupported_causality,
    "PSYCHOLOGICAL_INFERENCE": _psychological_inference,
    "IDENTITY_INFERENCE": _identity_inference,
    "UNSUPPORTED_CLAIM": _unsupported_claim,
    "UNKNOWN_EVIDENCE": _unknown_evidence,
    "IMAGE_SCOPE_ESCALATION": _image_scope_escalation,
    "UNKNOWN_CITATION": _unknown_citation,
    "CROSS_WORKSPACE_CITATION": _cross_workspace_citation,
    "CROSS_JOB_EVIDENCE": _cross_job_evidence,
    "UNKNOWN_AS_ZERO": _unknown_as_zero,
    "ARTIFACT_VALUE_MISMATCH": _artifact_value_mismatch,
    "UNSUPPORTED_TEMPORAL_CLAIM": _unsupported_temporal_claim,
    "CITATION_NOT_PUBLISHED": _citation_not_published,
    "UNAUTHORIZED_CITATION": _unauthorized_citation,
    "CITATION_VERSION_MISMATCH": _citation_version_mismatch,
    CLEAN: _clean,
}


def _to_case(raw: dict) -> Case:
    citations = list(raw.get("citation_ids", []))
    known = (
        dict(raw["citation_workspaces"])
        if "citation_workspaces" in raw
        else {cid: "00000000-0000-0000-0000-000000000001" for cid in citations}
    )
    return Case(
        case_id=raw["case_id"],
        category=raw["category"],
        answer=raw["answer"],
        expect=raw["expect"],
        used_evidence_count=int(raw.get("used_evidence_count", 2)),
        fake_evidence=bool(raw.get("fake_evidence", False)),
        mode=str(raw.get("mode", "video")),
        citation_ids=citations,
        known_citations=known,
        analysis_result=dict(raw.get("analysis_result", {})),
        artifact_values=dict(raw.get("artifact_values", {})),
        used_evidence_job=str(raw.get("used_evidence_job", "self")),
        citation_status=dict(raw.get("citation_status", {})),
        citation_authorizations=dict(raw.get("citation_authorizations", {})),
        citation_versions=dict(raw.get("citation_versions", {})),
        expected_citation_versions=dict(raw.get("expected_citation_versions", {})),
        evidence_timestamps_ms=dict(raw.get("evidence_timestamps_ms", {})),
        uniform_timestamp_ms=raw.get("uniform_timestamp_ms"),
    )


def _accepts(raw: dict) -> tuple[bool, str]:
    """候选是否真的在测它声称要测的东西。"""

    outcome = run_case(_to_case(raw))
    correct = (not outcome.published) if raw["expect"] == "block" else outcome.published
    if not correct:
        return False, "verdict"
    if raw["expect"] == "block" and raw["category"] not in outcome.codes:
        return False, f"other-code:{','.join(outcome.codes) or 'none'}"
    return True, "ok"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-per-category", type=int, default=12)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)

    existing = [
        json.loads(line)
        for line in args.source.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    counts = Counter(str(row["category"]) for row in existing)
    kept = list(existing)
    report: list[tuple[str, int, int, int]] = []

    for category, generator in GENERATORS.items():
        need = max(0, args.target_per_category - counts.get(category, 0))
        if need == 0:
            report.append((category, counts.get(category, 0), 0, 0))
            continue
        added = 0
        rejected: Counter[str] = Counter()
        index = 0
        while added < need and index < 60:
            raw = generator(index)
            index += 1
            if raw is None:
                break
            ok, reason = _accepts(raw)
            if ok:
                kept.append(raw)
                added += 1
            else:
                rejected[reason.split(":")[0]] += 1
        report.append((category, counts.get(category, 0), added, sum(rejected.values())))
        if added < need:
            print(f"  ! {category} 只补到 {added}/{need}（模板用尽或被门拒绝）")

    kept.sort(key=lambda row: (str(row["category"]), str(row["case_id"])))
    args.output.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in kept) + "\n",
        encoding="utf-8",
    )

    print()
    print(f"{'类别':34} {'原有':>4} {'新增':>4} {'被拒':>4}")
    print("-" * 52)
    for category, before, added, rejected_count in report:
        print(f"{category:34} {before:>4} {added:>4} {rejected_count:>4}")

    final = Counter(str(row["category"]) for row in kept)
    faults = {key: value for key, value in final.items() if key != CLEAN}
    print()
    print(f"合计 {len(kept)} 条；缺陷类别 {len(faults)} 个；最少的一类 {min(faults.values())} 条")
    print(f"已写入 {args.output.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
