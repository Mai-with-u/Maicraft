"""生命周期主循环的状态机直测：启动三分支、唤醒分派、被顶与下线接续、优雅退出。

时间用 ManualClock 与跟随它推进的墙钟假件；控制接口用按次序变化回复的假 HTTP 层；
agent 用挂住到 stop 的假件，全部不联网、不睡真实时间。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from contextlib import suppress
from typing import Any

from maicraft.agent_session import LifecycleState
from maicraft.config import MaicraftConfig
from maicraft.control_client import ControlClient
from maicraft.maigo_adapter import BranchCommandMessage
from maicraft.supervisor import (
    LOGOUT_REASON,
    Supervisor,
)
from tests.fakes import (
    FakeMaigoCommandChannel,
    FakeMaigoSessionHooks,
    FakeOnDemandOnlineAgent,
    FakeOnlineAgent,
    ManualClock,
    ScriptedControlHttp,
    control_error,
    control_status_snapshot,
    flat_control_status_snapshot,
)

# 固定偏移 +8 的时区与一个基准时刻：2026-12-08（周二）20:30，落在 20:00~22:00 的窗口里
TZ = dt.timezone(dt.timedelta(hours=8))
BASE_TIME = dt.datetime(2026, 12, 8, 20, 30, tzinfo=TZ)
# 时段外与单窗外的守卫配置
IN_WINDOW_GUARDRAIL = {"zone_id": "X", "allowed_windows": [{"start": "20:00", "end": "22:00"}]}
OUT_OF_WINDOW_GUARDRAIL = {"zone_id": "X", "allowed_windows": [{"start": "06:00", "end": "08:00"}]}


class WallClock:
    """跟随 ManualClock 推进的墙钟假件：基准时刻加上假时钟已推进的秒数。"""

    def __init__(self, clock: ManualClock, base: dt.datetime) -> None:
        self._clock = clock
        self._base = base
        self._origin = clock.now

    def __call__(self) -> dt.datetime:
        return self._base + dt.timedelta(seconds=self._clock.now - self._origin)


class Harness:
    """Supervisor 与假控制接口、假 agent、假时钟的组装：start 之后靠让出事件循环推进。"""

    def __init__(self, store: Any | None = None, *, maigo: Any | None = None) -> None:
        self.clock = ManualClock()
        self.http = ScriptedControlHttp()
        self.control = ControlClient("http://127.0.0.1:8766", sender=self.http)
        self.agent = FakeOnlineAgent()
        self.wall = WallClock(self.clock, BASE_TIME)
        self.sleep_calls: list[float] = []
        self.rng_values: list[float] = []
        config = MaicraftConfig()
        config.server_bot.poll_interval_seconds = 1
        config.server_bot.handover_wait_minutes = 1
        config.server_bot.max_wake_offset_minutes = 5
        self.supervisor = Supervisor(
            config,
            control=self.control,
            agent=self.agent,
            store=store,
            maigo=maigo,
            clock=self.clock,
            sleep=self._sleep,
            wall_now=self.wall,
            rng=lambda: self.rng_values.pop(0) if self.rng_values else 0.0,
            tz_loader=lambda _key: TZ,
        )
        self._task: asyncio.Task[None] | None = None

    async def _sleep(self, seconds: float) -> None:
        self.sleep_calls.append(seconds)
        self.clock.advance(seconds)
        await asyncio.sleep(0)

    def start(self) -> None:
        self._task = asyncio.create_task(self.supervisor.run())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task

    # 剧本：依次入队 /control/status 的状态快照；wake 需要的回复用 script 入队

    def statuses(self, *states: str, guardrail: dict[str, Any] | None = None) -> None:
        for state in states:
            self.http.script(
                "GET", "/control/status", 200, control_status_snapshot(state, guardrail or IN_WINDOW_GUARDRAIL)
            )

    def wake_replies(self, *items: tuple[int, str]) -> None:
        for status_code, text in items:
            self.http.script("POST", "/control/wake", status_code, text)

    def wake_requests(self) -> list[dict[str, Any] | None]:
        return [body for method, _url, body, _headers in self.http.requests if method == "POST"]


async def until(condition, *, tries: int = 5000) -> None:
    """靠让出事件循环等条件成立，不等待真实时间。"""
    for _ in range(tries):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("条件没有在限定次数内成立")


async def pump(rounds: int = 200) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


# 启动三分支


async def test_startup_server_bot_online_takes_over_without_wake():
    harness = Harness()
    harness.statuses("SERVER_BOT_ONLINE")
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())
    assert harness.agent.begins == 1
    assert harness.wake_requests() == []
    assert harness.supervisor.state is LifecycleState.PRESENT
    await harness.stop()


async def test_startup_client_online_waits_for_logout_then_wakes():
    harness = Harness()
    harness.statuses(
        "CLIENT_ONLINE",
        "CLIENT_ONLINE",
        "OFFLINE",
        "OFFLINE",  # 缓冲结束后重新读状态再唤醒
    )
    harness.wake_replies((200, control_status_snapshot("SERVER_BOT_ONLINE")))
    harness.start()
    await until(lambda: len(harness.wake_requests()) == 1)
    assert harness.agent.stops == 0
    # 缓冲等待出现在 sleep 记录里（handover_wait_minutes=1 → 60 秒）
    assert 60.0 in harness.sleep_calls
    await harness.stop()


async def test_startup_offline_sleeps_until_window_then_wakes():
    harness = Harness()
    # 启动认处境读一次，唤醒前再读一次
    harness.statuses("OFFLINE", "OFFLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    # 当前 20:30 在窗口（20~22 点）内：第一次读状态后立即唤醒，不下发别的等待
    await until(lambda: len(harness.wake_requests()) == 1)
    body = harness.wake_requests()[0]
    assert body == {"reason": "到达作息时段，角色上线", "duration_seconds": 5400}
    await harness.stop()


async def test_startup_offline_out_of_window_sleeps_to_next_start():
    harness = Harness()
    harness.http.script("GET", "/control/status", 200, control_status_snapshot("OFFLINE", OUT_OF_WINDOW_GUARDRAIL))
    harness.wake_replies((200, "{}"))
    harness.start()
    # 20:30 不在 06~08 点的窗口：睡到明天 06:00（rng 恒 0，无偏移）
    await until(lambda: harness.sleep_calls and harness.sleep_calls[0] > 30000)
    assert harness.wake_requests() == []
    await harness.stop()


# 唤醒被拒的分派


async def test_wake_rejected_409_waits_client_offline_and_retries():
    harness = Harness()
    harness.statuses(
        "OFFLINE",
        "CLIENT_ONLINE",
        "OFFLINE",
        "OFFLINE",
    )
    harness.wake_replies(
        (409, control_error(409, "client_online", "真人客户端在线")),
        (200, "{}"),
    )
    harness.start()
    await until(lambda: len(harness.wake_requests()) == 2)
    assert 60.0 in harness.sleep_calls  # 退服后的缓冲
    await harness.stop()


async def test_wake_rejected_403_recomputes_next_window():
    harness = Harness()
    # 启动认处境读一次、唤醒前读一次；403 后重算时读到时段外的配置
    harness.statuses("OFFLINE", "OFFLINE")
    harness.http.script("GET", "/control/status", 200, control_status_snapshot("OFFLINE", OUT_OF_WINDOW_GUARDRAIL))
    harness.wake_replies((403, control_error(403, "outside_allowed_window", "不在允许时段")))
    harness.start()
    # 403 后重算：睡到下一窗起点，不再立刻重试唤醒
    await until(lambda: any(delay > 30000 for delay in harness.sleep_calls))
    assert len(harness.wake_requests()) == 1
    await harness.stop()


async def test_wake_rejected_503_backs_off_then_succeeds():
    harness = Harness()
    harness.statuses("OFFLINE", "OFFLINE", "OFFLINE")
    harness.wake_replies(
        (503, control_error(503, "low_tps", "TPS 太低")),
        (200, "{}"),
    )
    harness.start()
    await until(lambda: len(harness.wake_requests()) == 2)
    assert 2.0 in harness.sleep_calls  # 第一次退避
    assert harness.supervisor.state is LifecycleState.PRESENT
    await harness.stop()


async def test_wake_unreachable_backs_off_then_succeeds():
    harness = Harness()
    harness.http.send_error = OSError("连接被拒绝")
    harness.wake_replies((200, "{}"))
    harness.start()
    await until(lambda: harness.sleep_calls)  # 状态读取的退避
    harness.http.send_error = None
    harness.statuses("OFFLINE")
    await until(lambda: len(harness.wake_requests()) == 1)
    assert harness.supervisor.state is LifecycleState.PRESENT
    await harness.stop()


# 在线会话的监督


async def test_session_offline_within_window_rewakes_immediately():
    """单趟上限被掐断（仍在时段内）：停 agent、立即重新唤醒，整段在线是多趟接起来。"""
    harness = Harness()
    harness.statuses("SERVER_BOT_ONLINE", "OFFLINE", "OFFLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    await until(lambda: harness.agent.stops == 1)
    await until(lambda: harness.agent.begins == 2 and harness.agent.entered_run.is_set())
    assert len(harness.wake_requests()) == 1
    # 接续唤醒的原因换成接续
    assert harness.wake_requests()[0]["reason"] == "仍在时段内，接续上线"
    await harness.stop()


async def test_session_offline_out_of_window_returns_to_standby():
    harness = Harness()
    harness.statuses("SERVER_BOT_ONLINE")
    harness.http.script("GET", "/control/status", 200, control_status_snapshot("OFFLINE", OUT_OF_WINDOW_GUARDRAIL))
    harness.wake_replies((200, "{}"))
    harness.start()
    await until(lambda: harness.agent.stops == 1)
    # 出了时段：回到待命，睡到下一窗起点
    await until(lambda: any(delay > 30000 for delay in harness.sleep_calls))
    assert harness.supervisor.state is LifecycleState.STANDBY
    await harness.stop()


async def test_session_kicked_by_client_waits_logout_buffer_then_rewakes():
    harness = Harness()
    harness.statuses(
        "SERVER_BOT_ONLINE",
        "CLIENT_ONLINE",
        "CLIENT_ONLINE",
        "OFFLINE",
        "OFFLINE",
    )
    harness.wake_replies((200, "{}"))
    harness.start()
    await until(lambda: harness.agent.stops == 1)
    await until(lambda: harness.agent.begins == 2)
    assert 60.0 in harness.sleep_calls  # 等真人退服后的缓冲
    assert len(harness.wake_requests()) == 1
    assert harness.wake_requests()[0]["reason"] == "真人退服，角色重新上线"
    await harness.stop()


async def test_session_status_unreachable_keeps_supervising():
    harness = Harness()
    harness.statuses("SERVER_BOT_ONLINE")
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())
    harness.http.send_error = OSError("服务器重启中")
    await pump(100)
    # 控制接口连不上：agent 不被打断，继续在线监督
    assert harness.agent.stops == 0
    assert harness.supervisor.state is LifecycleState.PRESENT
    await harness.stop()


async def test_agent_loop_restarted_when_it_exits_early():
    harness = Harness()
    harness.statuses("SERVER_BOT_ONLINE", "SERVER_BOT_ONLINE")
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())
    harness.agent._stop_requested.set()  # 让 agent.run 自己退出，模拟意外
    harness.agent.entered_run.clear()
    await until(lambda: harness.agent.begins == 2)
    await until(lambda: harness.agent.entered_run.is_set())
    assert harness.agent.stops == 0  # 意外退出不走 stop，直接重开
    await harness.stop()


# 三态


def test_state_reflects_online_and_quiet():
    harness = Harness()
    assert harness.supervisor.state is LifecycleState.STANDBY
    harness.supervisor._online = True
    assert harness.supervisor.state is LifecycleState.PRESENT
    harness.agent.quiet = True
    assert harness.supervisor.state is LifecycleState.QUIET


# 不限时段的唤醒不下发时长


async def test_wake_without_windows_omits_duration_seconds():
    harness = Harness()
    harness.statuses("OFFLINE", guardrail={"zone_id": "X"})
    harness.wake_replies((200, "{}"))
    harness.start()
    await until(lambda: len(harness.wake_requests()) == 1)
    assert harness.wake_requests()[0] == {"reason": "到达作息时段，角色上线"}
    await harness.stop()


# 优雅退出


async def test_cancel_while_online_requests_graceful_logout():
    harness = Harness()
    harness.statuses("SERVER_BOT_ONLINE")
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True, "data": {"summary": "已下线"}}))
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())
    await harness.stop()  # 模拟退出信号取消
    assert harness.agent.stops >= 1
    sleeps = [body for method, _url, body, _headers in harness.http.requests if method == "POST"]
    assert sleeps[-1] == {"mode": "graceful", "reason": LOGOUT_REASON}


async def test_cancel_while_standby_does_not_call_sleep():
    harness = Harness()
    harness.http.script("GET", "/control/status", 200, control_status_snapshot("OFFLINE", OUT_OF_WINDOW_GUARDRAIL))
    harness.start()
    await until(lambda: harness.sleep_calls)  # 已进入待命的长睡
    await harness.stop()
    assert all(method != "POST" for method, *_rest in harness.http.requests)


# 真实 MaiCraftMod 的扁平 /control/status 响应回归


async def test_flat_status_takeover_and_out_of_window_sleep():
    """真实 mod 把 state 与 guardrail 平铺在顶层，能正常接管会话并在出时段后回待命长睡。"""
    harness = Harness()
    harness.http.script(
        "GET", "/control/status", 200, flat_control_status_snapshot("SERVER_BOT_ONLINE", IN_WINDOW_GUARDRAIL)
    )
    harness.http.script("GET", "/control/status", 200, flat_control_status_snapshot("OFFLINE", OUT_OF_WINDOW_GUARDRAIL))
    harness.http.script("GET", "/control/status", 200, flat_control_status_snapshot("OFFLINE", OUT_OF_WINDOW_GUARDRAIL))
    harness.start()
    await until(lambda: harness.agent.begins == 1 and harness.agent.stops == 1)
    await until(lambda: any(delay > 30000 for delay in harness.sleep_calls))
    assert harness.supervisor.state is LifecycleState.STANDBY
    assert harness.wake_requests() == []
    await harness.stop()


async def test_flat_status_client_handover_waits_offline_and_wakes_with_window_duration():
    """真实扁平响应下被真人顶掉后，能认出 CLIENT_ONLINE -> OFFLINE 并按护栏余量重新唤醒。"""
    harness = Harness()
    for state in ("CLIENT_ONLINE", "CLIENT_ONLINE", "OFFLINE", "OFFLINE"):
        harness.http.script("GET", "/control/status", 200, flat_control_status_snapshot(state, IN_WINDOW_GUARDRAIL))
    harness.wake_replies((200, flat_control_status_snapshot("SERVER_BOT_ONLINE", IN_WINDOW_GUARDRAIL)))
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True, "status": "slept"}))
    harness.start()
    await until(lambda: len(harness.wake_requests()) == 1)
    assert 60.0 in harness.sleep_calls
    # 窗口总余量 5400 秒减去 1 秒轮询与 60 秒退服缓冲，恰好剩 5339 秒
    assert harness.wake_requests()[0] == {"reason": "真人退服，角色重新上线", "duration_seconds": 5339}
    await harness.stop()


# 按需模式（on_demand）与角色主动下线


class OnDemandHarness(Harness):
    """按需模式专用测试脚手架：启用 wake_mode='on_demand'、跨端指令通道与可主动下线的假 agent。"""

    def __init__(self, *, maigo: Any | None = None) -> None:
        self.clock = ManualClock()
        self.http = ScriptedControlHttp()
        self.control = ControlClient("http://127.0.0.1:8766", sender=self.http)
        self.agent = FakeOnDemandOnlineAgent()
        self.commands = FakeMaigoCommandChannel()
        self.wall = WallClock(self.clock, BASE_TIME)
        self.sleep_calls: list[float] = []
        self.rng_values: list[float] = []
        config = MaicraftConfig()
        config.server_bot.wake_mode = "on_demand"
        config.server_bot.poll_interval_seconds = 1
        config.server_bot.handover_wait_minutes = 1
        config.server_bot.max_wake_offset_minutes = 5
        self.supervisor = Supervisor(
            config,
            control=self.control,
            agent=self.agent,
            maigo=maigo,
            commands=self.commands,
            clock=self.clock,
            sleep=self._sleep,
            wall_now=self.wall,
            rng=lambda: self.rng_values.pop(0) if self.rng_values else 0.0,
            tz_loader=lambda _key: TZ,
        )
        self._task: asyncio.Task[None] | None = None

    def wake_requests(self) -> list[dict[str, Any] | None]:
        return [body for method, url, body, _headers in self.http.requests if method == "POST" and "/wake" in url]


async def test_on_demand_stays_standby_until_wake_command_and_notifies_agent() -> None:
    """按需模式启动后待命不自醒；收到 QQ 唤醒指令才调 /control/wake 并把缘由传给游戏内 agent。"""
    harness = OnDemandHarness()
    harness.statuses("OFFLINE", "OFFLINE", "SERVER_BOT_ONLINE")
    harness.wake_replies((200, flat_control_status_snapshot("SERVER_BOT_ONLINE")))
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True}))
    harness.start()
    await pump(50)
    assert harness.commands.started is True
    assert harness.supervisor.state is LifecycleState.STANDBY
    assert harness.wake_requests() == []

    harness.commands.push(
        BranchCommandMessage(
            command_id="cmd-wake-1",
            target_branch="maicraft",
            source_branch="maibot",
            action="wake",
            reason="群里喊 111 上号一起修刷铁机",
            requester="群友A",
        )
    )
    await until(lambda: len(harness.commands.acks) == 1)
    await until(lambda: harness.agent.entered_run.is_set())
    assert harness.commands.acks[0][:3] == ("cmd-wake-1", "completed", "woken")
    assert harness.supervisor.state is LifecycleState.PRESENT
    assert harness.agent.external_wakes == [("群里喊 111 上号一起修刷铁机", "群友A")]
    assert len(harness.wake_requests()) == 1
    assert "群里喊 111 上号一起修刷铁机" in str(harness.wake_requests()[0]["reason"])

    # 在线期间再发一次 wake：直接回执 already_online 并转告游戏内 agent，不重复调 /control/wake
    harness.commands.push(
        BranchCommandMessage(
            command_id="cmd-wake-2",
            target_branch="maicraft",
            source_branch="maibot",
            action="wake",
            reason="又有人喊上号",
            requester="群友B",
        )
    )
    await until(lambda: len(harness.commands.acks) == 2)
    assert harness.commands.acks[1][:3] == ("cmd-wake-2", "completed", "already_online")
    assert harness.agent.external_wakes[-1] == ("又有人喊上号", "群友B")
    assert len(harness.wake_requests()) == 1
    await harness.stop()


async def test_on_demand_wake_rejected_reports_real_outcome() -> None:
    """按需模式遇到真人在线、不在时段或连不上服务端时，如实把拒绝原因回执给 MaiGO。"""
    harness = OnDemandHarness()
    harness.http.script("GET", "/control/status", 200, flat_control_status_snapshot("OFFLINE"))
    harness.http.script("GET", "/control/status", 200, flat_control_status_snapshot("CLIENT_ONLINE"))
    harness.http.script("GET", "/control/status", 200, flat_control_status_snapshot("OFFLINE", OUT_OF_WINDOW_GUARDRAIL))
    harness.start()
    await pump(30)

    harness.commands.push(
        BranchCommandMessage(command_id="c-client", target_branch="maicraft", source_branch="maibot", action="wake")
    )
    await until(lambda: len(harness.commands.acks) == 1)
    assert harness.commands.acks[0][:3] == ("c-client", "rejected", "client_online")

    harness.commands.push(
        BranchCommandMessage(command_id="c-window", target_branch="maicraft", source_branch="maibot", action="wake")
    )
    await until(lambda: len(harness.commands.acks) == 2)
    assert harness.commands.acks[1][:3] == ("c-window", "rejected", "outside_allowed_window")

    harness.http.send_error = OSError("连接被拒绝")
    harness.commands.push(
        BranchCommandMessage(command_id="c-down", target_branch="maicraft", source_branch="maibot", action="wake")
    )
    await until(lambda: len(harness.commands.acks) == 3)
    assert harness.commands.acks[2][:3] == ("c-down", "rejected", "server_offline")
    assert harness.supervisor.state is LifecycleState.STANDBY
    await harness.stop()


async def test_on_demand_voluntary_leave_game_sleeps_and_returns_to_standby() -> None:
    """角色调用 leave_game 主动下线：不重启 agent，签入 MaiGO、请求 mod 优雅休眠并回到待命不再自醒。"""
    maigo = FakeMaigoSessionHooks()
    harness = OnDemandHarness(maigo=maigo)
    harness.statuses("SERVER_BOT_ONLINE", "SERVER_BOT_ONLINE")
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True}))
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())
    assert maigo.calls == ["begin"]

    harness.agent.request_leave("玩累了先下线歇会")
    await until(lambda: harness.supervisor.state is LifecycleState.STANDBY)
    await pump(40)

    assert harness.agent.begins == 1  # 绝不误当成意外崩溃重启
    assert maigo.calls == ["begin", "end"]
    sleep_posts = [body for method, url, body, _h in harness.http.requests if method == "POST" and "/sleep" in url]
    assert sleep_posts == [{"mode": "graceful", "reason": "玩累了先下线歇会"}]
    assert harness.wake_requests() == []  # 回到待命后不再自醒
    await harness.stop()


async def test_on_demand_external_sleep_command_logs_out_and_acks() -> None:
    """收到外部 sleep 指令：立刻停 agent、签入 MaiGO、优雅下线并回执 slept。"""
    maigo = FakeMaigoSessionHooks()
    harness = OnDemandHarness(maigo=maigo)
    harness.statuses("SERVER_BOT_ONLINE", "SERVER_BOT_ONLINE")
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True}))
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())

    harness.commands.push(
        BranchCommandMessage(
            command_id="cmd-sleep-1",
            target_branch="maicraft",
            source_branch="maibot",
            action="sleep",
            reason="群里决定先下线休息",
        )
    )
    await until(lambda: len(harness.commands.acks) == 1)
    assert harness.commands.acks[0][:3] == ("cmd-sleep-1", "completed", "slept")
    assert harness.supervisor.state is LifecycleState.STANDBY
    assert maigo.calls == ["begin", "end"]

    # 待命状态下再收到 sleep：直接回执 already_offline
    harness.commands.push(
        BranchCommandMessage(command_id="cmd-sleep-2", target_branch="maicraft", source_branch="maibot", action="sleep")
    )
    await until(lambda: len(harness.commands.acks) == 2)
    assert harness.commands.acks[1][:3] == ("cmd-sleep-2", "completed", "already_offline")
    await harness.stop()


async def test_on_demand_mod_offline_resumes_when_players_online_else_standby() -> None:
    """按需模式下遇到 mod 单趟下线：有真实玩家在服时无缝接续一次，无人时回到待命。"""
    harness = OnDemandHarness()
    harness.statuses("SERVER_BOT_ONLINE", "OFFLINE", "OFFLINE", "SERVER_BOT_ONLINE", "OFFLINE")
    harness.wake_replies((200, flat_control_status_snapshot("SERVER_BOT_ONLINE")))
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True}))
    harness.start()
    # 第一趟：有玩家在（quiet=False），被 mod 掐断后无缝续接一次
    await until(lambda: harness.agent.begins == 2 and harness.agent.entered_run.is_set())
    assert len(harness.wake_requests()) == 1

    # 第二趟：切到安静（服务器没人），再被 mod 掐断后回到待命不再自醒
    harness.agent.quiet = True
    await until(lambda: harness.supervisor.state is LifecycleState.STANDBY)
    await pump(40)
    assert len(harness.wake_requests()) == 1
    await harness.stop()
