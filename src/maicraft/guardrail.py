"""mod 安全护栏里作息时段的读取与下一个唤醒时刻的计算。

时段只写在 mod 服务端配置里（护栏的 ``allowed_windows``），agent 从 ``/control/status``
的 ``guardrail`` 字段读出来自己算：什么时候该唤醒、这趟允许在线多久。窗口 ``start``
晚于 ``end`` 表示跨午夜；``allowed_windows`` 为空表示不限时段；``zone_id`` 是时区，
认不出来时按 UTC 处理并记日志。时区的加载从构造处注入，测试里用固定偏移的时区。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from maicraft.utils.logger import get_logger

logger = get_logger("Guardrail")

# guardrail 缺 max_session_duration_seconds 时按 mod 的默认值算
DEFAULT_MAX_SESSION_SECONDS = 7200

# 英文星期名到 ISO 星期号的对照（1=周一）；护栏里 days 也可能直接是数字
_DAY_NUMBERS = {
    "monday": 1,
    "mon": 1,
    "tuesday": 2,
    "tue": 2,
    "tues": 2,
    "wednesday": 3,
    "wed": 3,
    "thursday": 4,
    "thu": 4,
    "thur": 4,
    "thurs": 4,
    "friday": 5,
    "fri": 5,
    "saturday": 6,
    "sat": 6,
    "sunday": 7,
    "sun": 7,
}


@dataclass(frozen=True, slots=True)
class AllowedWindow:
    """一个允许上线的时段：``days`` 是 ISO 星期号（1=周一）的集合，空集表示每天。"""

    days: frozenset[int]
    start: dt.time
    end: dt.time

    def covers_day(self, iso_weekday: int) -> bool:
        return not self.days or iso_weekday in self.days

    def interval_on(self, day: dt.date, zone: dt.tzinfo) -> tuple[dt.datetime, dt.datetime] | None:
        """这一窗从 ``day`` 这天开始时的起止时刻；start 与 end 相同视为长度为零，不算数。"""
        if self.start == self.end:
            return None
        start_dt = dt.datetime.combine(day, self.start, tzinfo=zone)
        end_day = day + dt.timedelta(days=1) if self.end < self.start else day
        end_dt = dt.datetime.combine(end_day, self.end, tzinfo=zone)
        return start_dt, end_dt


@dataclass(frozen=True, slots=True)
class Guardrail:
    """agent 用得到的那部分护栏：时段、时区、单趟最长在线。"""

    windows: tuple[AllowedWindow, ...]
    zone: dt.tzinfo
    max_session_duration_seconds: int

    @property
    def unrestricted(self) -> bool:
        """是不是不限时段。"""
        return not self.windows

    def _local(self, now: dt.datetime) -> dt.datetime:
        return now.astimezone(self.zone)

    def containing_interval(self, now: dt.datetime) -> tuple[AllowedWindow, dt.datetime, dt.datetime] | None:
        """现在所处的时段窗与它的起止时刻；不在任何窗里时为 None。"""
        now_local = self._local(now)
        today = now_local.date()
        # 跨午夜窗口从昨天延续到今天，所以要往前多查一天
        for day in (today - dt.timedelta(days=1), today):
            for window in self.windows:
                if not window.covers_day(day.isoweekday()):
                    continue
                interval = window.interval_on(day, self.zone)
                if interval is not None and interval[0] <= now_local < interval[1]:
                    return window, interval[0], interval[1]
        return None

    def seconds_remaining(self, now: dt.datetime) -> int | None:
        """这趟还能在线多久：不限时段为 None，不在时段内为 0，其余是距时段结束的秒数。"""
        if self.unrestricted:
            return None
        found = self.containing_interval(now)
        if found is None:
            return 0
        _, _, end = found
        return max(0, int((end - self._local(now)).total_seconds()))

    def next_start(self, now: dt.datetime) -> tuple[dt.datetime, dt.datetime] | None:
        """下一个时段窗的起点与终点；从现在往后找八天，找不到为 None（时段配置认不出来时才会）。"""
        now_local = self._local(now)
        for offset in range(8):
            day = now_local.date() + dt.timedelta(days=offset)
            earliest: tuple[dt.datetime, dt.datetime] | None = None
            for window in self.windows:
                if not window.covers_day(day.isoweekday()):
                    continue
                interval = window.interval_on(day, self.zone)
                if interval is not None and interval[0] > now_local:
                    if earliest is None or interval[0] < earliest[0]:
                        earliest = interval
            if earliest is not None:
                return earliest
        return None


@dataclass(frozen=True, slots=True)
class WakePlan:
    """一次唤醒的计划：什么时候唤醒、这趟允许在线多久（不限时段时为 None，不下发给 mod）。"""

    moment: dt.datetime
    duration_seconds: int | None


def guardrail_of(status_data: dict[str, Any], tz_loader: Callable[[str], dt.tzinfo] = ZoneInfo) -> Guardrail:
    """从 /control/status 的 data 里读出护栏；字段缺失或认不出来时按宽松的默认值处理。"""
    raw = status_data.get("guardrail")
    if not isinstance(raw, dict):
        raw = {}
    zone = _load_zone(str(raw.get("zone_id") or "UTC"), tz_loader)
    windows = tuple(
        window
        for window in (_parse_window(item, index) for index, item in enumerate(raw.get("allowed_windows") or []))
        if window is not None
    )
    try:
        max_session = int(raw.get("max_session_duration_seconds") or DEFAULT_MAX_SESSION_SECONDS)
    except (TypeError, ValueError):
        max_session = DEFAULT_MAX_SESSION_SECONDS
    return Guardrail(windows=windows, zone=zone, max_session_duration_seconds=max_session)


def wake_moment(
    now: dt.datetime, guardrail: Guardrail, *, max_offset_seconds: int, rng: Callable[[], float]
) -> WakePlan:
    """算下一次唤醒：不限时段立即唤醒；在时段内立即唤醒并给到时段结束的余量；
    在时段外睡到下一窗起点加一个只往后偏的随机量。"""
    if guardrail.unrestricted:
        return WakePlan(now, None)
    found = guardrail.containing_interval(now)
    if found is not None:
        _, _, end = found
        return WakePlan(now, max(1, guardrail.seconds_remaining(now) or 1))
    next_window = guardrail.next_start(now)
    if next_window is None:
        # 窗口存在却算不出下一窗（理论上到不了）：按立即唤醒处理，403 的防御分支会兜住
        logger.warning("算不出下一个允许时段，按立即唤醒处理")
        return WakePlan(now, None)
    start, end = next_window
    offset_seconds = rng() * max(0, max_offset_seconds)
    moment = start + dt.timedelta(seconds=offset_seconds)
    if moment >= end:
        moment = start
    return WakePlan(moment, max(1, int((end - moment).total_seconds())))


def _load_zone(zone_id: str, tz_loader: Callable[[str], dt.tzinfo]) -> dt.tzinfo:
    try:
        return tz_loader(zone_id)
    except Exception as exc:  # noqa: BLE001 - 时区认不出来（写错或系统缺时区数据）时按 UTC 跑
        logger.warning(f"时区 {zone_id!r} 认不出来（{type(exc).__name__}），按 UTC 处理")
        return dt.timezone.utc


def _parse_window(raw: Any, index: int) -> AllowedWindow | None:
    if not isinstance(raw, dict):
        logger.warning(f"护栏 allowed_windows 第 {index} 项不是对象，忽略：{raw!r}")
        return None
    start = _parse_hhmm(raw.get("start"))
    end = _parse_hhmm(raw.get("end"))
    if start is None or end is None:
        logger.warning(f"护栏 allowed_windows 第 {index} 项的 start/end 认不出来，忽略：{raw!r}")
        return None
    return AllowedWindow(days=_parse_days(raw.get("days"), index), start=start, end=end)


def _parse_hhmm(raw: Any) -> dt.time | None:
    """把 "HH:mm" 读成时刻；格式不对为 None。"""
    parts = str(raw or "").split(":")
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return dt.time(hour=hour, minute=minute)


def _parse_days(raw: Any, index: int) -> frozenset[int]:
    """把 days 读成 ISO 星期号集合；空与缺失表示每天；全都没认出来也按每天处理并记日志。"""
    if not isinstance(raw, list) or not raw:
        return frozenset()
    parsed: set[int] = set()
    for item in raw:
        if isinstance(item, int) and not isinstance(item, bool):
            if 1 <= item <= 7:
                parsed.add(item)
            else:
                logger.warning(f"护栏 allowed_windows 第 {index} 项的星期号 {item!r} 超出 1~7，忽略")
            continue
        number = _DAY_NUMBERS.get(str(item).strip().lower())
        if number is None:
            logger.warning(f"护栏 allowed_windows 第 {index} 项的星期 {item!r} 认不出来，忽略")
        else:
            parsed.add(number)
    if not parsed:
        logger.warning(f"护栏 allowed_windows 第 {index} 项的 days 全都没认出来，按每天处理")
        return frozenset()
    return frozenset(parsed)
