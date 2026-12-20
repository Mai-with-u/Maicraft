"""mod 工具熔断：某个 mod 工具连续失败达到阈值就暂时停用，冷却期满放行一次半开探测来恢复。

失败口径：统一回复里 ``ok`` 为假，且错误码不属于调用方写错请求（CALLER_FAULT_CODES），就算失败；
转发抛出的连接异常（记 None）也算失败。调用方写错的错误（invalid_parameter、unknown_ability、
unknown_id、too_large）mod 能秒回，
说明 mod 活着且工作正常，错在调用方传的参数，停用工具只会白白让角色停摆，所以不计入连续失败。
成功（含这类不算失败的回复在半开时）则关闭熔断。计数按熔断键分开（见 ToolBreaker），本地工具不经过这里。

状态机（每个熔断键一份）：关闭（正常转发）→ 连续失败达到阈值 → 熔断（转发前直接拒绝，
不再发往 mod）→ 冷却期满 → 半开（放行下一次调用真实转发一次）→ 成功回到关闭，
失败重回熔断并重新计时。半开而不是主动探活，是因为 mod 工具会真的在世界里动手，
主动探测会造成误操作。与 mod 重连成功时全部状态清零（mod 重启后工具大概率恢复）。

熔断只拦截执行层，不从模型可见的工具定义里摘除：定义在连接时取一次，摘除要处理刷新，
而快速失败回执对模型等价。"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

from maicraft.utils.logger import get_logger

from .mod_protocol import ModReply

logger = get_logger("ToolBreaker")

# 连续失败达到这个次数就熔断
TRIP_THRESHOLD = 3
# 熔断后的冷却时长（毫秒）；冷却期满放行一次半开探测
COOLDOWN_MS = 600_000
# 调用方写错请求时的错误码（按 MaiCraftMod ErrorCode.java 里"请求写错"族划分：invalid_parameter、
# unknown_ability、unknown_id、too_large）：mod 能秒回说明 mod 活着且正确应答，错在调用方，
# 不计入连续失败。mod 侧/环境问题（internal_error、busy、unavailable、not_in_world等）照旧计入。
CALLER_FAULT_CODES = frozenset({"invalid_parameter", "unknown_ability", "unknown_id", "too_large"})
# 拒绝文案里最近一次失败摘要的最大长度
FAILURE_SUMMARY_MAX_CHARS = 120


def reply_failed(reply: ModReply) -> bool:
    """失败口径：ok 为假且错误码不属于调用方写错请求（CALLER_FAULT_CODES）就算失败。"""
    return not reply.ok and reply.error_code not in CALLER_FAULT_CODES


def _failure_summary(reply: ModReply | None) -> str:
    """最近一次失败的一句话摘要：错误码加错误消息；没拿到回复即连接异常。"""
    if reply is None:
        return "mod 连接失败，没拿到回复"
    summary = f"{reply.error_code}: {reply.error_message}".strip(": ")
    if len(summary) > FAILURE_SUMMARY_MAX_CHARS:
        summary = summary[:FAILURE_SUMMARY_MAX_CHARS]
    return summary


def refusal_text(
    name: str,
    *,
    consecutive_failures: int,
    last_failure: str,
    cooldown_seconds: int,
) -> str:
    """熔断期间给模型的拒绝文案：带上失败原因与还要等多久，让模型先停下别重复同样的调用。"""
    return (
        f"工具 {name} 已连续失败 {consecutive_failures} 次，暂时停用。"
        f"最近一次失败：{last_failure}。"
        f"请先停下，不要重复同样的调用；还剩约 {cooldown_seconds} 秒会自动放行一次恢复探测，"
        "探测若仍是同样的失败会继续停用。"
    )


@dataclass(slots=True)
class _ToolState:
    """单个工具的熔断状态：连续失败计数、是否熔断、熔断时刻、半开放行与最近一次失败摘要。"""

    consecutive_failures: int = 0
    tripped: bool = False
    tripped_at_ms: int = 0
    half_open: bool = False
    last_failure_summary: str = ""


class ToolBreaker:
    """mod 工具熔断：按熔断键记账连续失败，熔断时快速拒绝，冷却期满放行半开探测。

    ``clock_ms`` 注入当前毫秒时刻；``is_failure`` 是失败判定（默认按统一回复的 ok 与
    调用方拼错错误码），测试可注入别的判定；``threshold`` 与 ``cooldown_ms`` 用模块常量做默认值。
    """

    def __init__(
        self,
        clock_ms: Callable[[], int],
        *,
        threshold: int = TRIP_THRESHOLD,
        cooldown_ms: int = COOLDOWN_MS,
        is_failure: Callable[[ModReply], bool] = reply_failed,
    ) -> None:
        self._clock_ms = clock_ms
        self._threshold = threshold
        self._cooldown_ms = cooldown_ms
        self._is_failure = is_failure
        self._states: dict[str, _ToolState] = {}

    def guard(self, name: str, *, label: str | None = None) -> str | None:
        """转发前的守卫：熔断中且没到冷却期满时返回拒绝文案，放行返回 None。

        ``label`` 是给模型看的工具名（execute 的能力分键记账时仍写 execute）；默认用记账键本身。
        冷却期满的那次放行记下半开：接下来这次调用会真实转发一次。
        """
        state = self._states.get(name)
        if state is None or not state.tripped:
            return None
        elapsed_ms = self._clock_ms() - state.tripped_at_ms
        if elapsed_ms < self._cooldown_ms:
            remaining_seconds = math.ceil((self._cooldown_ms - elapsed_ms) / 1000)
            return refusal_text(
                label or name,
                consecutive_failures=state.consecutive_failures,
                last_failure=state.last_failure_summary,
                cooldown_seconds=remaining_seconds,
            )
        if not state.half_open:
            # 半开放行只发生一次，放行那次记一条日志
            state.half_open = True
            logger.info(f"工具 {name} 冷却期满，放行一次恢复探测")
        return None

    def record(self, name: str, reply: ModReply | None) -> None:
        """记账一次调用的结果：reply 为 None 表示转发抛了异常（连不上、超时）。

        成功（含半开探测成功）清零并关闭熔断；调用方拼错的回复不计入连续失败，
        若发生在半开探测也视为 mod 正常、关闭熔断；半开探测失败重回熔断并重新计时；
        其余失败累加计数，达到阈值且未熔断时熔断。
        """
        state = self._states.setdefault(name, _ToolState())
        if reply is not None and reply.error_code in CALLER_FAULT_CODES:
            # 调用方写错：mod 正常，不计入也不清掉已有的连续失败；若这正是半开探测，也按恢复处理
            if state.half_open:
                self._states[name] = _ToolState()
            return
        if reply is not None and not self._is_failure(reply):
            self._states[name] = _ToolState()
            return
        state.last_failure_summary = _failure_summary(reply)
        if state.half_open:
            state.half_open = False
            state.tripped = True
            state.tripped_at_ms = self._clock_ms()
            logger.warning(
                f"工具 {name} 恢复探测仍失败，重新停用 {self._cooldown_ms // 1000} 秒；"
                f"连续失败 {state.consecutive_failures} 次，最近一次失败：{state.last_failure_summary}"
            )
            return
        state.consecutive_failures += 1
        if state.consecutive_failures >= self._threshold and not state.tripped:
            state.tripped = True
            state.tripped_at_ms = self._clock_ms()
            logger.warning(
                f"工具 {name} 连续失败 {state.consecutive_failures} 次，停用 "
                f"{self._cooldown_ms // 1000} 秒；最近一次失败：{state.last_failure_summary}"
            )

    def is_tripped(self, name: str) -> bool:
        """这个工具此刻是否熔断中（冷却期满等待半开探测也算）。"""
        state = self._states.get(name)
        return state.tripped if state is not None else False

    def reset(self) -> None:
        """全部清零：与 mod 重连成功时调用，重启后的 mod 工具大概率已恢复。"""
        self._states.clear()


__all__ = [
    "CALLER_FAULT_CODES",
    "COOLDOWN_MS",
    "TRIP_THRESHOLD",
    "ToolBreaker",
    "refusal_text",
    "reply_failed",
]
