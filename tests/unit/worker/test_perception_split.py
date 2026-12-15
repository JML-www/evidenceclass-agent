"""观察与发布拆分的契约测试。

拆分的目的不是「看起来更整齐」，而是为了让生产链路能在跑编排图**之前**
先拿到真实上下文：图拿不到 payload 时，`compute_metrics` 只会记一句
"metrics not computed"，节点等于空转（`docs/planning/12-review-and-progress.md` 的 P0-2）。

这几条测试锁住两件事：
1. 没有存储/视觉模型时，观察阶段返回 ``None``，发布阶段一个字都不写；
2. 观察包里**不带**引擎结果——引擎属于图里的 `compute_metrics`，提前算一遍
   等于把图绕过去了。
"""

from __future__ import annotations

import dataclasses
from uuid import uuid4

import pytest

from apps.worker.runtime import RuntimeWorker, _PerceptionBundle


def _no_database():
    pytest.fail("观察/发布的分支不该访问数据库")


class _FakeStorage:
    """只记录有没有被写过产物。"""

    def __init__(self) -> None:
        self.publish_calls = 0

    def publish_artifacts(self, **_kwargs) -> None:  # noqa: ANN003
        self.publish_calls += 1


def test_collect_returns_none_when_storage_is_absent():
    """没有对象存储就没有素材可读，必须显式返回 None 而不是空观察。"""

    worker = RuntimeWorker(session_factory=_no_database)

    assert worker._collect_perception(uuid4(), uuid4(), "image") is None


def test_publish_writes_nothing_when_collection_yielded_nothing():
    """观察没成功时，发布阶段必须一件产物都不写。"""

    storage = _FakeStorage()
    worker = RuntimeWorker(session_factory=_no_database, storage=storage)  # type: ignore[arg-type]
    worker._collect_perception = lambda *args, **kwargs: None  # type: ignore[method-assign]

    worker._publish_perception_result(uuid4(), uuid4(), "image")

    assert storage.publish_calls == 0


def test_bundle_carries_no_engine_result():
    """引擎结果不能进观察包。

    一旦允许提前算引擎，图的 `compute_metrics` 就变成装饰品——而「删掉图上一个
    节点，任务照样成功」正是这次要修的病根。
    """

    field_names = {field.name for field in dataclasses.fields(_PerceptionBundle)}

    assert "engine_result" not in field_names
    assert {"payload", "report_text", "workspace_id"} <= field_names


def test_bundle_is_immutable():
    """观察包一旦产出就不该被后续步骤改写。"""

    bundle = _PerceptionBundle(
        workspace_id=uuid4(),
        payload={},
        report_text="",
        observed_count=0,
        model_name="fake",
        started_at=0.0,
        asset_ref="job.png",
    )

    with pytest.raises(dataclasses.FrozenInstanceError):
        bundle.payload = {}  # type: ignore[misc]
