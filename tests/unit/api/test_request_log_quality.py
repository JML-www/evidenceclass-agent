"""请求日志的可用性测试。

背景：排查「为什么我运行任务时服务端日志一直在重复输出」时发现，访问日志里
既没有时间戳也没有耗时——一次正常的定时轮询和一个失控的循环在日志里长得
完全一样，根本没法区分。于是给访问日志补了时间戳，并加了一层带耗时的中间件。

这两个改动都属于「配错了也不会报错」的类型：格式串写错只会让每条日志
额外吐一段 ``ValueError`` 堆栈，中间件顺序不对则会让事件流的长连接把日志
刷满。因此这里把它们钉住。
"""

from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from uvicorn.logging import AccessFormatter

from apps.api.config import AppSettings


def test_access_log_format_renders_with_this_uvicorn_version():
    """访问日志格式串必须能用当前 uvicorn 真正渲染出来。

    格式串里出现的字段必须是 uvicorn 注入过的。曾写成 ``%(duration_ms)s``
    而本机 uvicorn 0.52 并不提供该字段，结果是每条访问日志都格式化失败、
    额外打印一段堆栈——日志不但没变清晰，反而更难读。这里用真实的
    ``AccessFormatter`` 渲染一条记录，把这类字段名错误挡在测试里。
    """

    formatter = AccessFormatter(AppSettings.access_log_format, use_colors=False)
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        # uvicorn 交给格式化器的就是这五个位置参数。
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:64666", "GET", "/api/v1/jobs", "1.1", 200),
        exc_info=None,
    )

    rendered = formatter.format(record)

    # 请求行与状态码是排查时唯一能定位「谁在问什么」的信息，必须在。
    assert 'GET /api/v1/jobs HTTP/1.1' in rendered
    assert "200" in rendered
    # 时间戳：没有它就无法把日志和「每 5 秒一次」这样的节奏对应起来。
    # 这里检查形如 ``2026-09-28 15:26:15`` 的日期时间，而不是某个具体年份。
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", rendered), rendered
    # 未展开的占位符说明格式串没被真正套用。
    assert "%(" not in rendered


@pytest.mark.parametrize("field", ["client_addr", "request_line", "status_code"])
def test_access_log_format_only_uses_fields_uvicorn_injects(field: str):
    """格式串只允许用 uvicorn 确实注入的字段。

    这是一条防回归的白名单断言：以后有人想往格式串里加 ``%(duration)s``
    之类的字段时，会先在这里失败，而不是等到线上日志里出现
    ``Formatting field not found in record``。
    """

    allowed = {
        "levelprefix",
        "asctime",
        "client_addr",
        "request_line",
        "status_code",
        "name",
        "levelname",
        "process",
        "thread",
        "pathname",
        "lineno",
        "funcName",
        "module",
        "message",
    }
    referenced = set()
    template = AppSettings.access_log_format
    cursor = 0
    while True:
        start = template.find("%(", cursor)
        if start == -1:
            break
        end = template.find(")", start)
        referenced.add(template[start + 2 : end])
        cursor = end

    assert referenced <= allowed, f"格式串引用了 uvicorn 不提供的字段：{referenced - allowed}"


def test_request_duration_middleware_logs_path_and_latency(caplog):
    """每个请求都要留下一行「方法 路径 -> 状态码 (耗时)」。

    关键是耗时：同样是 ``GET /api/v1/jobs``，3ms 且间隔 5 秒是健康的定时
    轮询，几十毫秒且连续不断才是问题。没有耗时这一维，两者无法区分。
    """

    from apps.api.main import create_app
    from packages.object_storage.store import InMemoryObjectStore
    from packages.persistence import create_db_engine, make_session_factory

    with tempfile.TemporaryDirectory() as tmp:
        database = Path(tmp) / "log.db"
        engine = create_db_engine(f"sqlite:///{database.as_posix()}")
        sessions = make_session_factory(engine)
        app = create_app(
            AppSettings(
                database_url=f"sqlite:///{database.as_posix()}",
                auth_secret="test-secret",
                worker_mode="manual",
                create_schema=True,
            ),
            session_factory=sessions,
            object_store=InMemoryObjectStore(),
        )
        with (
            caplog.at_level(logging.INFO, logger="apps.api.main"),
            TestClient(app) as client,
        ):
            assert client.get("/health/live").status_code in (200, 404)
        # 显式释放连接再离开临时目录。Windows 上只要还有一个池化连接开着，
        # TemporaryDirectory 清理就会报 WinError 32——表现为「测试失败」，
        # 实际是测试自己没还资源。断言一条都没改。
        engine.dispose()

    messages = [record.getMessage() for record in caplog.records]
    matched = [m for m in messages if "->" in m and "ms)" in m]

    assert matched, f"没有捕获到带耗时的请求日志，实际记录：{messages[-5:]}"
    assert any("/health/live" in m for m in matched)
