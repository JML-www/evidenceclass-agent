"""本机端点与出境策略的关系。

FunASR 跑在 127.0.0.1 上时数据不出机器，不该被出境策略拦下；
一旦指向别的主机（哪怕是内网另一台机器），就重新受约束。
"""

from __future__ import annotations

import pytest

from packages.model_gateway.egress import is_loopback_endpoint
from packages.model_gateway.funasr_http import FunAsrHttpAdapter
from packages.model_gateway.raw_responses import InMemoryRawResponseSink


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9002",
        "http://localhost:9002",
        "http://[::1]:9002",
        "http://0.0.0.0:9002",
    ],
)
def test_loopback_endpoints_are_recognised(url):
    assert is_loopback_endpoint(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.20:9002",
        "https://api.example.com/v1",
        "http://10.0.0.5:8000",
        "not-a-url",
        "",
    ],
)
def test_non_loopback_endpoints_are_not_local(url):
    """指向别的主机（或无法解析）时按非本机处理，重新受出境策略约束。"""

    assert is_loopback_endpoint(url) is False


def test_local_funasr_is_marked_local():
    adapter = FunAsrHttpAdapter(
        base_url="http://127.0.0.1:9002", raw_response_sink=InMemoryRawResponseSink()
    )
    assert adapter.is_local_endpoint is True


def test_remote_funasr_is_not_local():
    adapter = FunAsrHttpAdapter(
        base_url="http://192.168.1.20:9002", raw_response_sink=InMemoryRawResponseSink()
    )
    assert adapter.is_local_endpoint is False
