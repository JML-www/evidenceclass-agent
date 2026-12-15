"""系统完成度核验：把「说完成了」变成可重跑的检查。

设计原则：每条检查都必须能**失败**，并且失败时告诉人下一步改哪里。
只做静态与离线检查，不联网、不写数据库。

用法::

    .venv\\Scripts\\python.exe scripts\\verify-system.py
    .venv\\Scripts\\python.exe scripts\\verify-system.py --with-tests

退出码 = 未通过项数量（0 表示全过）。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from packages.agent_runtime.graph import AgentGraph  # noqa: E402
from packages.agent_runtime.state import (  # noqa: E402
    AgentState,
    CapabilitySnapshot,
    RetryBudget,
)

RUNTIME = ROOT / "apps" / "worker" / "runtime.py"
BOOTSTRAP = ROOT / "apps" / "worker" / "runtime_bootstrap.py"
VERIFIER = ROOT / "packages" / "agent_runtime" / "verifier.py"
POLLUTION = ROOT / "evals" / "datasets" / "verifier-pollution.v2.jsonl"
FIXTURE = ROOT / "fixtures" / "structured" / "video-demo.json"
PLANNING = ROOT / "docs" / "planning"

#: 污染集的验收线：总量下限 + 每个缺陷类别下限。
MIN_CASES = 100
MIN_PER_CATEGORY = 12


@dataclass
class Check:
    key: str
    title: str
    passed: bool
    detail: str
    fix: str = ""


def _state() -> AgentState:
    return AgentState(
        run_id=uuid4(),
        job_id=uuid4(),
        user_goal="观察课堂",
        mode="video",
        capabilities=CapabilitySnapshot(
            available_tools=["vision"], network_allowed=False, max_model_calls=8
        ),
        retry_budget=RetryBudget(remaining_tool_retries=2, remaining_model_retries=2),
    )


def check_single_orchestration() -> Check:
    """只允许一套编排：LangGraph 试做版必须已经删掉。"""

    legacy = ROOT / "packages" / "agent_runtime" / "langgraph_runtime.py"
    return Check(
        key="single_orchestration",
        title="只有一套编排（无 langgraph_runtime.py）",
        passed=not legacy.exists(),
        detail="不存在" if not legacy.exists() else f"仍存在：{legacy.relative_to(ROOT)}",
        fix="把它的 4 条测试迁移到 AgentGraph 后删除该文件",
    )


def check_single_compute_path() -> Check:
    """structured 与感知必须走同一条计算路径，而不是各写一套。"""

    source = RUNTIME.read_text(encoding="utf-8")
    exists = "def _publish_structured_result" in source
    return Check(
        key="single_compute_path",
        title="感知与 structured 共用一条计算路径",
        passed=not exists,
        detail="已合并" if not exists else "runtime.py 里仍有独立的 _publish_structured_result",
        fix="让 structured 也走 compute_metrics 节点，删掉这条分支",
    )


def check_resume_reuses_observation() -> Check:
    """续跑不能重新观察：既重复花钱，也让「复核过的内容」和「发布的内容」可能不一致。"""

    source = RUNTIME.read_text(encoding="utf-8")
    legacy_call = "self._publish_result, job_id, run_uuid, job_mode"
    passes = legacy_call not in source
    return Check(
        key="resume_reuses_observation",
        title="续跑复用已存观察（不重跑模型）",
        passed=passes,
        detail="发布调用带上了已有 bundle" if passes else "resume() 仍不带 bundle，会重新观察一遍",
        fix="把首次运行的观察包持久化（或从库重建），resume 时传给 _publish_result",
    )


def check_graph_does_real_work() -> Check:
    """给图真实 payload，它必须真的算出证据并过校验门。"""

    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    result = AgentGraph().run(
        _state(),
        context={
            "workspace_id": "verify",
            "structured_payload": payload,
            "asset_refs": ["video-demo.json"],
            "draft_report": "后排有学生站立。",
        },
    )
    ok = bool(result.evidence_ids) and result.gate is not None
    gate_text = "None" if result.gate is None else "有值"
    return Check(
        key="graph_does_real_work",
        title="编排图真算指标并过校验门",
        passed=ok,
        detail=f"证据 {len(result.evidence_ids)} 条 · gate={gate_text}",
        fix="检查 compute_metrics / verify_claims 节点是否还在空转",
    )


def check_missing_input_fails() -> Check:
    """没有输入时任务必须失败，而不是发一份没有指标的「成功」报告。

    这条是「删掉图上一个节点，任务必须失败」的可执行版本：
    没有 payload 等价于 compute_metrics 什么也没算，此时继续发布就是空转。
    """

    result = AgentGraph().run(_state(), context={"workspace_id": "verify"})
    ok = result.final_status != "SUCCEEDED"
    return Check(
        key="missing_input_fails",
        title="无输入时任务失败（不是发空报告）",
        passed=ok,
        detail=f"final_status={result.final_status}",
        fix="让 compute_metrics 无 payload 时把任务判为 FAILED/NEEDS_REVIEW，而不是继续发布",
    )


def check_publish_requires_evidence() -> Check:
    """没有证据时不得发布。

    转写路径不经过 ``compute_metrics``，所以「无输入即失败」那道检查管不到它：
    不给转写分段，图会一路走到 ``publish_report``，把一份既没有证据也没有正文的
    报告标成 ``SUCCEEDED``。这条检查直接跑那条路径。
    """

    result = AgentGraph().run(
        _state(),
        context={"workspace_id": "verify", "transcript_only": True},
    )
    ok = result.final_status != "SUCCEEDED" and not result.evidence_ids
    return Check(
        key="publish_requires_evidence",
        title="无证据时拒绝发布",
        passed=ok,
        detail=(
            f"final_status={result.final_status} · 证据 {len(result.evidence_ids)} 条"
        ),
        fix="publish_report 节点必须在 evidence_ids 为空时改判为 FAILED",
    )


def check_pollution_dataset() -> Check:
    """校验门的样本量与逐类覆盖。全过的数据集等于没有区分度。"""

    rows = [
        json.loads(line)
        for line in POLLUTION.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    counts = Counter(str(row.get("category", "?")) for row in rows)
    faults = {key: value for key, value in counts.items() if key != "CLEAN"}
    thin = {key: value for key, value in faults.items() if value < MIN_PER_CATEGORY}
    ok = len(rows) >= MIN_CASES and not thin
    weakest = min(faults.values()) if faults else 0
    return Check(
        key="pollution_dataset",
        title=f"污染集 ≥{MIN_CASES} 条且每类 ≥{MIN_PER_CATEGORY}",
        passed=ok,
        detail=(
            f"共 {len(rows)} 条 / {len(faults)} 个缺陷类别；"
            f"最少的一类 {weakest} 条"
            + (f"；未达标类别 {len(thin)} 个" if thin else "")
        ),
        fix="按类别补齐用例（模板改写即可，注意别只加同义句）",
    )


def check_verifier_code_count() -> Check:
    """校验门类目数在「要提交的文档」与代码之间不能互相矛盾。

    只扫 01/02/03 三份上位文档：02 是要交的立项书，03 是论文路线。
    其它规划文档里出现「十二类」多半是在描述历史口径，不该判错——
    检查范围本身也要诚实，否则这条检查会变成噪音。
    """

    source = VERIFIER.read_text(encoding="utf-8")
    match = re.search(r"CHECK_CODES[^=]*=\s*\(([^)]*)\)", source, re.S)
    code_count = len(re.findall(r'"[A-Z_]+"', match.group(1))) if match else 0

    authoritative = (
        "01-agent-improvement-plan.md",
        "02-research-project-application.md",
        "03-ei-paper-roadmap.md",
    )
    mentions: list[str] = []
    for name in authoritative:
        text = (PLANNING / name).read_text(encoding="utf-8")
        for token in ("八类", "十二类"):
            if token in text:
                mentions.append(f"{name}:{token}")

    return Check(
        key="verifier_code_count",
        title="校验门类目数口径一致（01/02/03）",
        passed=not mentions,
        detail=f"代码 {code_count} 项" + (f"；文档仍称 {mentions}" if mentions else "；文档一致"),
        fix="以代码为准，把上位文档统一改为 16 项并注明版本",
    )


def check_model_cache_and_warmup() -> Check:
    """本地模型必须按路径缓存，并且能在启动时预热。"""

    source = BOOTSTRAP.read_text(encoding="utf-8")
    has_path_key = "LOCAL_QWEN_MODEL_PATH" in source and "_adapter_cache_key" in source
    has_warmup = "def warmup_models" in source
    ok = has_path_key and has_warmup
    return Check(
        key="model_cache_and_warmup",
        title="本地模型按路径缓存 + 可预热",
        passed=ok,
        detail=f"路径进缓存键={has_path_key}；warmup_models={has_warmup}",
        fix="在 _adapter_cache_key 里加入权重路径，并提供 warmup_models()",
    )


def check_tests() -> Check:
    """全量测试必须全绿。"""

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/unit",
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    summary = next((line for line in reversed(tail) if "passed" in line or "failed" in line), "")
    # 失败时把用例名一起带出来：只说「2 failed」等于让人再跑一遍去猜。
    if proc.returncode != 0:
        failures = [line.strip() for line in tail if line.strip().startswith("FAILED")][:4]
        if failures:
            summary = (summary + " · " + "; ".join(failures))[:300]
        # 完整输出另存一份：终端里只留摘要，需要 traceback 时去看文件。
        failure_log = ROOT / "runs" / "verify-tests-failure.txt"
        try:
            failure_log.parent.mkdir(parents=True, exist_ok=True)
            failure_log.write_text(
                (proc.stdout or "") + (proc.stderr or ""), encoding="utf-8"
            )
            summary += f" · 详情见 {failure_log.relative_to(ROOT).as_posix()}"
        except OSError:
            pass
    return Check(
        key="tests",
        title="全量单元测试通过",
        passed=proc.returncode == 0,
        detail=summary or "未拿到汇总行",
        fix="看失败用例，别改测试去迁就实现",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="系统完成度核验")
    parser.add_argument("--with-tests", action="store_true", help="额外跑全量单元测试（约 1 分钟）")
    args = parser.parse_args(argv)

    checks: list[Check] = [
        check_single_orchestration(),
        check_single_compute_path(),
        check_resume_reuses_observation(),
        check_graph_does_real_work(),
        check_missing_input_fails(),
        check_publish_requires_evidence(),
        check_pollution_dataset(),
        check_verifier_code_count(),
        check_model_cache_and_warmup(),
    ]
    if args.with_tests:
        checks.append(check_tests())

    print()
    print(f"{'结果':6} {'检查项':44} 详情")
    print("-" * 104)
    for check in checks:
        mark = "PASS" if check.passed else "FAIL"
        print(f"{mark:6} {check.title:44} {check.detail}")

    failures = [check for check in checks if not check.passed]
    if failures:
        print()
        print("未通过及改法：")
        for check in failures:
            print(f"  · {check.title}")
            print(f"    → {check.fix}")

    print()
    passed_count = len(checks) - len(failures)
    print(f"合计 {len(checks)} 项，通过 {passed_count} 项，未通过 {len(failures)} 项")
    return len(failures)


if __name__ == "__main__":
    raise SystemExit(main())
