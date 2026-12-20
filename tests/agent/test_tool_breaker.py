"""工具熔断直测：连续失败计数、调用方写错不计入、熔断快速拒绝、冷却半开恢复、清零与工具间独立。

时间用 ManualClock 推进，没有真实等待；日志断言用 loguru 收集器（pytest 的 caplog 收不到 loguru）。
"""

from __future__ import annotations

from typing import Any

from loguru import logger as loguru_logger

from maicraft.agent.mod_protocol import ModReply, no_reply
from maicraft.agent.tool_breaker import CALLER_FAULT_CODES, COOLDOWN_MS, TRIP_THRESHOLD, ToolBreaker
from tests.fakes import ManualClock


def make_breaker(clock: ManualClock) -> ToolBreaker:
    return ToolBreaker(clock_ms=lambda: int(clock() * 1000))


def ok_reply() -> ModReply:
    return ModReply(ok=True)


def fail_reply() -> ModReply:
    return ModReply(ok=False, error_code="boom", error_message="坏了")


def caller_fault_reply(code: str) -> ModReply:
    return ModReply(ok=False, error_code=code, error_message=f"参数不对：{code}")


def fail_times(breaker: ToolBreaker, name: str, times: int) -> None:
    for _ in range(times):
        breaker.record(name, fail_reply())


def refusal_of(breaker: ToolBreaker, name: str) -> str:
    """拿熔断拒绝文案（守卫只放行一次半开，取文案要在熔断且冷却未满时）。"""
    text = breaker.guard(name)
    assert text is not None
    return text


class LogCollector:
    """loguru 的日志收集器：记录指定级别及以上的消息，供断言（pytest 的 caplog 收不到 loguru）。"""

    def __init__(self, level: str) -> None:
        self.messages: list[str] = []
        self._level = level
        self._handler_id: int | None = None

    def __call__(self, message: Any) -> None:
        self.messages.append(str(message))

    def __enter__(self) -> LogCollector:
        self._handler_id = loguru_logger.add(self, level=self._level)
        return self

    def __exit__(self, *exc_info: Any) -> None:
        if self._handler_id is not None:
            loguru_logger.remove(self._handler_id)


async def test_three_consecutive_failures_trip_and_guard_refuses() -> None:
    """连续失败达到阈值即熔断：守卫返回拒绝文案，不再放行。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    assert breaker.is_tripped("lookup")
    text = refusal_of(breaker, "lookup")
    assert "lookup" in text
    assert "暂不可用" in text or "停用" in text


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
    text = refusal_of(breaker, "lookup")
    assert "mod 连接失败" in text


async def test_caller_fault_codes_do_not_count() -> None:
    """调用方写错的四族错误码不计入连续失败，也不触发熔断。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    assert CALLER_FAULT_CODES == frozenset({"invalid_parameter", "unknown_ability", "unknown_id", "too_large"})
    for code in sorted(CALLER_FAULT_CODES):
        breaker.record("lookup", caller_fault_reply(code))
    assert not breaker.is_tripped("lookup")
    assert breaker.guard("lookup") is None
    # 与真实失败混着也不累计：两次调用方写错夹一次真失败，攒不满阈值
    breaker.record("lookup", fail_reply())
    breaker.record("lookup", caller_fault_reply("invalid_parameter"))
    breaker.record("lookup", caller_fault_reply("unknown_id"))
    assert not breaker.is_tripped("lookup")
    # 补满阈值才熔断
    breaker.record("lookup", fail_reply())
    breaker.record("lookup", fail_reply())
    assert breaker.is_tripped("lookup")


async def test_caller_fault_reply_during_half_open_closes_breaker() -> None:
    """半开探测回来的是调用方写错的回复：mod 正常应答，按恢复处理关闭熔断。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    clock.advance(COOLDOWN_MS / 1000)
    assert breaker.guard("lookup") is None
    breaker.record("lookup", caller_fault_reply("invalid_parameter"))
    assert not breaker.is_tripped("lookup")


async def test_mod_side_error_codes_still_count() -> None:
    """mod 侧/环境问题照旧计入：internal_error 连续达到阈值即熔断。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    for _ in range(TRIP_THRESHOLD):
        breaker.record("lookup", ModReply(ok=False, error_code="internal_error", error_message="mod 出错"))
    assert breaker.is_tripped("lookup")


async def test_cooldown_window_keeps_refusing_and_expiry_allows_once() -> None:
    """冷却期内一直拒绝；冷却期满的那次守卫放行（半开探测）。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD)
    tripped_at = clock.now
    clock.advance((COOLDOWN_MS - 1000) / 1000)
    text = refusal_of(breaker, "lookup")
    assert "还剩" in text and "秒" in text
    clock.advance(1000 / 1000)
    assert clock.now == tripped_at + COOLDOWN_MS / 1000
    assert breaker.guard("lookup") is None
    assert breaker.is_tripped("lookup")


async def test_refusal_text_carries_last_failure_and_remaining_seconds() -> None:
    """拒绝文案带上最近一次失败摘要与剩余冷却秒数：冷却中段推进后可见两者。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "lookup", TRIP_THRESHOLD - 1)
    breaker.record("lookup", ModReply(ok=False, error_code="unavailable", error_message="这次拿不到"))
    assert breaker.is_tripped("lookup")
    clock.advance(COOLDOWN_MS / 1000 / 2)
    text = refusal_of(breaker, "lookup")
    assert "unavailable" in text
    assert "这次拿不到" in text
    assert f"还剩约 {COOLDOWN_MS // 1000 // 2} 秒" in text


async def test_connection_failure_summary_in_refusal_text() -> None:
    """连接异常的失败摘要写明没拿到回复，出现在拒绝文案里。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    for _ in range(TRIP_THRESHOLD):
        breaker.record("lookup", None)
    text = refusal_of(breaker, "lookup")
    assert "mod 连接失败，没拿到回复" in text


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
    text = refusal_of(breaker, "lookup")
    assert "坏" in text
    # 新一轮冷却期内推进到旧的冷却点也不放行
    clock.advance((COOLDOWN_MS - 1000) / 1000)
    assert breaker.guard("lookup") is not None


async def test_tools_count_independently() -> None:
    """计数按工具分开：observe 熔断不影响 lookup 的放行。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    fail_times(breaker, "observe", TRIP_THRESHOLD)
    assert breaker.is_tripped("observe")
    assert breaker.guard("observe") is not None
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


async def test_trip_logs_warning_once_and_half_open_logs_info_once() -> None:
    """跳闸打一条 warning；冷却期满放行打一条 info；半开放行只打一次。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    with LogCollector("INFO") as logs:
        fail_times(breaker, "lookup", TRIP_THRESHOLD)
        warnings = [m for m in logs.messages if "| WARNING" in m]
        assert len(warnings) == 1
        assert "lookup" in warnings[0]
        assert "停用 600 秒" in warnings[0]
        assert "坏了" in warnings[0]
        # 冷却期内的守卫与记账不产生半开日志
        assert breaker.guard("lookup") is not None
        breaker.record("lookup", fail_reply())
        assert not any("放行一次恢复探测" in m for m in logs.messages)
        clock.advance(COOLDOWN_MS / 1000)
        assert breaker.guard("lookup") is None
        # 半开放行只记一次：冷却期满后再调用守卫（探测还在途）不重复打
        assert breaker.guard("lookup") is None
        infos = [m for m in logs.messages if "| INFO" in m and "放行一次恢复探测" in m]
        assert len(infos) == 1


async def test_half_open_failure_retrip_logs_warning() -> None:
    """半开探测失败重回熔断也打一条 warning，带最近失败摘要。"""
    clock = ManualClock()
    breaker = make_breaker(clock)
    with LogCollector("WARNING") as logs:
        fail_times(breaker, "lookup", TRIP_THRESHOLD)
        clock.advance(COOLDOWN_MS / 1000)
        assert breaker.guard("lookup") is None
        breaker.record("lookup", fail_reply())
        warnings = logs.messages
        assert len(warnings) == 2
        assert "重新停用" in warnings[1]
        assert "坏了" in warnings[1]
