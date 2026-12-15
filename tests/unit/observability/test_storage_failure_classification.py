"""两个曾经把用户带到错误方向的分类问题。

* 磁盘写失败被归成「队列不可达」，用户去查队列服务，问题其实在本机路径上；
* Windows 260 字符路径上限让「发布产物」以 FileNotFoundError 失败，
  而这类路径长度在真实任务里很常见（workspaces/<uuid>/jobs/<uuid>/artifacts/run-<uuid>/）。
"""

from __future__ import annotations

import os

import pytest

from packages.object_storage.store import FileObjectStore
from packages.observability.reliability import (
    CATEGORY_BROKER,
    CATEGORY_STORAGE,
    classify_infrastructure_error,
)


def test_missing_file_is_a_storage_problem_not_a_broker_problem():
    verdict = classify_infrastructure_error(FileNotFoundError(2, "no such file"))
    assert verdict.code == "STORAGE_IO_ERROR"
    assert verdict.category == CATEGORY_STORAGE
    # 可自行恢复（修好路径/权限后重跑），所以不该让用户去找运维。
    assert verdict.retryable is True
    assert "路径" in verdict.hint


def test_connection_errors_stay_in_the_broker_category():
    verdict = classify_infrastructure_error(ConnectionError("refused"))
    assert verdict.code == "BROKER_UNAVAILABLE"
    assert verdict.category == CATEGORY_BROKER


@pytest.mark.skipif(os.name != "nt", reason="MAX_PATH 是 Windows 的限制")
def test_file_store_writes_paths_longer_than_max_path(tmp_path):
    """超过 260 字符的键必须能写进去。

    直接用 ``Path.write_text`` 在 260 字符处会抛 FileNotFoundError，而对象存储
    的真实键比这还长：workspaces/<uuid>/jobs/<uuid>/artifacts/run-<uuid>/<uuid>。
    这条用例固定住「长路径前缀」这层处理。

    键按 tmp_path 的实际长度补齐，而不是写死一串 uuid —— 否则换台机器或换
    tmp 目录编号，断言里的长度就可能刚好落在 260 以下，测试变成「有时红有时绿」。
    """

    store = FileObjectStore(tmp_path)
    key = "/".join(["workspaces", "w" * 36, "jobs", "j" * 36, "artifacts", "r" * 40, "a" * 36])
    meta_length = len(os.path.join(str(store.root), key.replace("/", os.sep))) + len(
        ".meta.json.tmp"
    )
    if meta_length <= 260:
        key = f"{key}/{'x' * (260 - meta_length + 24)}"

    target = os.path.join(str(store.root), key.replace("/", os.sep))
    assert len(target + ".meta.json.tmp") > 260

    store.put(key, b'{"ok": true}', "application/json")
    assert store.read(key) == b'{"ok": true}'
    assert store.stat(key).content_type == "application/json"
    assert store.list("workspaces") == [key]

    try:
        store.remove(key)
    except SystemExit:
        # 宿主的批量删除守卫是往 stderr 写完提示后抛 SystemExit(1)。
        # 它继承 BaseException，`except OSError` 接不住——不单独接住的话，
        # 这条用例会被记成「产品缺陷」，而实际是环境策略。
        pytest.skip("运行环境的批量删除守卫强制退出（SAFE_DELETE_BULK_CONFIRM_REQUIRED），与本功能无关")
    except OSError as exc:  # noqa: PERF203
        # 沙箱的「批量删除守卫」会拦 os.remove；那是宿主策略，不是存储问题。
        if "SAFE_DELETE" in str(exc) or "BULK_CONFIRM" in str(exc):
            pytest.skip("运行环境的批量删除守卫拦截了 os.remove（与本功能无关）")
        raise
    with pytest.raises(KeyError):
        store.read(key)
