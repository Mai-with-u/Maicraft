"""模型调用接缝（LLMClient）的接线测试：dict 形状、profile 接线、观测落库。

LLMClient 是调用方唯一入口：OpenAI 线协议 dict 进出，引擎做选型与故障
切换，观测出库挂在引擎的成功/失败出口。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from maicraft.llm import LLMClient
from maicraft.llm.errors import FatalError
from maicraft.llm.payload import Response, ToolCall, Usage
from maicraft.storage import open_local_store
from tests.fakes import FakeProviderClient, make_llm_config

# 重试退避不真等：provider retry_delay 置 0；两个模型构成回退链
CONFIG = make_llm_config(
    {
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
)


def make_client(provider: FakeProviderClient, tmp_path: Path | None = None, store: Any = None) -> LLMClient:
    return LLMClient(CONFIG, store=store, logs_dir=tmp_path, client_factory=lambda cfg: provider)


async def test_response_dict_keeps_wire_shape_and_registered_model_name() -> None:
    """成功结果的 model 是注册名；tool_calls 回到线协议 JSON 字符串形状。"""
    provider = FakeProviderClient(
        [
            Response(
                success=True,
                content=None,
                finish_reason="tool_calls",
                model="test-identifier",
                usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                tool_calls=[ToolCall(id="call_1", name="observe", arguments={"radius": 8})],
            )
        ]
    )
    llm = make_client(provider)

    result = await llm.chat_messages([{"role": "user", "content": "你好"}])

    assert result["success"] is True
    assert result["model"] == "test-model"
    assert result["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cache_hit_tokens": None,
        "cache_miss_tokens": None,
        "reasoning_tokens": None,
    }
    assert result["tool_calls"] == [
        {"id": "call_1", "type": "function", "function": {"name": "observe", "arguments": '{"radius": 8}'}}
    ]


async def test_fatal_all_failed_maps_to_fatal_error_kind() -> None:
    """全部候选模型因鉴权失败倒下：error_kind=fatal，主循环据此进入每小时重试。"""
    provider = FakeProviderClient([FatalError("HTTP 401", status_code=401), FatalError("HTTP 401", status_code=401)])
    llm = make_client(provider)

    result = await llm.chat_messages([{"role": "user", "content": "你好"}])

    assert result["success"] is False
    assert result["error_kind"] == "fatal"
    assert "401" in str(result["error"])


async def test_profile_parameter_reaches_engine() -> None:
    """digest 提炼档经接缝传给引擎；engine 缺省走 agent 主档。"""
    provider = FakeProviderClient([Response(success=True, content="提炼结果", finish_reason="stop")])
    llm = make_client(provider)

    result = await llm.chat_messages([{"role": "user", "content": "整理一下"}], profile="digest")

    assert result["success"] is True
    assert result["content"] == "提炼结果"
    assert llm.is_profile_visual() is False


async def test_gateway_call_records_both_rows_and_jsonl(tmp_path: Path) -> None:
    """经接缝的一次成功调用：用量账与调用明细各一行，请求正文进 JSONL。"""
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    provider = FakeProviderClient(
        [
            Response(
                success=True,
                content="好的",
                finish_reason="stop",
                model="test-identifier",
                usage=Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
            )
        ]
    )
    llm = make_client(provider, tmp_path / "logs", store)

    await llm.chat_messages([{"role": "user", "content": "计费正文测试"}])

    usage_rows = store.query("SELECT * FROM activity_usage")
    assert len(usage_rows) == 1
    assert usage_rows[0]["model"] == "test-model"
    assert usage_rows[0]["total_tokens"] == 120
    calls = store.query("SELECT * FROM activity_llm_calls")
    assert len(calls) == 1
    assert calls[0]["success"] == 1
    assert calls[0]["profile_name"] == "agent"
    jsonl_files = list((tmp_path / "logs" / "llm_requests").glob("*.jsonl"))
    assert len(jsonl_files) == 1
    payload = json.loads(jsonl_files[0].read_text(encoding="utf-8").splitlines()[-1])
    assert payload["messages"][0]["parts"] == ["计费正文测试"]
