"""LLM 引擎的回退链与重试决策表测试：用假 provider 客户端，不联网。"""

from __future__ import annotations

from typing import Any

import pytest
from loguru import logger as loguru_logger

from maicraft.llm.engine import LLMEngine
from maicraft.llm.errors import (
    FatalError,
    LLMTimeoutError,
    RetryableError,
)
from maicraft.llm.payload import GenerateRequest, Response, ToolCall, Usage
from tests.fakes import FakeProviderClient

# 重试退避不真等：provider retry_delay 置 0；两个模型构成回退链
CONFIG: dict[str, Any] = {
    "providers": [
        {"name": "test-provider", "base_url": "http://localhost:9/v1", "api_key": "test-key", "retry_delay": 0.0}
    ],
    "models": [
        {"name": "test-model", "model_identifier": "test-identifier", "provider": "test-provider"},
        {"name": "backup", "model_identifier": "backup-identifier", "provider": "test-provider"},
    ],
    "profiles": {
        "agent": {"model_list": ["test-model", "backup"]},
        "digest": {"model_list": ["test-model", "backup"]},
    },
}


def text_response(content: str = "备用模型的话") -> Response:
    return Response(success=True, content=content, model="test-identifier", finish_reason="stop")


def make_engine(provider: FakeProviderClient, **kwargs: Any) -> LLMEngine:
    return LLMEngine(CONFIG, client_factory=lambda cfg: provider, **kwargs)


class WarningSink:
    """loguru 的告警收集器：记录 WARNING 及以上消息，供断言（pytest 的 caplog 收不到 loguru）。"""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def __call__(self, message: Any) -> None:
        self.messages.append(str(message))


async def test_fatal_error_on_primary_fails_over_to_backup() -> None:
    """主模型不可恢复失败（鉴权 401）不重试，直接切备用模型并成功返回。"""
    provider = FakeProviderClient(
        [FatalError("请求被服务端拒绝（HTTP 401）：鉴权失败", status_code=401), text_response()]
    )
    engine = make_engine(provider)

    response = await engine.generate("你好")

    assert response.success is True
    assert response.content == "备用模型的话"
    # 响应 model 归一为实际服务的模型注册名，不是响应自报名
    assert response.model == "backup"
    assert [model for model, _request in provider.requests] == ["test-identifier", "backup-identifier"]


async def test_retryable_error_retries_same_model_before_failover() -> None:
    """限流 429 是可重试失败：同一模型上限内重试（首次 + 3 次重试），仍失败才切下一个。"""
    provider = FakeProviderClient([RetryableError("429")] * 4 + [text_response()])
    engine = make_engine(provider)

    response = await engine.generate("你好")

    assert response.success is True
    # 第一个模型带首次尝试共 4 次（max_retries=3）后切到第二个模型，一次成功
    assert len(provider.requests) == 5


async def test_timeout_error_switches_without_retry() -> None:
    """单次请求超时不重试，直接切下一个模型。"""
    provider = FakeProviderClient([LLMTimeoutError("LLM 请求超时"), text_response()])
    engine = make_engine(provider)

    response = await engine.generate("你好")

    assert response.success is True
    assert len(provider.requests) == 2


async def test_all_models_failed_returns_failure_and_logs_fatal_alert() -> None:
    """全部候选模型失败：返回失败响应；致命类别（鉴权 401）带 fault_kind，日志有告警。"""
    messages: list[str] = []
    handler_id = loguru_logger.add(messages.append, level="WARNING")
    try:
        provider = FakeProviderClient(
            [FatalError("HTTP 401", status_code=401), FatalError("HTTP 401", status_code=401)]
        )
        engine = make_engine(provider)

        response = await engine.generate("你好")
    finally:
        loguru_logger.remove(handler_id)

    assert response.success is False
    assert response.fault_kind == "auth"
    assert "全部模型失败" in str(response.error)
    assert any("LLM 全部模型失败" in message for message in messages)


async def test_transient_all_failed_maps_to_no_fault_kind() -> None:
    """全部候选模型都因瞬时失败倒下：fault_kind 为空（可重试瞬时错误）。"""
    provider = FakeProviderClient([RetryableError("429")] * 8)
    engine = make_engine(provider)

    response = await engine.generate("你好")

    assert response.success is False
    assert response.fault_kind is None


async def test_account_error_alert_throttled() -> None:
    """账户级错误（402）切换成功时记一条运营告警；5 分钟节流窗口内不重发。"""
    sink = WarningSink()
    handler_id = loguru_logger.add(sink, level="WARNING")
    try:
        provider = FakeProviderClient([FatalError("余额不足", status_code=402), text_response()])
        engine = make_engine(provider)

        await engine.generate("你好")
        assert any("账户级错误" in message for message in sink.messages)
        sink.messages.clear()
        await engine.generate("你好")
        assert not any("账户级错误" in message for message in sink.messages)
    finally:
        loguru_logger.remove(handler_id)


async def test_digest_profile_uses_same_chain() -> None:
    """digest 提炼档走自己的 model_list，与主档互不影响。"""
    provider = FakeProviderClient([text_response("提炼结果")])
    engine = make_engine(provider)

    response = await engine.generate("整理一下", profile="digest")

    assert response.success is True
    assert response.content == "提炼结果"


async def test_unknown_profile_fails_fast() -> None:
    """未知 profile 硬错，不静默兜底。"""
    provider = FakeProviderClient()
    engine = make_engine(provider)

    with pytest.raises(ValueError, match="未配置"):
        await engine.generate("你好", profile="planner")


async def test_tools_and_system_are_normalized_into_request() -> None:
    """system 消息折叠进请求的独立 system 参数；OpenAI 线协议工具声明解包成中立 ToolSpec。"""
    provider = FakeProviderClient([text_response()])
    engine = make_engine(provider)

    await engine.generate(
        [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "看看周围"},
        ],
        tools=[{"type": "function", "function": {"name": "observe", "description": "看", "parameters": {}}}],
    )

    request = provider.requests[0][1]
    assert isinstance(request, GenerateRequest)
    assert request.system == "你是助手"
    assert [message.role for message in request.messages] == ["user"]
    assert request.tools[0].name == "observe"
    # 无参数工具的空 parameters 保持空——适配端补齐空对象 schema（DeepSeek 对缺失直接 400）
    assert request.tools[0].parameters == {}


async def test_image_url_content_becomes_image_part() -> None:
    """消息里的 image_url 分段转成内联 ImagePart（maicraft 的图直接随消息发送）。"""
    provider = FakeProviderClient([text_response()])
    engine = make_engine(provider)

    await engine.generate(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "这是什么"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,xxx"}},
                ],
            }
        ]
    )

    request = provider.requests[0][1]
    assert request.messages[0].parts[0].text == "这是什么"
    assert request.messages[0].parts[1].image == "data:image/png;base64,xxx"


async def test_temperature_falls_back_to_profile_default() -> None:
    """调用方未显式给温度时用 profile 档默认值；显式给的零温度不回退。"""
    provider = FakeProviderClient([text_response(), text_response()])
    engine = make_engine(provider)

    await engine.generate("你好")
    assert provider.requests[0][1].temperature == 0.3

    await engine.generate("你好", temperature=0.0)
    assert provider.requests[1][1].temperature == 0.0


async def test_tool_call_arguments_error_kept_for_self_correction() -> None:
    """历史里参数不是合法 JSON 的工具调用保留原文喂回，供模型自纠。"""
    provider = FakeProviderClient([text_response()])
    engine = make_engine(provider)

    await engine.generate(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "function": {"name": "look", "arguments": "{bad json"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ]
    )

    request = provider.requests[0][1]
    call = request.messages[0].tool_calls[0]
    assert call.raw_arguments == "{bad json"


class RecordingObserver:
    """观测出库器替身：只记下每次 record 的字段，供断言成功/失败出口各调一次。"""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record(self, **record: Any) -> None:
        self.records.append(record)


async def test_recorder_called_on_success_and_failure_exits() -> None:
    """成功与全部失败出口各调一次观测出库器；观测器缺省（None）不影响调用。"""
    observer = RecordingObserver()
    provider = FakeProviderClient([text_response()])
    engine = make_engine(provider, recorder=observer)

    await engine.generate("你好")
    assert len(observer.records) == 1
    assert observer.records[0]["result"].success is True

    failing = FakeProviderClient([FatalError("HTTP 401", status_code=401), FatalError("HTTP 401", status_code=401)])
    engine2 = make_engine(failing, recorder=observer)
    result = await engine2.generate("你好")
    assert result.success is False
    assert len(observer.records) == 2
    assert observer.records[1]["result"].success is False


async def test_profile_context_window_is_min_of_list() -> None:
    """上下文预算按名单内已配置窗口的最小值取。"""
    config = {
        "providers": [{"name": "p", "base_url": "http://x/v1"}],
        "models": [
            {"name": "big", "model_identifier": "a", "provider": "p", "context_window": 8192},
            {"name": "small", "model_identifier": "b", "provider": "p", "context_window": 4096},
        ],
        "profiles": {"agent": {"model_list": ["big", "small"]}, "digest": {"model_list": ["big", "small"]}},
    }
    engine = LLMEngine(config, client_factory=lambda cfg: FakeProviderClient())
    assert engine.get_profile_context_window() == 4096


async def test_is_profile_visual_reads_first_model() -> None:
    """视觉能力按主模型（回退链首位）声明判定。"""
    config = {
        "providers": [{"name": "p", "base_url": "http://x/v1"}],
        "models": [{"name": "big", "model_identifier": "a", "provider": "p", "visual": True}],
        "profiles": {"agent": {"model_list": ["big"]}, "digest": {"model_list": ["big"]}},
    }
    engine = LLMEngine(config, client_factory=lambda cfg: FakeProviderClient())
    assert engine.is_profile_visual() is True


def test_tool_call_roundtrip_keeps_protocol_shape() -> None:
    """中立 ToolCall 转回 assistant 消息时参数回到 JSON 字符串。"""
    from maicraft.llm.payload import response_to_assistant_message

    response = Response(
        success=True,
        content=None,
        tool_calls=[ToolCall(id="call_1", name="observe", arguments={"radius": 8})],
    )
    message = response_to_assistant_message(response)
    assert message["tool_calls"][0]["function"]["arguments"] == '{"radius": 8}'


def test_usage_optional_fields_stay_none_when_absent() -> None:
    """用量字段：未上报的缓存/思考项保持 None，与"上报了 0"严格区分。"""
    usage = Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    assert usage.cache_hit_tokens is None
    assert usage.cache_miss_tokens is None
    assert usage.reasoning_tokens is None
