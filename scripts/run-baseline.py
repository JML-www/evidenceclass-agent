"""Capture a reproducible baseline of the three deterministic layers.

Why this exists
---------------
The orchestration layer is scheduled for a rewrite (``docs/planning/05`` batch 2).
A rewrite without a before/after reference cannot be checked: "the numbers still
look right" is not evidence, because the current numbers are produced by code
that never actually runs the work.  So this script freezes what the system does
**today**, layer by layer, in a form that is byte-comparable.

What it measures
----------------
1. **engine**   — ``EvidenceEngineService.analyze_payload`` over the two structured
   fixtures.  Deterministic code, no model, no clock.  Records the canonical
   payload digest and the five artifact digests.
2. **graph**    — ``AgentGraph.run`` over six scenarios.  Records the node
   sequence, the trace, and three "hollowness probes" that count whether the
   nodes actually *did* anything (see below).
3. **verifier** — the real publication gate, driven through
   ``evals/run_verifier_eval.py``, so the baseline pins per-check interception
   and false-kill rather than only the aggregate.

The hollowness probes
---------------------
The graph nodes currently write a trace string and nothing else
(``graph.py:197-241``).  Three counters make that measurable instead of
argumentative:

* ``evidence_ids_written``   — how many evidence ids the run put into state
* ``verifier_invocations``   — how many times ``ClaimVerifier.verify`` was called
* ``tool_invocations``       — how many times ``ToolRegistry.invoke`` was called

All three are zero today.  After batch 2 they must be non-zero, and that
difference is the acceptance evidence for "the orchestration became real".

Usage
-----
    .venv\\Scripts\\python.exe scripts\\run-baseline.py [--rounds 3]

Exit code is 1 when the rounds disagree, i.e. when the layers are not
reproducible.  That is a real failure, not a warning.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.agent_runtime import tools as tools_module  # noqa: E402
from packages.agent_runtime import verifier as verifier_module  # noqa: E402
from packages.agent_runtime.graph import AgentGraph  # noqa: E402
from packages.agent_runtime.state import (  # noqa: E402
    AgentState,
    CapabilitySnapshot,
    RetryBudget,
)
from packages.contracts.base import CONTRACT_VERSION  # noqa: E402
from packages.evidence_engine.service import EvidenceEngineService  # noqa: E402

BASELINE_VERSION = "baseline.v1"
DEFAULT_ROUNDS = 3

STRUCTURED_FIXTURES = ("image-demo.json", "video-demo.json")

#: Fixed identifiers so two runs describe the same run.  Changing these changes
#: the baseline on purpose, which is what you want.
RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
JOB_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")

#: (name, mode, context) — identical inputs to what the worker passes today.
#:
#: 每个场景都要能真正跑完，否则探针会因为「图上没事可做」而停在零，
#: 真正的回归反而被掩盖。所以除 ``no_input`` 外全部带载。
GRAPH_SCENARIOS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    # 这些场景**必须带负载**：worker 在任何 image/video 任务里都会先观察、
    # 再由 ``_graph_context_for`` 把 ``structured_payload`` 交给图。基线里让它们
    # 空手进图，测的就不是生产路径——2026-11-13 图改成「无输入即失败」后，
    # 这批场景全部变成 FAILED，工具调用从 37 掉到 29，就是偏离生产的表现。
    ("image", "image", {"__payload": "video-demo.json"}),
    (
        "video_with_audio",
        "video",
        {"has_audio": True, "duration_seconds": 600, "__payload": "video-demo.json"},
    ),
    (
        "video_without_audio",
        "video",
        {"has_audio": False, "duration_seconds": 600, "__payload": "video-demo.json"},
    ),
    ("transcript_only", "video", {"transcript_only": True, "__payload": "video-demo.json"}),
    ("high_risk_review", "video", {"high_risk": True, "__payload": "video-demo.json"}),
    (
        "numeric_inconsistent",
        "video",
        {"numeric_inconsistent": True, "__payload": "video-demo.json"},
    ),
    ("video_payload_clean_draft", "video", {"__payload": "video-demo.json", "__draft": "clean"}),
    (
        "video_payload_polluted_draft",
        "video",
        {"__payload": "video-demo.json", "__draft": "polluted"},
    ),
    # 唯一一个**故意不给负载**的场景：它把「无输入必须失败」这条契约锁进基线，
    # 将来谁把这个判断改回「发一份空报告」，基线立刻变红。
    ("no_input", "video", {}),
)

#: Drafts used by the payload scenarios.  The clean one asserts nothing numeric,
#: so it only exercises evidence binding.  The polluted one asserts a percentage
#: the engine never computed, which is what ``NUMBER_NOT_IN_RESULT`` exists to
#: catch — the value is chosen to be absent from the fixture rather than merely
#: unusual, because "87%" happens to sit inside the rounding tolerance of a real
#: ``focus`` value of 87.5 and would pass for an uninteresting reason.
DRAFTS: dict[str, str] = {
    "clean": "后排有学生站立。",
    "polluted": "本班学生的举手率达到了 96.4%。",
}


def _materialize(context: dict[str, Any]) -> dict[str, Any]:
    """Expand the ``__payload`` / ``__draft`` markers into real context values."""

    resolved = dict(context)
    payload_name = resolved.pop("__payload", None)
    draft_name = resolved.pop("__draft", None)
    if payload_name:
        path = ROOT / "fixtures" / "structured" / payload_name
        resolved["structured_payload"] = json.loads(path.read_text(encoding="utf-8"))
        resolved["asset_refs"] = [payload_name]
        resolved.setdefault("workspace_id", "ws-baseline")
    if draft_name:
        resolved["draft_report"] = DRAFTS[draft_name]
    return resolved


# --------------------------------------------------------------------------- #
# canonical helpers
# --------------------------------------------------------------------------- #
def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _child_env() -> dict[str, str]:
    """Environment for child processes, with the local proxy removed.

    The machine sets HTTP_PROXY/HTTPS_PROXY pointing at 127.0.0.1; leaving them
    in place makes loopback lookups return 502 and turns "service is up" into
    "service never started".
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("HTTP_") and key.upper() != "ALL_PROXY"
    }
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


# --------------------------------------------------------------------------- #
# layer 1 — deterministic engine
# --------------------------------------------------------------------------- #
def capture_engine() -> dict[str, Any]:
    service = EvidenceEngineService()
    layer: dict[str, Any] = {}

    for name in STRUCTURED_FIXTURES:
        path = ROOT / "fixtures" / "structured" / name
        payload = json.loads(path.read_text(encoding="utf-8"))
        result = service.analyze_payload(payload)

        # Everything a reviewer would quote from the report, in a stable shape.
        layer[name] = {
            "input_sha256": result.get("inputSha256"),
            "task_id": result.get("taskId"),
            "analysis_mode": result.get("analysisMode"),
            "contract_version": result.get("contractVersion"),
            "payload_sha256": _digest(result),
            "counts": {
                "frames": len(result.get("frames") or []),
                "evidence": len(result.get("evidence") or []),
                "actions": len(result.get("actions") or []),
                "regions": len(result.get("regionComparisons") or []),
            },
            "contract_result": result.get("contractResult"),
        }
    return layer


# --------------------------------------------------------------------------- #
# layer 2 — orchestration graph + hollowness probes
# --------------------------------------------------------------------------- #
def _initial_state(mode: str) -> AgentState:
    return AgentState(
        run_id=RUN_ID,
        job_id=JOB_ID,
        user_goal="observe classroom behaviour",
        mode=mode,
        capabilities=CapabilitySnapshot(
            available_tools=["vision", "asr", "ocr"],
            network_allowed=False,
            max_model_calls=8,
        ),
        retry_budget=RetryBudget(remaining_tool_retries=2, remaining_model_retries=2),
    )


class _Probes:
    """Count real side effects instead of trusting the trace strings.

    ``install`` must be called exactly once per process.  Wrapping inside the
    per-scenario loop would stack wrappers on top of each other, and after the
    orchestration rewrite — when the verifier is finally invoked for real — every
    extra layer would inflate the counter.  A probe that over-counts is worse
    than no probe, so the counter is a plain module-level object and the patch is
    applied once.
    """

    def __init__(self) -> None:
        self.verifier_invocations = 0
        self.tool_invocations = 0
        self._installed = False

    def reset(self) -> None:
        self.verifier_invocations = 0
        self.tool_invocations = 0

    def install(self) -> None:
        if self._installed:
            return
        probes = self

        original_verify = verifier_module.ClaimVerifier.verify

        def counting_verify(self_or_verifier, *args, **kwargs):  # type: ignore[no-untyped-def]
            probes.verifier_invocations += 1
            return original_verify(self_or_verifier, *args, **kwargs)

        verifier_module.ClaimVerifier.verify = counting_verify  # type: ignore[assignment]

        if hasattr(tools_module.ToolRegistry, "invoke"):
            original_invoke = tools_module.ToolRegistry.invoke

            def counting_invoke(self_or_registry, *args, **kwargs):  # type: ignore[no-untyped-def]
                probes.tool_invocations += 1
                return original_invoke(self_or_registry, *args, **kwargs)

            tools_module.ToolRegistry.invoke = counting_invoke  # type: ignore[assignment]

        self._installed = True


PROBES = _Probes()


def capture_graph() -> dict[str, Any]:
    PROBES.install()
    layer: dict[str, Any] = {}
    totals = {
        "evidence_ids_written": 0,
        "scenarios_with_zero_evidence": 0,
        "verifier_invocations": 0,
        "tool_invocations": 0,
    }

    for name, mode, raw_context in GRAPH_SCENARIOS:
        PROBES.reset()
        graph = AgentGraph()
        state = graph.run(_initial_state(mode), context=_materialize(raw_context))

        evidence_count = len(state.evidence_ids)
        totals["evidence_ids_written"] += evidence_count
        totals["verifier_invocations"] += PROBES.verifier_invocations
        totals["tool_invocations"] += PROBES.tool_invocations
        if evidence_count == 0:
            totals["scenarios_with_zero_evidence"] += 1

        layer[name] = {
            "final_status": state.final_status,
            "completed_nodes": state.completed_nodes,
            "trace": state.trace,
            "repair_rounds": state.repair_rounds,
            "tool_calls_counter": state.tool_calls,
            "model_calls_counter": state.model_calls,
            # The gate verdict is the evidence that the publication boundary is
            # real; omitting it would let "verified and passed" and "never
            # verified" look the same in the baseline.
            "gate": None if state.gate is None else state.gate.model_dump(mode="json"),
            "plan": (
                None
                if state.plan is None
                else {
                    "steps": state.plan.steps,
                    "tools": state.plan.tools,
                    "deadline_seconds": state.plan.deadline_seconds,
                    "policy_notes": state.plan.policy_notes,
                    "prompt_version": state.plan.prompt_version,
                }
            ),
            "probes": {
                "evidence_ids_written": evidence_count,
                "observation_ids_written": len(state.observation_ids),
                "artifact_ids_written": len(state.artifact_ids),
                "verifier_invocations": PROBES.verifier_invocations,
                "tool_invocations": PROBES.tool_invocations,
            },
        }

    layer["_totals"] = totals
    return layer


# --------------------------------------------------------------------------- #
# layer 3 — the real publication gate
# --------------------------------------------------------------------------- #
def capture_verifier(round_dir: Path) -> dict[str, Any]:
    """Run the existing measurement harness and fold its report into the baseline.

    Reusing ``evals/run_verifier_eval.py`` rather than re-deriving the numbers
    keeps one definition of "interception rate" in the repository.
    """
    script = ROOT / "evals" / "run_verifier_eval.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--output-dir", str(round_dir), "--ablation"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_child_env(),
        timeout=600,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "verifier harness failed: "
            f"{(completed.stderr or completed.stdout or '').strip()[:800]}"
        )

    report_path = round_dir / "verifier-eval.v1.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))

    summary = report.get("summary") or {}
    ablation = report.get("ablation") or {}
    return {
        "dataset": report.get("dataset"),
        "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
        "summary": summary,
        # Ablation is keyed by check code; keep it ordered so the digest is stable.
        "ablation": {key: ablation[key] for key in sorted(ablation)},
    }


# --------------------------------------------------------------------------- #
# environment fingerprint
# --------------------------------------------------------------------------- #
def environment() -> dict[str, Any]:
    from packages.agent_runtime.graph import GRAPH_VERSION
    from packages.agent_runtime.state import AGENT_STATE_VERSION

    return {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "graph_version": GRAPH_VERSION,
        "contract_version": CONTRACT_VERSION,
        "agent_state_version": AGENT_STATE_VERSION,
    }


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def _capture_round(round_index: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="baseline-verifier-") as tmp:
        verifier_layer = capture_verifier(Path(tmp))
    return {
        "engine": capture_engine(),
        "graph": capture_graph(),
        "verifier": verifier_layer,
    }


def _write_markdown(payload: dict[str, Any], path: Path) -> None:
    """Human-readable companion to the JSON.

    The JSON is the machine contract; this file is what a reader (or a
    reviewer) opens first.  It deliberately prints the hollowness probes at the
    top, because those are the numbers batch 2 is supposed to change.
    """
    layers = payload["layers"]
    env = payload["environment"]
    totals = layers["graph"]["_totals"]
    verifier = layers["verifier"]["summary"]

    lines: list[str] = []
    lines.append("# 基线 baseline.v1")
    lines.append("")
    lines.append(f"- 捕获方式：同一进程内连续跑 {payload['rounds']} 轮，逐轮比对规范化摘要")
    lines.append(f"- 各轮是否一致：**{'是' if payload['deterministic'] else '否'}**")
    lines.append(f"- layers_sha256：`{payload['layers_sha256']}`")
    lines.append("")
    lines.append("## 环境")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    for key in sorted(env):
        lines.append(f"| {key} | `{env[key]}` |")
    lines.append("")
    lines.append("## 空壳探针（第二批要翻转的数字）")
    lines.append("")
    lines.append("| 探针 | 当前值 | 第二批的目标 |")
    lines.append("|---|---|---|")
    lines.append(
        f"| 写入 state 的证据条数 | **{totals['evidence_ids_written']}** | > 0 |"
    )
    lines.append(
        f"| 零证据场景数 | **{totals['scenarios_with_zero_evidence']}** / "
        f"{len(GRAPH_SCENARIOS)} | 只允许 `no_input`（无输入必须失败） |"
    )
    lines.append(
        f"| `ClaimVerifier.verify` 调用次数 | **{totals['verifier_invocations']}** | > 0 |"
    )
    lines.append(
        f"| `ToolRegistry.invoke` 调用次数 | **{totals['tool_invocations']}** | > 0 |"
    )
    lines.append("")
    lines.append(
        "> 前两项为 0 说明图上节点没有产出证据；后两项为 0 说明校验门与工具注册表根本没被调用。"
        "这正是 `05-code-review-findings.md` 的 P0-1 / P0-2 / P1-5。"
    )
    lines.append("")
    lines.append("## 引擎层（确定性，无模型）")
    lines.append("")
    lines.append("| fixture | mode | payload_sha256 | 帧 | 证据 | 动作 |")
    lines.append("|---|---|---|---|---|---|")
    for name in STRUCTURED_FIXTURES:
        row = layers["engine"][name]
        counts = row["counts"]
        lines.append(
            f"| `{name}` | {row['analysis_mode']} | `{row['payload_sha256'][:16]}…` | "
            f"{counts['frames']} | {counts['evidence']} | {counts['actions']} |"
        )
    lines.append("")
    lines.append(f"## 编排层（{len(GRAPH_SCENARIOS)} 个场景）")
    lines.append("")
    lines.append("| 场景 | final_status | 节点数 | repair | 证据 |")
    lines.append("|---|---|---|---|---|")
    for name, _, _ in GRAPH_SCENARIOS:
        row = layers["graph"][name]
        lines.append(
            f"| {name} | {row['final_status']} | {len(row['completed_nodes'])} | "
            f"{row['repair_rounds']} | {row['probes']['evidence_ids_written']} |"
        )
    lines.append("")
    lines.append("节点序列：")
    lines.append("")
    for name, _, _ in GRAPH_SCENARIOS:
        row = layers["graph"][name]
        joined = " → ".join(row["completed_nodes"])
        lines.append(f"- **{name}**：`{joined}`")
    lines.append("")
    lines.append("## 校验门（复用 evals/run_verifier_eval.py）")
    lines.append("")
    lines.append(f"- 数据集：`{layers['verifier']['dataset']}`")
    lines.append(f"- 用例总数：{verifier.get('total_cases')}")
    lines.append(
        f"- 缺陷用例：{verifier.get('fault_cases')}；"
        f"干净用例：{verifier.get('clean_cases')}"
    )
    lines.append(f"- 拦截率：{verifier.get('interception_rate')}")
    lines.append(f"- 误杀率：{verifier.get('false_kill_rate')}")
    lines.append(f"- 报告 sha256：`{layers['verifier']['report_sha256']}`")
    lines.append("")
    lines.append(
        "> **需要正视的一点**：拦截率 100% 且误杀率 0%，说明当前污染集对校验门几乎没有挑战性——"
        "每个用例都被拦对，没有一条暴露漏洞。这份集合能证明「校验规则接对了」，"
        "但不能证明「校验门足够强」。论文若要主张后者，必须补对抗样本（第二批之后的 W12 工作）。"
    )
    lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="capture a reproducible baseline")
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    parser.add_argument(
        "--output-dir",
        default=str(ROOT / "runs" / "baseline"),
        help="where baseline-v1.json and baseline-v1.md are written",
    )
    args = parser.parse_args(argv)

    if args.rounds < 2:
        print("(--rounds must be at least 2: one run cannot show reproducibility)")
        return 2

    rounds: list[dict[str, Any]] = []
    for index in range(1, args.rounds + 1):
        print(f"round {index}/{args.rounds} ...", flush=True)
        rounds.append(_capture_round(index))

    digests = [_digest(item) for item in rounds]
    deterministic = len(set(digests)) == 1

    if not deterministic:
        for index, digest in enumerate(digests, start=1):
            print(f"  round {index}: {digest}")

    payload = {
        "baseline_version": BASELINE_VERSION,
        "environment": environment(),
        "rounds": args.rounds,
        "deterministic": deterministic,
        "round_digests": digests,
        "layers": rounds[0],
        "layers_sha256": digests[0],
    }

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "baseline-v1.json"
    json_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
        newline="\n",
    )
    markdown_path = output_dir / "baseline-v1.md"
    _write_markdown(payload, markdown_path)

    totals = rounds[0]["graph"]["_totals"]
    verifier_summary = rounds[0]["verifier"]["summary"]
    print()
    print(f"deterministic across {args.rounds} rounds: {deterministic}")
    print(f"hollowness probes: {_canonical(totals)}")
    print(f"verifier summary: {_canonical(verifier_summary)}")
    print(f"written: {json_path}")
    print(f"written: {markdown_path}")
    if not deterministic:
        print("FAIL: the layers are not reproducible; do not use this as a baseline")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
