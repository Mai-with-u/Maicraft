"""工具熔断直测：连续失败计数、熔断快速拒绝、冷却半开恢复、清零与工具间独立。

时间用 ManualClock 推进，没有真实等待。
"""

from __future__ import annotations

from maicraft.agent.mod_protocol import ModReply, no_reply
from maicraft.agent.tool_breaker import COOLDOWN_MS, TRIP_THRESHOLD, ToolBreaker, refusal_text
from tests.fakes import ManualClock


def make_breaker(clock: ManualClock) -> ToolBreaker:
    return ToolBreaker(clock_ms=lambda: int(clock() * 1000))


def ok_reply() -> ModReply:
    return ModReply(ok=True)


def fail_reply() -> ModReply:
    return ModReply(ok=False, error_code="boom", error_message="坏了")


def fail_times(breaker: ToolBreaker, name: str, times: int) -> None:
    for _ in range(times):
        breaker.record(name, fail_reply())


async def test_three_consecutive_failures_trip_and_guard_refuses() -> None:
    """连续失败达到阈值即熔断：守卫返回拒绝文案，不再放行。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    assert breaker.is_tripped("lookup")
    assert breaker.guard("lookup") == refusal_text("lookup")


async def test_success_resets_consecutive_failures() -> None:
    """成功清零：失败与成功交替攒不满阈值，不熔断。"""
    breaker = make_breaker(ManualClock())
    breaker.record("lookup", fail_reply())
    breaker.record("lookup", fail_reply())
    breaker.record("lookup", ok_reply())
    breaker.record("lookup", fail_reply())
    breaker.record("lookup", fail_reply())
    assert not breaker.is_tripped("lookup")
    assert breaker.guard("lookup") is None


async def test_exception_counts_as_failure() -> None:
    """没拿到回复也按失败记账：no_reply 与转发抛异常（记 None）都算。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    breaker.record("lookup", no_reply("连不上"))
    breaker.record("lookup", None)
    breaker.record("lookup", None)
    assert breaker.is_tripped("lookup")
    assert breaker.guard("lookup") == refusal_text("lookup")


async def test_cooldown_window_keeps_refusing_and_expiry_allows_once() -> None:
    """冷却期内一直拒绝；冷却期满的那次守卫放行（半开探测）。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    tripped_at = clock.now
    clock.advance((COOLDOWN_MS - 1000) / 1000)
    assert breaker.guard("lookup") == refusal_text("lookup")
    clock.advance(1000 / 1000)
    assert clock.now == tripped_at + COOLDOWN_MS / 1000
    assert breaker.guard("lookup") is None
    assert breaker.is_tripped("lookup")


async def test_half_open_success_closes_breaker() -> None:
    """冷却期满放行的探测成功：熔断关闭，计数清零，之后正常放行。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    clock.advance(COOLDOWN_MS / 1000)
    assert breaker.guard("lookup") is None
    breaker.record("lookup", ok_reply())
    assert not breaker.is_tripped("lookup")
    assert breaker.guard("lookup") is None


async def test_half_open_failure_retrips_with_fresh_cooldown() -> None:
    """冷却期满放行的探测失败：重回熔断并重新计时，冷却期内继续拒绝。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    clock.advance(COOLDOWN_MS / 1000)
    assert breaker.guard("lookup") is None
    breaker.record("lookup", fail_reply())
    assert breaker.is_tripped("lookup")
    assert breaker.guard("lookup") == refusal_text("lookup")
    # 新一轮冷却期内推进到旧的冷却点也不放行
    clock.advance((COOLDOWN_MS - 1000) / 1000)
    assert breaker.guard("lookup") == refusal_text("lookup")


async def test_tools_count_independently() -> None:
    """计数按工具分开：observe 熔断不影响 lookup 的放行。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "observe", TRIP_THRESHOLD)
    assert breaker.is_tripped("observe")
    assert breaker.guard("observe") == refusal_text("observe")
    assert not breaker.is_tripped("lookup")
    assert breaker.guard("lookup") is None
    fail_times(breaker, "lookup", TRIP_THRESHOLD - 1)
    assert not breaker.is_tripped("lookup")


async def test_reset_clears_everything() -> None:
    """重连清零：熔断与计数全部清掉，工具照常放行。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "observe", TRIP_THRESHOLD)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    breaker.reset()
    assert not breaker.is_tripped("observe")
    assert not breaker.is_tripped("lookup")
    assert breaker.guard("observe") is None
    # 清零后失败从头计数
    fail_times(breaker, "observe", TRIP_THRESHOLD - 1)
    assert not breaker.is_tripped("observe")


async def test_injected_failure_predicate_decides_counting() -> None:
    """失败判定可注入：判定为不失败的回复按成功处理（清零），不计入连续失败。"""
    clock = ManualClock()
    breaker = ToolBreaker(lambda: int(clock() * 1000), is_failure=lambda reply: reply.error_code == "boom")
    other = ModReply(ok=False, error_code="not_ready", error_message="没接入")
    breaker.record("lookup", other)
    breaker.record("lookup", other)
    breaker.record("lookup", other)
    assert not breaker.is_tripped("lookup")
    fail_times(breaker, "lookup", TRIP_THRESHOLD - 1)
    assert not breaker.is_tripped("lookup")
    breaker.record("lookup", other)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    assert breaker.is_tripped("lookup")
