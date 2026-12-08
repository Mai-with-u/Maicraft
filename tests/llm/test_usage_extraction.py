"""缓存与思考 token 双风格提取测试（OpenAI 风格 + DeepSeek 风格）。"""

from __future__ import annotations

from types import SimpleNamespace

from maicraft.llm.clients.openai.client import OpenAIClient


def extract(vendor_usage: object):
    return OpenAIClient._extract_usage(vendor_usage)


def test_openai_style_cache_hit_infers_miss() -> None:
    """OpenAI 风格只报 cached_tokens：hit 直取，miss 按 prompt − hit 反推（不收缩）。"""
    usage = extract(
        SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            prompt_tokens_details={"cached_tokens": 60},
        )
    )
    assert usage.cache_hit_tokens == 60
    assert usage.cache_miss_tokens == 40


def test_openai_style_cache_inference_never_negative() -> None:
    """上报的 hit 大于 prompt 时反推归 0，不出负数。"""
    usage = extract(
        SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=1,
            total_tokens=11,
            prompt_tokens_details={"cached_tokens": 30},
        )
    )
    assert usage.cache_hit_tokens == 30
    assert usage.cache_miss_tokens == 0


def test_deepseek_style_cache_direct_take_no_inference() -> None:
    """DeepSeek 风格双字段直取，不做反推（自报 miss）。"""
    usage = extract(
        SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            prompt_cache_hit_tokens=64,
            prompt_cache_miss_tokens=36,
        )
    )
    assert usage.cache_hit_tokens == 64
    assert usage.cache_miss_tokens == 36


def test_cache_not_reported_stays_none() -> None:
    """两种风格都没上报缓存：保持 None（未上报），与"上报了 0"严格区分。"""
    usage = extract(SimpleNamespace(prompt_tokens=10, completion_tokens=1, total_tokens=11))
    assert usage.cache_hit_tokens is None
    assert usage.cache_miss_tokens is None


def test_reasoning_tokens_both_styles() -> None:
    """思考 token：OpenAI 走 completion_tokens_details，DeepSeek 同名字段直取；未上报 None。"""
    openai_style = extract(
        SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            completion_tokens_details={"reasoning_tokens": 3},
        )
    )
    assert openai_style.reasoning_tokens == 3
    deepseek_style = extract(
        SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15, completion_reasoning_tokens=4)
    )
    assert deepseek_style.reasoning_tokens == 4
    assert extract(SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)).reasoning_tokens is None


def test_usage_none_returns_none() -> None:
    assert extract(None) is None
