"""mod 工具熔断：某个 mod 工具连续失败达到阈值就暂时停用，冷却期满放行一次半开探测来恢复。

失败口径：统一回复里 ``ok`` 为假就算失败（含 mod 的业务拒绝与没拿到回复的 no_reply），
转发抛出的连接异常也算失败；成功则连续失败清零。计数按工具名分开，本地工具不经过这里。

状态机（每个工具一份）：关闭（正常转发）→ 连续失败达到阈值 → 熔断（转发前直接拒绝，
不再发往 mod）→ 冷却期满 → 半开（放行下一次调用真实转发一次）→ 成功回到关闭，
失败重回熔断并重新计时。半开而不是主动探活，是因为 mod 工具会真的在世界里动手，
主动探测会造成误操作。与 mod 重连成功时全部状态清零（mod 重启后工具大概率恢复）。

熔断只拦截执行层，不从模型可见的工具定义里摘除：定义在连接时取一次，摘除要处理刷新，
而快速失败回执对模型等价。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .mod_protocol import ModReply

# 连续失败达到这个次数就熔断
TRIP_THRESHOLD = 3
# 熔断后的冷却时长（毫秒）；冷却期满放行一次半开探测
COOLDOWN_MS = 600_000


def reply_failed(reply: ModReply) -> bool:
    """失败口径：统一回复里 ok 为假就算失败。"""
    return not reply.ok


def refusal_text(name: str) -> str:
    """熔断期间给模型的拒绝文案。"""
    return f"工具 {name} 暂不可用，已暂时停用，稍后自动恢复"


@dataclass(slots=True)
class _ToolState:
    """单个工具的熔断状态：连续失败计数、是否熔断、熔断时刻与半开放行。"""

    consecutive_failures: int = 0
    tripped: bool = False
    tripped_at_ms: int = 0
    half_open: bool = False


class ToolBreaker:
    """mod 工具熔断：按工具名记账连续失败，熔断时快速拒绝，冷却期满放行半开探测。

    ``clock_ms`` 注入当前毫秒时刻；``is_failure`` 是失败判定（默认按统一回复的 ok），
    测试可注入别的判定；``threshold`` 与 ``cooldown_ms`` 用模块常量做默认值。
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

    def guard(self, name: str) -> str | None:
        """转发前的守卫：熔断中且没到冷却期满时返回拒绝文案，放行返回 None。

        冷却期满的那次放行记下半开：接下来这次调用会真实转发一次。
        """
        state = self._states.get(name)
        if state is None or not state.tripped:
            return None
        if self._clock_ms() - state.tripped_at_ms < self._cooldown_ms:
            return refusal_text(name)
        state.half_open = True
        return None

    def record(self, name: str, reply: ModReply | None) -> None:
        """记账一次调用的结果：reply 为 None 表示转发抛了异常（连不上、超时）。

        成功（含半开探测成功）清零并关闭熔断；半开探测失败重回熔断并重新计时；
        其余失败累加计数，达到阈值且未熔断时熔断。
        """
        state = self._states.setdefault(name, _ToolState())
        if reply is not None and not self._is_failure(reply):
            self._states[name] = _ToolState()
            return
        if state.half_open:
            state.half_open = False
            state.tripped = True
            state.tripped_at_ms = self._clock_ms()
            return
        state.consecutive_failures += 1
        if state.consecutive_failures >= self._threshold and not state.tripped:
            state.tripped = True
            state.tripped_at_ms = self._clock_ms()

    def is_tripped(self, name: str) -> bool:
        """这个工具此刻是否熔断中（冷却期满等待半开探测也算）。"""
        state = self._states.get(name)
        return state.tripped if state is not None else False

    def reset(self) -> None:
        """全部清零：与 mod 重连成功时调用，重启后的 mod 工具大概率已恢复。"""
        self._states.clear()


__all__ = ["COOLDOWN_MS", "TRIP_THRESHOLD", "ToolBreaker", "refusal_text", "reply_failed"]
