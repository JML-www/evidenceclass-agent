"""模型加载：缓存键与预热的行为契约。

本机实测（2026-11-13，Qwen3.5-0.8B / CPU）：冷加载 45.7 秒、同进程再加载 6.9 秒、
一次短生成 3.8 秒。所以这里要保证两件事：

1. 同一进程内同一配置**只加载一次**（否则每个任务都付 45 秒）；
2. 换了权重路径必须重新加载（否则「换了模型但输出没变」，比慢更难查）。
"""

from __future__ import annotations

import pytest

from apps.worker.runtime_bootstrap import (
    _adapter_cache_key,
    clear_adapter_cache,
    warmup_models,
)
from packages.model_gateway import TEXT, VISION
from packages.model_gateway.catalog import LOCAL_QWEN_PROVIDER, catalog


def _local_spec():
    for spec in catalog():
        if spec.provider == LOCAL_QWEN_PROVIDER:
            return spec
    pytest.skip("本版本的目录里没有本地模型条目")


def test_cache_key_changes_with_the_weight_path(monkeypatch):
    """只按 provider/id 缓存，会导致换路径后仍用旧权重。"""

    spec = _local_spec()
    monkeypatch.setenv("LOCAL_QWEN_MODEL_PATH", r"E:\models\a")
    first = _adapter_cache_key(spec, VISION)
    monkeypatch.setenv("LOCAL_QWEN_MODEL_PATH", r"E:\models\b")
    second = _adapter_cache_key(spec, VISION)

    assert first != second
    assert r"E:\models\b" in second[1]


def test_same_path_and_capability_share_one_key(monkeypatch):
    spec = _local_spec()
    monkeypatch.setenv("LOCAL_QWEN_MODEL_PATH", r"E:\models\a")

    assert _adapter_cache_key(spec, VISION) == _adapter_cache_key(
        spec, VISION
    )
    # 不同能力是不同适配器，不能共用（视觉与纯文本的调用形态不一样）。
    assert _adapter_cache_key(spec, VISION) != _adapter_cache_key(
        spec, TEXT
    )


def test_warmup_reports_without_loading_a_real_model(monkeypatch):
    """预热失败必须返回结果而不是抛异常——它只是优化，不是启动前置条件。"""

    clear_adapter_cache()

    def _explode(*_args, **_kwargs):
        raise RuntimeError("no weights in CI")

    monkeypatch.setattr("apps.worker.runtime_bootstrap._cached_adapter", _explode)

    report = warmup_models()

    assert report, "预热应回报每个能力的状态"
    assert all(item["ok"] is False for item in report.values())
    assert all("no weights in CI" in item["error"] for item in report.values())
