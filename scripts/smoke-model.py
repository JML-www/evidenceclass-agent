"""Verify the free model tier actually works, before anything depends on it.

Why a separate script
---------------------
The catalogue records what was measured in 2026-09.  Free tiers change without
notice — a model can be delisted, repriced, or start returning 429 under load.
A one-command check that prints latency, token counts and the parsed payload is
the difference between "the config looks right" and "a call succeeded".

What it checks
--------------
1. **text**   — one ``chat`` call, to confirm the key, the endpoint and the
   response schema all work.
2. **vision** — one ``observe_structured`` call against a real PNG, to confirm the
   six-label contract survives a round trip.  This is the call the whole evidence
   chain depends on.

Both calls record latency and tokens.  Cost is reported as ``unknown`` unless the
catalogue has a price, because the free tier's cost is a known zero while a paid
model's price is not something this script can guess.

Usage
-----
    .venv\\Scripts\\python.exe scripts\\smoke-model.py
    .venv\\Scripts\\python.exe scripts\\smoke-model.py --image path/to/frame.png

Exit code 1 when either call fails, so it can be used as a pre-flight check.
"""

from __future__ import annotations

import argparse
import base64
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.model_gateway import (  # noqa: E402
    TEXT,
    VISION,
    ChatMessage,
    ChatRequest,
    GlmAdapter,
    InvocationContext,
    api_key_from_env,
    base_url_from_env,
    default_for,
    free_pricing,
)
from packages.model_gateway.raw_responses import DirectoryRawResponseSink  # noqa: E402


def _load_env_local() -> None:
    """Load ``.env.local`` without adding a dotenv dependency.

    Only used by this script; the application loads its own configuration through
    ``AppSettings``.
    """

    path = ROOT / ".env.local"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        # Never overwrite something already exported in this shell.
        os.environ.setdefault(key, value)


def _sink() -> DirectoryRawResponseSink:
    return DirectoryRawResponseSink(ROOT / "runs" / "raw-responses" / "smoke")


def _report(label: str, ok: bool, detail: str) -> None:
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {label}: {detail}")


def check_text(model_id: str) -> bool:
    spec = default_for(TEXT) if not model_id else None
    target = model_id or (spec.id if spec else "")
    adapter = GlmAdapter(
        api_key=api_key_from_env(),
        model=target,
        capability=TEXT,
        raw_response_sink=_sink(),
        base_url=base_url_from_env(),
        pricing=free_pricing(),
        max_output_tokens=256,
    )
    started = time.perf_counter()
    try:
        result = adapter.chat(
            ChatRequest(
                messages=[
                    ChatMessage(role="system", content="只输出一个 JSON。"),
                    ChatMessage(role="user", content="把 {ok: true} 原样返回。"),
                ],
                context=InvocationContext(
                    prompt_version="smoke.v1",
                    config_version="smoke.v1",
                    timeout_seconds=60.0,
                    max_output_tokens=64,
                ),
                response_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                    "additionalProperties": False,
                },
            )
        )
    except Exception as exc:  # noqa: BLE001 - the point is to report any failure
        _report(f"text {target}", False, f"{type(exc).__name__}: {exc}")
        return False

    elapsed = time.perf_counter() - started
    usage = result.metadata.usage
    _report(
        f"text {target}",
        True,
        f"{elapsed:.1f}s, tokens in/out = {usage.input_tokens}/{usage.output_tokens}, "
        f"text={ (result.parsed.text or '')[:40]!r}",
    )
    return True


def check_vision(image_path: Path) -> bool:
    """Exercise the real ``ModelVisionBackend``, not a parallel code path.

    An earlier version of this script sent its own shortened instruction.  The
    six-label contract also requires at least one visible region per positive
    count and at least one stated limitation, so the shortened prompt produced a
    correctly-shaped-but-invalid payload and the failure looked like a model
    defect.  Testing through the production backend is the only way to know the
    integration works.
    """

    from packages.agent_runtime.model_backends import ModelVisionBackend
    from packages.agent_runtime.perception_tools import ObserveFramesRequest

    spec = default_for(VISION)
    adapter = GlmAdapter(
        api_key=api_key_from_env(),
        model=spec.id,
        capability=VISION,
        raw_response_sink=_sink(),
        base_url=base_url_from_env(),
        pricing=free_pricing(),
        max_output_tokens=spec.max_output_tokens,
    )

    raw = image_path.read_bytes()
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        _report(f"vision {spec.id}", False, f"{image_path.name} is not a valid PNG")
        return False
    image_ref = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")

    backend = ModelVisionBackend(adapter, name=f"vision:{spec.id}")
    started = time.perf_counter()
    try:
        result = backend.observe_frames(
            ObserveFramesRequest(frames=[(image_ref, 0)], instruction="")
        )
    except Exception as exc:  # noqa: BLE001
        _report(f"vision {spec.id}", False, f"{type(exc).__name__}: {exc}")
        return False

    elapsed = time.perf_counter() - started
    if not result.observed or not result.observations:
        _report(
            f"vision {spec.id}",
            False,
            "no frame produced an observation; limitations="
            f"{result.limitations[:1]}",
        )
        return False

    record = result.observations[0]
    labels = ", ".join(record.labels) or "(none)"
    _report(
        f"vision {spec.id}",
        True,
        f"{elapsed:.1f}s, visible_person_count={record.visible_person_count}, "
        f"labels=[{labels}]",
    )
    return True


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", help="PNG frame to send to the vision model")
    parser.add_argument("--text-model", default="", help="override the text model id")
    parser.add_argument("--skip-vision", action="store_true")
    args = parser.parse_args(argv)

    _load_env_local()

    if not api_key_from_env():
        print("GLM_API_KEY is not set; put it in .env.local or export it.")
        return 2

    image = Path(args.image) if args.image else (
        ROOT / "runs" / "_archive" / "stage5-visual-trials" / "trial_01.png"
    )

    print("free-tier smoke test")
    ok_text = check_text(args.text_model)
    ok_vision = True if args.skip_vision else check_vision(image)
    if not args.skip_vision and not image.exists():
        print(f"  [SKIP] vision: no sample image at {image}")
        ok_vision = True

    print()
    print("result:", "all checks passed" if (ok_text and ok_vision) else "at least one failed")
    return 0 if (ok_text and ok_vision) else 1


if __name__ == "__main__":
    raise SystemExit(main())
