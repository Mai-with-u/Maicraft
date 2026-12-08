"""观测出库单元测试：分段计价、两行活动记录、失败落库、正文 JSONL。

直接驱动 :class:`LlmCallRecorder`（引擎成功/失败出口调用的观测入口），
不经过引擎编排。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from loguru import logger as loguru_logger

from maicraft.llm.observation import LlmCallRecorder, calculate_cost
from maicraft.llm.payload import GenerateRequest, Response, Usage
from maicraft.storage import open_local_store

# 价格表（{model_identifier: ...}）：输入 1.0、输出 2.0、缓存命中 0.1（每百万 token）
PRICES = {"test-identifier": {"price_in": 1.0, "price_out": 2.0, "cache": "hit_discount", "cache_price_in": 0.1}}


def make_request(text: str = "测试计费的请求正文") -> GenerateRequest:
    return GenerateRequest(messages=[{"role": "user", "parts": [text]}])


def test_segmented_pricing_with_cache_price() -> None:
    """分段口径：命中×缓存价 + 未命中×输入价 + 输出×输出价；未上报 miss 时按 prompt−hit 反推。"""
    info = calculate_cost(PRICES, "test-identifier", 1_000_000, 500_000, cache_hit_tokens=400_000, cache_miss_tokens=0)
    # 反推：miss = prompt − hit = 600000
    expected = (400_000 / 1e6) * 0.1 + (600_000 / 1e6) * 1.0 + (500_000 / 1e6) * 2.0
    assert info["has_price"] is True
    assert info["cost"] == pytest.approx(expected)


def test_pricing_without_cache_mode_is_flat() -> None:
    """cache=none（或没填缓存价）：整单全价，不静默半生效。"""
    prices = {"a": {"price_in": 1.0, "price_out": 2.0, "cache": "none", "cache_price_in": 0.1}}
    info = calculate_cost(prices, "a", 1_000_000, 0, cache_hit_tokens=999_999, cache_miss_tokens=0)
    assert info["cost"] == pytest.approx(1.0)


def test_pricing_unknown_model_is_zero_without_fuzzy_match() -> None:
    """价格查不到记 0 并告警，不做模糊匹配。"""
    messages: list[str] = []
    handler_id = loguru_logger.add(messages.append, level="WARNING")
    try:
        info = calculate_cost({}, "unknown-model", 1000, 1000)
    finally:
        loguru_logger.remove(handler_id)
    assert info["has_price"] is False
    assert info["cost"] == 0.0
    assert any("未找到价格配置" in message for message in messages)


def test_successful_call_writes_usage_row_with_cost(tmp_path: Path) -> None:
    """成功且带 usage 的调用写两行：用量账带缓存分段与费用；明细行带预览与成败。"""
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    recorder = LlmCallRecorder(store, PRICES, tmp_path / "logs")
    usage = Usage(
        prompt_tokens=1_000_000,
        completion_tokens=500_000,
        total_tokens=1_500_000,
        cache_hit_tokens=400_000,
        cache_miss_tokens=600_000,
    )

    recorder.record(
        request_id="req_1",
        profile_name="agent",
        model_name="test-model",
        model_identifier="test-identifier",
        request=make_request(),
        result=Response(success=True, content="你好", usage=usage, finish_reason="stop"),
        started_at_ms=1000,
        duration_ms=250,
    )

    usage_rows = store.query("SELECT * FROM activity_usage")
    assert len(usage_rows) == 1
    row = usage_rows[0]
    assert row["model"] == "test-model"
    assert row["cache_hit_tokens"] == 400_000
    assert row["cache_miss_tokens"] == 600_000
    expected = (400_000 / 1e6) * 0.1 + (600_000 / 1e6) * 1.0 + (500_000 / 1e6) * 2.0
    assert row["cost"] == pytest.approx(expected)
    calls = store.query("SELECT * FROM activity_llm_calls")
    assert len(calls) == 1
    assert calls[0]["success"] == 1
    assert calls[0]["model_name"] == "test-model"
    assert calls[0]["profile_name"] == "agent"
    assert calls[0]["duration_ms"] == 250
    assert calls[0]["preview_text"] == "测试计费的请求正文"
    assert calls[0]["cost"] == pytest.approx(expected)


def test_failed_call_recorded_in_llm_calls_only(tmp_path: Path) -> None:
    """失败调用只写 activity_llm_calls（success=0，带错误原因），不写用量账；正文 JSONL 也落盘。"""
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    recorder = LlmCallRecorder(store, PRICES, tmp_path / "logs")

    recorder.record(
        request_id="req_2",
        profile_name="agent",
        model_name="",
        model_identifier="",
        request=make_request("这一句是要排障的请求"),
        result=Response(success=False, error="全部模型失败: HTTP 401"),
        started_at_ms=2000,
        duration_ms=50,
    )

    calls = store.query("SELECT * FROM activity_llm_calls")
    assert len(calls) == 1
    row = calls[0]
    assert row["success"] == 0
    assert row["model_name"] == ""
    assert row["profile_name"] == "agent"
    assert "401" in str(row["error"])
    assert store.query("SELECT * FROM activity_usage") == []
    # 正文出库：messages 原文进 JSONL，库里只有预览
    jsonl_files = list((tmp_path / "logs" / "llm_requests").glob("*.jsonl"))
    assert len(jsonl_files) == 1
    payload = json.loads(jsonl_files[0].read_text(encoding="utf-8").splitlines()[-1])
    assert payload["messages"][0]["parts"] == ["这一句是要排障的请求"]
    assert payload["success"] is False
    assert payload["request_id"] == "req_2"


def test_success_without_usage_writes_calls_row_only(tmp_path: Path) -> None:
    """成功但没带 usage 的调用：只写调用明细，不写用量账。"""
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    recorder = LlmCallRecorder(store, PRICES, tmp_path)

    recorder.record(
        request_id="req_3",
        profile_name="digest",
        model_name="test-model",
        model_identifier="test-identifier",
        request=make_request("你好"),
        result=Response(success=True, content="你好", finish_reason="stop"),
        started_at_ms=3000,
        duration_ms=10,
    )

    assert store.query("SELECT * FROM activity_usage") == []
    calls = store.query("SELECT * FROM activity_llm_calls")
    assert len(calls) == 1
    assert calls[0]["profile_name"] == "digest"


def test_none_usage_fields_recorded_as_zero(tmp_path: Path) -> None:
    """provider 未上报的缓存/思考字段（None）落库归 0，与上报了 0 同列口径。"""
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    recorder = LlmCallRecorder(store, PRICES, None)
    usage = Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120)

    recorder.record(
        request_id="req_4",
        profile_name="agent",
        model_name="test-model",
        model_identifier="test-identifier",
        request=make_request("你好"),
        result=Response(success=True, content="你好", usage=usage),
        started_at_ms=4000,
        duration_ms=5,
    )

    row = store.query("SELECT * FROM activity_usage")[0]
    assert row["cache_hit_tokens"] == 0
    assert row["cache_miss_tokens"] == 0
    assert row["reasoning_tokens"] == 0


def test_recording_failure_does_not_break_call_chain(tmp_path: Path) -> None:
    """观测是旁路：落库失败只告警，不向调用方抛。"""
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    store.close()  # 已关闭的连接让写库必然失败
    recorder = LlmCallRecorder(store, PRICES, None)

    # 不抛异常即通过
    recorder.record(
        request_id="req_5",
        profile_name="agent",
        model_name="test-model",
        model_identifier="test-identifier",
        request=make_request("你好"),
        result=Response(
            success=True, content="你好", usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)
        ),
        started_at_ms=5000,
        duration_ms=1,
    )
