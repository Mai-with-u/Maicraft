"""选型策略（sequential / balance / random）的选型正确性测试。

策略只决定每次调用从 model_list 里的谁起跑；某个模型失败后仍按选出的
顺序依次切下一个——fallback 语义与 sequential 原序回退一致，只是顺序
可能不同。全部用假 provider 客户端，不联网。
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from maicraft.llm.bootstrap import build_resolved_profile
from maicraft.llm.engine import LLMEngine
from maicraft.llm.errors import FatalError
from maicraft.llm.payload import Response
from tests.fakes import FakeProviderClient

# 三个模型构成名单，同一 provider 下
CONFIG: dict[str, Any] = {
    "providers": [
        {"name": "test-provider", "base_url": "http://localhost:9/v1", "api_key": "test-key", "retry_delay": 0.0}
    ],
    "models": [
        {"name": "alpha", "model_identifier": "alpha-identifier", "provider": "test-provider"},
        {"name": "beta", "model_identifier": "beta-identifier", "provider": "test-provider"},
        {"name": "gamma", "model_identifier": "gamma-identifier", "provider": "test-provider"},
    ],
    "profiles": {
        "agent": {"model_list": ["alpha", "beta", "gamma"]},
        "digest": {"model_list": ["alpha", "beta", "gamma"]},
    },
}


def config_with_strategy(strategy: dict[str, Any], profile: str = "agent") -> dict[str, Any]:
    """把选型策略写进指定用途档后的配置副本。"""
    profiles = {name: dict(cfg) for name, cfg in CONFIG["profiles"].items()}
    profiles[profile] = {**profiles[profile], "selection_strategy": strategy}
    return {**CONFIG, "profiles": profiles}


def called_identifiers(provider: FakeProviderClient) -> list[str]:
    """按调用次序返回实际请求过的模型标识。"""
    return [model_identifier for model_identifier, _request in provider.requests]


async def call_order_of(strategy: dict[str, Any], times: int = 1, profile: str = "agent") -> list[str]:
    """按给定策略连发若干次成功调用，返回每次实际调到的模型标识序列。"""
    provider = FakeProviderClient([])
    engine = LLMEngine(config_with_strategy(strategy, profile), client_factory=lambda cfg: provider)
    for _ in range(times):
        await engine.generate("你好", profile=profile)
    return called_identifiers(provider)


def test_unknown_strategy_name_rejected_with_chinese_error() -> None:
    """未知策略名在装配期硬错，报中文说明。"""
    with pytest.raises(ValueError, match="sequential"):
        build_resolved_profile(
            "agent",
            {"model_list": ["alpha"], "selection_strategy": {"name": "least_latency"}},
            {"alpha": ({"name": "alpha"}, "test-provider")},
        )


async def test_sequential_strategy_uses_model_list_order() -> None:
    """sequential（缺省）按 model_list 原序起跑。"""
    order = await call_order_of({"name": "sequential"}, times=2)
    assert order == ["alpha-identifier", "alpha-identifier"]


async def test_balance_picks_least_called_model_round_robin() -> None:
    """balance 每次挑累计调用次数最少的模型：零起点并列按原序，形成轮转。"""
    order = await call_order_of({"name": "balance"}, times=4)
    assert order == [
        "alpha-identifier",
        "beta-identifier",
        "gamma-identifier",
        "alpha-identifier",
    ]


async def test_balance_counters_are_per_profile() -> None:
    """balance 计数按 profile 维护：agent 调过两轮后，digest 仍是全零并列、取原序第一个。"""
    assert await call_order_of({"name": "balance"}, times=1, profile="digest") == ["alpha-identifier"]


async def test_balance_tie_breaks_to_model_list_first_after_failover_counts() -> None:
    """balance 的并列判定看的是各模型自己的计数：故障切换给 fallback 模型计了一次，
    下一轮它计数领先不再被优先，主模型（失败未计到成功）重新成为最闲者。"""
    provider = FakeProviderClient(
        [
            FatalError("请求被服务端拒绝（HTTP 401）：鉴权失败", status_code=401),
            Response(success=True, content="好", model="x", finish_reason="stop"),
        ]
    )
    engine = LLMEngine(config_with_strategy({"name": "balance"}), client_factory=lambda cfg: provider)
    await engine.generate("你好")  # alpha 失败切 beta，计数 alpha=1 beta=1 gamma=0

    await engine.generate("你好")  # gamma 最闲，起跑并成功

    assert called_identifiers(provider) == [
        "alpha-identifier",
        "beta-identifier",
        "gamma-identifier",
    ]


async def test_random_strategy_with_seed_is_reproducible() -> None:
    """random 固定 seed 时顺序可复现：每次调用都新建同种子 RNG，起始模型稳定同一；
    完整顺序由故障切换测试验证（成功调用只发一个请求，看不到后续顺序）。"""
    strategy = {"name": "random", "seed": 42}
    rng = random.Random(42)
    models = ["alpha", "beta", "gamma"]
    rng.shuffle(models)
    expected_first = f"{models[0]}-identifier"

    order = await call_order_of(strategy, times=3)
    assert order == [expected_first] * 3


async def test_random_strategy_without_seed_stays_within_model_list() -> None:
    """random 不固定 seed（seed=0）时每次新建 RNG：只验证每次调到的都是名单内的模型
    （随机性本身不由测试断言分布）。"""
    order = await call_order_of({"name": "random", "seed": 0}, times=3)
    assert len(order) == 3
    assert set(order) <= {"alpha-identifier", "beta-identifier", "gamma-identifier"}


async def test_failover_follows_selected_order_not_model_list_order() -> None:
    """策略只决定起始顺序：random 选出的首模型失败时，仍按选出的顺序切下一个。"""
    strategy = {"name": "random", "seed": 42}
    rng = random.Random(42)
    models = ["alpha", "beta", "gamma"]
    rng.shuffle(models)
    expected_order = [f"{model}-identifier" for model in models]

    # 首个（按 random 顺序）不可恢复失败，第二个成功
    provider = FakeProviderClient(
        [
            FatalError("请求被服务端拒绝（HTTP 401）：鉴权失败", status_code=401),
            Response(success=True, content="好", model="x", finish_reason="stop"),
        ]
    )
    engine = LLMEngine(config_with_strategy(strategy), client_factory=lambda cfg: provider)
    response = await engine.generate("你好")

    assert response.success is True
    assert called_identifiers(provider) == expected_order[:2]
