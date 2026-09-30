"""阶段 13.5 验收：模型数据出境开关。

核心断言：``local_only`` 下所有外部 Provider 调用在**代码层**被阻止，
而不是靠文档约定或运维自觉。
"""

from __future__ import annotations

import pytest

from packages.model_gateway import (
    AsrRequest,
    ChatMessage,
    ChatRequest,
    EgressDenied,
    EgressPolicy,
    InvocationContext,
)
from packages.model_gateway.egress import (
    ENV_VAR,
    MEDIA_CHANNEL,
    TEXT_CHANNEL,
    channel_allowed,
    guard_external_call,
    parse_policy,
    resolve_policy,
)
from packages.model_gateway.funasr_http import FunAsrHttpAdapter
from packages.model_gateway.openai_compatible import OpenAICompatibleAdapter
from packages.model_gateway.raw_responses import DirectoryRawResponseSink


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每个用例都从"未配置"开始，避免相互污染。"""

    monkeypatch.delenv(ENV_VAR, raising=False)


def _chat_request() -> ChatRequest:
    return ChatRequest(
        messages=[ChatMessage(role="user", content="hello")],
        context=InvocationContext(prompt_version="p", config_version="c"),
        response_schema={"type": "object"},
    )


# ---------------------------------------------------------------- 策略解析


def test_defaults_to_local_only():
    """没有显式配置时，最严格的策略生效。"""

    assert resolve_policy() is EgressPolicy.LOCAL_ONLY


def test_unrecognised_configuration_fails_closed(monkeypatch):
    """配置写错不能变成"放行"——这是最常见的误配置路径。"""

    monkeypatch.setenv(ENV_VAR, "yes-please-send-everything")
    assert resolve_policy() is EgressPolicy.LOCAL_ONLY
    assert parse_policy("nonsense") is EgressPolicy.LOCAL_ONLY
    assert parse_policy("") is EgressPolicy.LOCAL_ONLY


def test_env_var_is_respected(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "text_external_allowed")
    assert resolve_policy() is EgressPolicy.TEXT_EXTERNAL_ALLOWED


# ---------------------------------------------------------------- 通道规则


def test_local_only_blocks_both_channels():
    for channel in (TEXT_CHANNEL, MEDIA_CHANNEL):
        assert channel_allowed(EgressPolicy.LOCAL_ONLY, channel) is False
        with pytest.raises(EgressDenied) as excinfo:
            guard_external_call(channel, policy=EgressPolicy.LOCAL_ONLY, provider="probe")
        assert excinfo.value.code == "EGRESS_DENIED"
        assert excinfo.value.policy == "local_only"
        assert excinfo.value.channel == channel


def test_text_policy_still_blocks_media():
    """允许文本外发 ≠ 允许把课堂影像发出去。"""

    assert channel_allowed(EgressPolicy.TEXT_EXTERNAL_ALLOWED, TEXT_CHANNEL) is True
    assert channel_allowed(EgressPolicy.TEXT_EXTERNAL_ALLOWED, MEDIA_CHANNEL) is False
    guard_external_call(
        TEXT_CHANNEL, policy=EgressPolicy.TEXT_EXTERNAL_ALLOWED, provider="probe"
    )
    with pytest.raises(EgressDenied):
        guard_external_call(
            MEDIA_CHANNEL, policy=EgressPolicy.TEXT_EXTERNAL_ALLOWED, provider="probe"
        )


def test_media_policy_allows_both_channels():
    for channel in (TEXT_CHANNEL, MEDIA_CHANNEL):
        assert channel_allowed(EgressPolicy.MEDIA_EXTERNAL_ALLOWED, channel) is True


def test_unknown_channel_is_denied():
    """未登记的通道按不允许处理，避免新增通道时忘记授权。"""

    assert channel_allowed(EgressPolicy.MEDIA_EXTERNAL_ALLOWED, "telepathy") is False


# ---------------------------------------------------------------- 适配器兜底


def test_openai_adapter_blocks_call_under_local_only(monkeypatch, tmp_path):
    """适配器内部再挡一层：调用方漏检也发不出去。"""

    monkeypatch.setenv(ENV_VAR, "local_only")
    adapter = OpenAICompatibleAdapter(
        api_key="test-key",
        base_url="https://example.invalid/v1",
        model="test-model",
        raw_response_sink=DirectoryRawResponseSink(tmp_path),
    )
    with pytest.raises(EgressDenied) as excinfo:
        adapter.chat(_chat_request())
    assert excinfo.value.provider == "openai-compatible"
    assert excinfo.value.channel == TEXT_CHANNEL


def test_openai_adapter_blocks_media_under_text_only_policy(monkeypatch, tmp_path):
    """文本策略下，视觉调用同样要被拦住。"""

    from packages.model_gateway import VisionRequest

    monkeypatch.setenv(ENV_VAR, "text_external_allowed")
    adapter = OpenAICompatibleAdapter(
        api_key="test-key",
        base_url="https://example.invalid/v1",
        model="test-model",
        raw_response_sink=DirectoryRawResponseSink(tmp_path),
    )
    request = VisionRequest(
        image_refs=["https://example.invalid/a.png"],
        instruction="describe",
        context=InvocationContext(prompt_version="p", config_version="c"),
    )
    with pytest.raises(EgressDenied):
        adapter.observe(request)


def test_funasr_adapter_blocks_remote_endpoint_under_local_only(monkeypatch, tmp_path):
    """指向别的主机的 ASR 服务，在 local_only 下必须被拦住。"""

    monkeypatch.setenv(ENV_VAR, "local_only")
    adapter = FunAsrHttpAdapter(
        base_url="http://192.168.1.20:9999",
        raw_response_sink=DirectoryRawResponseSink(tmp_path),
    )
    request = AsrRequest(
        audio_ref="does-not-exist.wav",
        language="zh",
        context=InvocationContext(prompt_version="p", config_version="c"),
    )
    with pytest.raises(EgressDenied) as excinfo:
        adapter.transcribe(request)
    assert excinfo.value.provider == "funasr-http-local"
    assert excinfo.value.channel == MEDIA_CHANNEL


def test_funasr_adapter_allows_loopback_endpoint_under_local_only(monkeypatch, tmp_path):
    """跑在本机 127.0.0.1 上的 ASR 不产生数据出境，因此不受策略约束。

    这与指向内网其它机器的情况必须区分开——判据是地址，不是名字。
    """

    monkeypatch.setenv(ENV_VAR, "local_only")
    adapter = FunAsrHttpAdapter(
        base_url="http://127.0.0.1:9999",
        raw_response_sink=DirectoryRawResponseSink(tmp_path),
    )
    assert adapter.is_local_endpoint is True
