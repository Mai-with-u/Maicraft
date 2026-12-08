"""OpenAI 兼容客户端适配层测试：空参数工具的 schema 兜底、鉴权与地址归一。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from maicraft.llm.clients.openai.client import OpenAIClient
from maicraft.llm.clients.openai.compat import build_openai_compatible_client_config
from maicraft.llm.payload import GenerateRequest, ToolSpec
from tests.fakes import FakeClient


def make_sdk_response(content: str = "好的") -> Any:
    message = SimpleNamespace(content=content, tool_calls=[])
    choice = SimpleNamespace(message=message, finish_reason="stop")
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    return SimpleNamespace(choices=[choice], usage=usage, model="test-identifier")


async def test_empty_parameter_tool_gets_object_schema() -> None:
    """无参数工具（空 parameters）发请求时补齐空对象 schema——DeepSeek 对缺失直接 400。"""
    fake = FakeClient(make_sdk_response())
    client = OpenAIClient({"name": "p", "base_url": "http://localhost:9/v1", "api_key": "k"})
    client.client = fake

    request = GenerateRequest(tools=[ToolSpec(name="observe", description="看", parameters={})])
    await client.generate(request, model="test-identifier")

    sent = fake.chat.completions.kwargs
    assert sent["tools"] == [
        {
            "type": "function",
            "function": {"name": "observe", "description": "看", "parameters": {"type": "object", "properties": {}}},
        }
    ]
    assert sent["tool_choice"] == "auto"


def test_auth_type_header_moves_key_into_headers() -> None:
    """header 鉴权：密钥不放 api_key 参数，放进自定义请求头。"""
    config = build_openai_compatible_client_config(
        {
            "name": "p",
            "base_url": "example.com/v1",
            "api_key": "secret",
            "auth_type": "header",
            "auth_header_name": "X-Api-Key",
            "auth_header_prefix": "",
        }
    )
    assert config.api_key == ""
    assert config.default_headers == {"X-Api-Key": "secret"}
    # 缺协议时补全 http://，尾部斜杠去掉
    assert config.base_url == "http://example.com/v1"
