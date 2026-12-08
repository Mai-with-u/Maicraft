"""PrefixGuard 的指纹比对：首测基线、前缀不变不告警、中段改写告警、变短告警。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from loguru import logger as loguru_logger

from maicraft.llm.prefix_guard import PrefixGuard


class WarningCollector:
    """loguru 的告警收集器：记录 WARNING 及以上消息，供断言（pytest 的 caplog 收不到 loguru）。"""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def __call__(self, message: Any) -> None:
        self.messages.append(str(message))


def system_message() -> dict[str, Any]:
    return {"role": "system", "content": "系统提示词"}


def opening_message(content: str = "开局资料") -> dict[str, Any]:
    return {"role": "user", "content": content}


async def test_first_observe_sets_baseline_without_warning() -> None:
    """第一次观察只建立基线：不告警、不返回说明。"""
    collector = WarningCollector()
    handler_id = loguru_logger.add(collector, level="WARNING")
    try:
        guard = PrefixGuard("测试")
        assert guard.observe([system_message(), opening_message()]) is None
        assert collector.messages == []
    finally:
        loguru_logger.remove(handler_id)


async def test_unchanged_prefix_is_silent() -> None:
    """稳定前缀逐字节不变：相邻两次比对都不告警。"""
    guard = PrefixGuard("测试")
    stable = [system_message(), opening_message()]
    assert guard.observe(stable) is None
    assert guard.observe([dict(m) for m in stable]) is None


async def test_rewritten_prefix_warns_with_position() -> None:
    """稳定前缀中段被改写：返回带位置的说明，并记一条告警。"""
    collector = WarningCollector()
    handler_id = loguru_logger.add(collector, level="WARNING")
    try:
        guard = PrefixGuard("测试")
        assert guard.observe([system_message(), opening_message()]) is None
        rewritten = [system_message(), opening_message("被改写的开局资料")]
        detail = guard.observe(rewritten)
        assert detail is not None
        assert "第 2 条" in detail
        assert "前缀缓存全部失效" in detail
        assert len(collector.messages) == 1
        assert "稳定前缀" in collector.messages[0]
    finally:
        loguru_logger.remove(handler_id)


async def test_shortened_prefix_warns() -> None:
    """稳定前缀变短（少了一条）：与上次不再是同一前缀，告警。"""
    guard = PrefixGuard("测试")
    assert guard.observe([system_message(), opening_message()]) is None
    assert guard.observe([system_message()]) is not None


async def test_injected_fingerprint_is_used() -> None:
    """注入的指纹函数替代默认实现：观察用它逐条算指纹。"""

    seen: list[Mapping[str, Any]] = []

    def fingerprint(message: Mapping[str, Any]) -> tuple[Any, ...]:
        seen.append(message)
        return (str(message.get("content")),)

    guard = PrefixGuard("测试", fingerprint=fingerprint)
    assert guard.observe([system_message()]) is None
    assert guard.observe([system_message()]) is None
    assert len(seen) == 2


async def test_underscore_fields_do_not_participate() -> None:
    """下划线开头的内部标记变化不算改写：模型可见内容没变。"""
    guard = PrefixGuard("测试")
    first = [{"role": "system", "content": "提示词", "_internal": 1}]
    second = [{"role": "system", "content": "提示词", "_internal": 2}]
    assert guard.observe(first) is None
    assert guard.observe(second) is None
