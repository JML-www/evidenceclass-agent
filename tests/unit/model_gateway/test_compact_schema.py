"""把 JSON Schema 压成字段清单的契约测试。

背景：这类小模型（0.8B）会把整份 schema 的 `$defs` 原样抄回来当答案。
实测原始输出是 `{"$defs": {"ObservableLabelCount": {...}}}`——模型回答了
「schema 长什么样」，而不是「画面里有什么」。
"""

from __future__ import annotations

import json

from packages.media_pipeline.vision import ALLOWED_LABELS, LimitedVisionInference
from packages.model_gateway.local_qwen import _compact_schema, _shape_example, _skeleton_for


def test_real_vision_schema_becomes_a_readable_field_list():
    hint = _compact_schema(LimitedVisionInference.model_json_schema())

    # 机器产物一律不许出现在提示里：它们正是被照抄的东西。
    for artifact in ("$defs", "anyOf", "minimum", "maximum", "additionalProperties", "title"):
        assert artifact not in hint

    # 字段名与六个标签必须在，否则模型没法照格式回答。
    assert "visible_person_count" in hint
    assert "limitations" in hint
    for label in ALLOWED_LABELS:
        assert label in hint

    # 提示要短到小模型读得动。
    assert len(hint) < 600


def test_nested_object_is_inlined_one_level():
    schema = {
        "type": "object",
        "properties": {"frame": {"$ref": "#/$defs/Frame"}},
        "$defs": {
            "Frame": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "count": {"type": "integer"}},
            }
        },
    }

    assert _compact_schema(schema) == "frame{ id: string, count: integer }"


def test_array_of_objects_is_inlined_one_level():
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {"$ref": "#/$defs/Item"}}},
        "$defs": {
            "Item": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
            }
        },
    }

    assert _compact_schema(schema) == "items[ name: string ]"


def test_nullable_scalar_keeps_the_null_part():
    schema = {
        "type": "object",
        "properties": {
            "count": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        },
    }

    assert _compact_schema(schema) == "count: integer|null"


# --------------------------------------------------------------------------- #
# 空壳实例：小模型照着填，比描述结构可靠
# --------------------------------------------------------------------------- #
def test_skeleton_enumerates_every_required_label():
    """数组元素按枚举展开成六条。

    实测：骨架只放一条时，0.8B 只写「看到的那几个」，契约要求六条齐全，
    于是被判定不合格。不是模型看错，是提示没说清要列全。
    """

    skeleton = _shape_example(LimitedVisionInference.model_json_schema())

    labels = skeleton["labels"]
    assert len(labels) == len(ALLOWED_LABELS)
    assert [entry["label"] for entry in labels] == list(ALLOWED_LABELS)
    assert {"count", "regions", "confidence", "evidence"} <= set(labels[0])


def test_zero_count_does_not_claim_a_region():
    """契约明令：零/未知计数不能声称可见区域。

    骨架给 ``count: 0`` 配 ``regions: ["front"]`` 时，模型照抄就被全条判错——
    这类失败看起来像「模型乱写」，其实是样例本身违约。
    """

    labels = _shape_example(LimitedVisionInference.model_json_schema())["labels"]

    for entry in labels:
        assert entry["count"] is None
        assert entry["regions"] == []


def test_skeleton_is_a_valid_contract_instance():
    """空壳必须能通过契约校验，否则模型照抄必然失败。"""

    payload = json.loads(_skeleton_for(LimitedVisionInference.model_json_schema()))

    obj = LimitedVisionInference.model_validate(payload)
    assert len(obj.labels) == len(ALLOWED_LABELS)
    assert all(item.evidence for item in obj.labels)
    assert obj.limitations
