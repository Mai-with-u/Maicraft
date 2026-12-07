"""护栏时段的读取与唤醒时刻计算：全部用固定偏移时区与注入的随机数，不读真实时区数据。"""

from __future__ import annotations

import datetime as dt

from maicraft.guardrail import Guardrail, guardrail_of, wake_moment

# 固定偏移 +8 的时区，扮演 Asia/Shanghai；不依赖系统时区数据
TZ = dt.timezone(dt.timedelta(hours=8))


def aware(hour: int, minute: int = 0, *, day: int = 8) -> dt.datetime:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def window(start: str, end: str, days: list | None = None) -> dict:
    raw: dict = {"start": start, "end": end}
    if days is not None:
        raw["days"] = days
    return raw


def make_guardrail(windows: list[dict], **extra) -> Guardrail:
    data = {"zone_id": "Asia/Shanghai", "allowed_windows": windows, **extra}
    return guardrail_of({"guardrail": data}, tz_loader=lambda _key: TZ)


def plan_at(now: dt.datetime, guardrail: Guardrail, *, rng_values: list[float] | None = None):
    values = list(rng_values or [0.0])
    return wake_moment(now, guardrail, max_offset_seconds=300, rng=lambda: values.pop(0))


# guardrail_of 读取


def test_missing_guardrail_is_unrestricted():
    guardrail = guardrail_of({}, tz_loader=lambda _key: TZ)
    assert guardrail.unrestricted
    assert guardrail.max_session_duration_seconds == 7200


def test_zone_that_fails_to_load_falls_back_to_utc():
    def broken(_key: str) -> dt.tzinfo:
        raise LookupError("没有时区数据")

    guardrail = guardrail_of({"zone_id": "Asia/Shanghai"}, tz_loader=broken)
    assert guardrail.zone is dt.timezone.utc


def test_max_session_seconds_read_from_guardrail():
    guardrail = make_guardrail([], max_session_duration_seconds=3600)
    assert guardrail.max_session_duration_seconds == 3600


def test_day_names_and_numbers_both_parse():
    guardrail = make_guardrail([window("20:00", "22:00", ["Monday", "WED", 5])])
    window_days = guardrail.windows[0].days
    assert window_days == {1, 3, 5}


def test_unknown_days_are_treated_as_every_day():
    guardrail = make_guardrail([window("20:00", "22:00", ["NOTADAY"])])
    assert guardrail.windows[0].days == frozenset()


# 在时段内与余量


def test_in_window_remaining_seconds():
    guardrail = make_guardrail([window("20:00", "22:00")])
    assert guardrail.seconds_remaining(aware(20, 30)) == 5400
    assert guardrail.seconds_remaining(aware(21, 59)) == 60
    assert guardrail.seconds_remaining(aware(22, 0)) == 0


def test_unrestricted_seconds_remaining_is_none():
    assert make_guardrail([]).seconds_remaining(aware(3, 0)) is None


def test_window_containing_crosses_midnight():
    guardrail = make_guardrail([window("22:00", "06:00")])
    assert guardrail.seconds_remaining(aware(3, 0, day=9)) == 3 * 3600
    assert guardrail.seconds_remaining(aware(23, 0)) == 7 * 3600
    assert guardrail.seconds_remaining(aware(21, 0)) == 0


# 唤醒时刻


def test_unrestricted_wakes_now_without_duration():
    plan = plan_at(aware(3, 0), make_guardrail([]))
    assert plan.moment == aware(3, 0)
    assert plan.duration_seconds is None


def test_in_window_wakes_now_with_remaining_duration():
    plan = plan_at(aware(20, 30), make_guardrail([window("20:00", "22:00")]))
    assert plan.moment == aware(20, 30)
    assert plan.duration_seconds == 5400


def test_out_of_window_wakes_at_next_start_without_offset():
    guardrail = make_guardrail([window("20:00", "22:00")])
    plan = plan_at(aware(23, 0), guardrail, rng_values=[0.0])
    # 23:00 已出时段：下一窗是明天 20:00
    assert plan.moment == aware(20, 0, day=9)
    assert plan.duration_seconds == 2 * 3600


def test_offset_only_pushes_forward_and_keeps_duration_in_step():
    guardrail = make_guardrail([window("20:00", "22:00")])
    plan = plan_at(aware(10, 0), guardrail, rng_values=[1.0])
    # 偏移取满 5 分钟
    assert plan.moment == aware(20, 5)
    assert plan.duration_seconds == 2 * 3600 - 300


def test_offset_that_reaches_window_end_falls_back_to_start():
    guardrail = make_guardrail([window("23:50", "23:55")])
    plan = wake_moment(aware(10, 0), guardrail, max_offset_seconds=30 * 60, rng=lambda: 1.0)
    assert plan.moment == aware(23, 50)
    assert plan.duration_seconds == 300


def test_cross_midnight_window_wakes_next_day_start():
    guardrail = make_guardrail([window("22:00", "06:00")])
    plan = plan_at(aware(7, 0), guardrail, rng_values=[0.0])
    assert plan.moment == aware(22, 0)
    assert plan.duration_seconds == 8 * 3600


def test_days_limit_which_window_applies():
    # 2026-12-08 是周二；窗口只开周一
    guardrail = make_guardrail([window("20:00", "22:00", [1])])
    plan = plan_at(aware(20, 30), guardrail, rng_values=[0.0])
    # 周二晚上不在时段内，下一窗是 12-14（周一）20:00
    assert plan.moment == dt.datetime(2026, 12, 14, 20, 0, tzinfo=TZ)


def test_start_equal_to_end_window_never_matches():
    guardrail = make_guardrail([window("20:00", "20:00")])
    assert guardrail.seconds_remaining(aware(20, 0)) == 0
    # 找不到可用窗口时按立即唤醒处理（403 的防御分支兜住）
    plan = plan_at(aware(10, 0), guardrail)
    assert plan.moment == aware(10, 0)
    assert plan.duration_seconds is None
