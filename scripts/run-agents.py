"""三智能体最小闭环：观测者 → 计算者 → 表述者，跑真实素材。

用法（PowerShell）：
    .venv\\Scripts\\python.exe scripts\\run-agents.py --image "..\\国赛\\...\\01_02-00_student.jpg"
    .venv\\Scripts\\python.exe scripts\\run-agents.py --video "..\\国赛\\...\\dual-view-01-00h02m00s.mp4" --frames 3

它会：
1. 读素材（视频用项目内置 ffmpeg 抽 N 帧）；
2. 观测者：调视觉模型看画面，自检计数是否自洽，不通过就收窄任务重试一次；
3. 计算者：把观察转成引擎输入，由确定性代码算指标（模型不参与算术）；
4. 表述者：写描述性结论，自检每个数字是否可溯源，不过就重写一次；
5. 打印三个角色各自的轮次、停止理由，并把完整 trace 写到 runs/agents/。

边界：这里**不产出五件套正式产物**（那是 evidence_engine 的渲染器负责），
只验证「三个智能体能不能各自转起来并交接到下一环」。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_env_local() -> None:
    """把 .env.local 读进环境变量；不覆盖已有值。"""

    path = ROOT / ".env.local"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def ffmpeg_bin() -> Path:
    candidate = ROOT / ".media-runtime" / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if candidate.exists():
        return candidate
    found = subprocess.run(["where", "ffmpeg"], capture_output=True, text=True).stdout.strip()
    if found:
        return Path(found.splitlines()[0])
    raise SystemExit("找不到 ffmpeg：请确认 .media-runtime/bin/ 下有可执行文件")


def extract_frames(video: Path, out_dir: Path, count: int) -> list[tuple[Path, float]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    # 按等间隔取帧：先探时长，再算间隔，避免固定 fps 在长视频上抽到同一场景。
    probe = subprocess.run(
        [
            str(ROOT / ".media-runtime" / "bin" / ("ffprobe.exe" if os.name == "nt" else "ffprobe")),
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(video),
        ],
        capture_output=True,
        text=True,
    )
    duration = float((probe.stdout or "0").strip() or 0)
    interval = max(1.0, duration / (count + 1)) if duration else 60.0
    frames: list[tuple[Path, float]] = []
    for index in range(count):
        at = interval * (index + 1)
        target = out_dir / f"frame-{index:02d}.jpg"
        subprocess.run(
            [
                str(ffmpeg_bin()),
                "-y",
                "-loglevel",
                "error",
                "-ss",
                f"{at:.1f}",
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-vf",
                "scale=960:-1",
                str(target),
            ],
            check=True,
            capture_output=True,
        )
        if target.exists():
            # 带上真实秒数：视频报告里的抽样时间轴要能指回素材位置。
            frames.append((target, at))
    return frames


def data_uri(path: Path) -> str:
    payload = base64.b64encode(path.read_bytes()).decode()
    suffix = path.suffix.lower().lstrip(".")
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp"}.get(suffix, "jpeg")
    return f"data:image/{mime};base64,{payload}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", type=Path, help="课堂图片路径")
    parser.add_argument("--video", type=Path, help="课堂视频路径")
    parser.add_argument("--frames", type=int, default=3, help="视频抽帧数量")
    parser.add_argument("--out", type=Path, default=ROOT / "runs" / "agents")
    args = parser.parse_args()

    if not args.image and not args.video:
        raise SystemExit("需要 --image 或 --video")

    load_env_local()

    from packages.agent_runtime.agents import (
        CalculatorAgent,
        NarratorAgent,
        ObserverAgent,
        observation_payload,
    )
    from packages.agent_runtime.model_backends import ChatReportNarrator, ModelVisionBackend
    from packages.agent_runtime.perception_tools import (
        ComputeMetricsRequest,
        ComputeMetricsResult,
        ObserveFramesRequest,
    )
    from packages.evidence_engine.result_builder import build_result
    from apps.worker.runtime_bootstrap import build_chat_model, build_vision_model

    # ---------------------------------------------------------------- 素材
    tmp = args.out / "_frames"
    if args.video:
        mode = "video"
        sampled = extract_frames(args.video, tmp, args.frames)
        if not sampled:
            raise SystemExit("抽帧失败：没有产出任何图片")
    else:
        mode = "image"
        sampled = [(args.image, 0.0)]

    paths = [path for path, _seconds in sampled]
    frames = [(data_uri(path), int(round(seconds * 1000))) for path, seconds in sampled]
    print(f"[素材] {mode} · {len(frames)} 帧")
    for path in paths:
        print(f"       {path.name}")

    # ------------------------------------------------------- 观测者（智能体 1）
    vision = ModelVisionBackend(build_vision_model(), name="glm-vision")
    observer = ObserverAgent(vision.observe_frames)
    observed = observer.run(
        "观察课堂画面，按六类可观察行为计数", {"frames": frames, "workspace_id": "local"}
    )
    print(f"[观测者] {observed.stop_reason} · {len(observed.rounds)} 轮")
    for item in observed.rounds:
        print(f"         第{item.index}轮 {item.action} ok={item.ok} {item.note}")
    if observed.payload is None or not getattr(observed.payload, "observations", None):
        print("观测者没有产出可用观察，后续环节无法进行（这是诚实的结果，不补假数据）")
        return 2

    records = observed.payload.observations
    for record in records:
        print(
            f"         {record.asset_ref[:24]} 人数={record.visible_person_count} 计数={record.label_counts}"
        )

    # ------------------------------------------------------- 计算者（智能体 2）
    engine_payload = observation_payload(records, mode=mode)

    def compute(request: ComputeMetricsRequest) -> ComputeMetricsResult:
        result = build_result(dict(request.structured_payload or {}))
        return ComputeMetricsResult(
            payload_supplied=bool(request.structured_payload),
            task_id=str(result.get("taskId") or ""),
            analysis_mode=result.get("analysis_mode"),
            evidence_ids=[str(item.get("evidence_id")) for item in result.get("evidence", [])],
            frame_count=int(result.get("frame_count") or 0),
            action_count=int(len(result.get("actions") or [])),
            result=result,
        )

    # 计算者的决策由模型给出（选指标），但数字由上面的 build_result 产生。
    chat = build_chat_model()

    def decide(prompt: str) -> str:
        from packages.model_gateway import ChatMessage, ChatRequest, InvocationContext

        response = chat.chat(
            ChatRequest(
                messages=[
                    ChatMessage(role="system", content="你只输出 JSON，不要解释，不要给任何数值。"),
                    ChatMessage(role="user", content=prompt),
                ],
                response_schema={"type": "object"},
                context=InvocationContext(
                    prompt_version="calculator-plan-v1",
                    config_version="calculator-plan-v1",
                    timeout_seconds=30.0,
                    max_output_tokens=200,
                ),
            )
        )
        # ChatResult 的正文可能挂在 content 或 message.content 上，两种都取。
        text = getattr(response, "content", None)
        if not text:
            text = getattr(getattr(response, "message", None), "content", "")
        return str(text or "")

    plan_prompt = (
        "可用指标只有 participation（可见参与覆盖下界）、interaction（可见互动覆盖下界）、"
        "teacherGuidance（教师指导观察率）、abnormalRate（需关注行为覆盖下界）。"
        '请输出 {"action":"compute_metrics","args":{"metrics":[...]},"why":"..."}，'
        "禁止出现任何数值。"
    )
    calculator = CalculatorAgent(compute, decide_with_model=decide)
    calculated = calculator.run(
        plan_prompt, {"structured_payload": engine_payload, "workspace_id": "local"}
    )
    print(f"[计算者] {calculated.stop_reason} · {len(calculated.rounds)} 轮")
    for item in calculated.rounds:
        print(f"         第{item.index}轮 {item.action} ok={item.ok} {item.note}")
    if calculated.payload is None:
        print("计算者没有产出指标")
        return 3

    metrics = ((calculated.payload.result or {}).get("summary") or {}).get("metrics") or {}
    print(f"         指标：{json.dumps(metrics, ensure_ascii=False)}")

    # ------------------------------------------------------- 表述者（智能体 3）
    narrator_backend = ChatReportNarrator(chat, name="glm-chat")
    evidence_texts = [
        str(item.get("fact") or item.get("statement") or "")
        for item in (calculated.payload.result or {}).get("evidence", [])
    ]
    narrator = NarratorAgent(narrator_backend.narrate)
    narrated = narrator.run(
        "用中文写三到五句描述性结论；每个数字必须来自给定指标或证据，不要推断因果。",
        {
            "analysis_result": calculated.payload.result,
            "evidence_ids": calculated.payload.evidence_ids,
            "evidence_texts": evidence_texts,
            "mode": mode,
            "workspace_id": "local",
        },
    )
    print(f"[表述者] {narrated.stop_reason} · {len(narrated.rounds)} 轮")
    for item in narrated.rounds:
        print(f"         第{item.index}轮 {item.action} ok={item.ok} {item.note}")
    draft = getattr(narrated.payload, "draft", None) if narrated.payload else None
    if draft:
        print("\n[草稿]\n" + draft)

    # ---------------------------------------------------------- 五件套产物
    # 三个角色跑完只是「有了观察与结论」，正式交付物由确定性引擎渲染：
    # 同一份输入 → 同一份 HTML/报告/证据台账/行动与复测/数据 JSON。
    from packages.evidence_engine.service import EvidenceEngineService

    args.out.mkdir(parents=True, exist_ok=True)
    payload_path = args.out / f"payload-{mode}.json"
    payload_path.write_text(
        json.dumps(engine_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    artifacts_dir = args.out / f"artifacts-{mode}"
    summary = EvidenceEngineService().analyze_file(payload_path, artifacts_dir)
    print(f"[产物] {artifacts_dir}")
    for filename, item in summary.artifacts.items():
        print(f"         {filename:34} {item.size_bytes:>7} B  sha256={item.sha256[:12]}")

    # ---------------------------------------------------------------- 留痕
    report = {
        "mode": mode,
        "sources": [str(path) for path in paths],
        "observer": observed.as_dict(),
        "calculator": calculated.as_dict(),
        "narrator": narrated.as_dict(),
        "metrics": metrics,
        "evidence_count": len(calculated.payload.evidence_ids),
        "draft": draft,
        "artifacts": {
            filename: {"path": item.path, "sha256": item.sha256, "size_bytes": item.size_bytes}
            for filename, item in summary.artifacts.items()
        },
    }
    target = args.out / f"agents-{mode}.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n[留痕] {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
