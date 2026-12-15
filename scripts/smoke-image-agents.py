"""生产链路冒烟：用真实图片跑一次 image 任务，确认三智能体在 worker 里生效。

与 ``run-agents.py`` 的区别：
* ``run-agents.py`` 直接调三个角色的循环，验证「角色能不能转」；
* 本脚本走 HTTP + 真实 worker，验证「生产链路上这三个角色真的被用到」：
  帧级重试、计算者自检、五件套渲染……

用法：
    .venv\\Scripts\\python.exe scripts\\smoke-image-agents.py --image "..\\国赛\\...\\01_02-00_student.jpg"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PORT = 8017
BASE = f"http://127.0.0.1:{PORT}"


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost,open.bigmodel.cn"
    env["PYTHONIOENCODING"] = "utf-8"
    path = ROOT / ".env.local"
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env.setdefault(key.strip(), value.strip())
    return env


def opener() -> urllib.request.OpenerDirector:
    # 本机代理会把 127.0.0.1 的健康检查拦成 502，这里必须绕过。
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def wait_ready(deadline: float = 120.0) -> bool:
    started = time.time()
    while time.time() - started < deadline:
        try:
            with opener().open(BASE + "/health", timeout=2) as resp:
                if resp.status < 500:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(1.0)
    return False


def api(method: str, path: str, token: str, body: dict | None = None, headers: dict | None = None):
    payload = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=payload, method=method)
    request.add_header("Authorization", "Bearer " + token)
    request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    with opener().open(request, timeout=120) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", type=Path, required=True)
    args = parser.parse_args()

    env = load_env()
    image: Path = args.image
    payload_bytes = image.read_bytes()
    print(f"[素材] {image.name} {len(payload_bytes) // 1024} KB")

    # 起服务（与 ui_driver 同一套：同一进程内起、跑完关）
    log = open(ROOT / "runs" / "smoke-image.log", "w", encoding="utf-8")  # noqa: SIM115
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "apps.api.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        if not wait_ready():
            print("API 未就绪，见 runs/smoke-image.log")
            return 1

        import sqlite3

        from apps.api.auth import TokenService

        # 用户/工作区从本地库读：签令牌比猜密码快，也不会碰坏任何账号。
        con = sqlite3.connect("file:" + str(ROOT / "storage" / "evidenceclass-local.db") + "?mode=ro", uri=True)
        workspace_raw, user_raw = con.execute(
            "select workspace_id, user_id from workspace_members limit 1"
        ).fetchone()
        con.close()
        token = TokenService(env["EVIDENCECLASS_AUTH_SECRET"]).issue(
            user_id=UUID(str(user_raw).replace("-", "")),
            workspace_id=UUID(str(workspace_raw).replace("-", "")),
        )

        job = api(
            "POST",
            "/api/v1/jobs",
            token,
            {"mode": "image", "goal": "观察这张课堂画面并给出可核查的描述性指标"},
            {"Idempotency-Key": "smoke-image-" + uuid4().hex[:8]},
        )
        job_id = job["job_id"]
        print(f"[任务] {job_id}")

        ticket = api(
            "POST",
            f"/api/v1/jobs/{job_id}/assets/uploads",
            token,
            {"expected_mime": "image/jpeg", "max_size_bytes": 5_000_000},
        )
        request = urllib.request.Request(
            BASE + f"/api/v1/jobs/{job_id}/assets/uploads/{ticket['upload_id']}/blob",
            data=payload_bytes,
            method="PUT",
        )
        request.add_header("Authorization", "Bearer " + token)
        request.add_header("Content-Type", "image/jpeg")
        with opener().open(request, timeout=120):
            pass
        api(
            "POST",
            f"/api/v1/jobs/{job_id}/assets/uploads/{ticket['upload_id']}/complete",
            token,
            {
                "expected_size_bytes": len(payload_bytes),
                "expected_sha256": hashlib.sha256(payload_bytes).hexdigest(),
            },
        )
        api(
            "POST",
            f"/api/v1/jobs/{job_id}/start",
            token,
            None,
            {"Idempotency-Key": "smoke-image-start-" + job_id[:8]},
        )

        detail = {}
        for _ in range(120):
            detail = api("GET", f"/api/v1/jobs/{job_id}", token)
            if detail["status"] in {"SUCCEEDED", "NEEDS_REVIEW", "FAILED", "CANCELLED"}:
                break
            time.sleep(2)

        print(f"[状态] {detail.get('status')} · 证据 {detail.get('evidence_count')} 条"
              f" · 进度 {detail.get('progress')}%")
        if detail.get("error_code"):
            print(f"[错误] {detail['error_code']} · {detail.get('error_message')}")

        # 事件接口在部分版本返回 SSE 流，不是 JSON；取不到不算失败。
        try:
            events = api("GET", f"/api/v1/jobs/{job_id}/events", token) or []
        except Exception as exc:  # noqa: BLE001
            print(f"[事件] 未取到（{type(exc).__name__}）")
            events = []
        kinds = sorted({str(item.get("event_type")) for item in (events or []) if item.get("event_type")})
        role_events = [k for k in kinds if k.startswith("job.metrics") or k.startswith("job.frames")
                       or k.startswith("job.claims")]
        print(f"[角色事件] {role_events or '无'}")

        artifacts = api("GET", f"/api/v1/jobs/{job_id}/artifacts", token)
        print("[产物]")
        for item in artifacts or []:
            print(f"         {item.get('kind'):16} {(item.get('size_bytes') or 0):>7} B")
        print(json.dumps({"job_id": job_id, "status": detail.get("status"),
                          "events": role_events,
                          "artifacts": [a.get("kind") for a in artifacts or []]}, ensure_ascii=False))
        return 0 if detail.get("status") in {"SUCCEEDED", "NEEDS_REVIEW"} else 2
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())
