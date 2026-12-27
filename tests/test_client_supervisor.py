"""直播客户端模式的生命周期直测：等进世界、短暂断开、离开后收尾、再次进世界、优雅退出。

时间用 ManualClock 推进；mod 的回复由测试改 ``Harness.reply`` 切换，不联网、不睡真实时间。
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import Any

from maicraft.agent.mod_protocol import NOT_IN_WORLD, ModReply, no_reply
from maicraft.agent_session import LifecycleState
from maicraft.client_supervisor import (
    SESSION_END_LEFT_WORLD,
    SESSION_END_PROCESS_EXIT,
    WORLD_ABSENT_GRACE_MS,
    WORLD_POLL_INTERVAL_MS,
    ClientSupervisor,
)
from maicraft.storage import open_local_store
from tests.fakes import FakeMaigoSessionHooks, ManualClock
from tests.test_supervisor import until

IN_WORLD = ModReply(ok=True, data={"name": "Mai"})
AT_MAIN_MENU = ModReply(ok=False, error_code=NOT_IN_WORLD, error_message="角色不在世界里")
GAME_CLOSED = no_reply("连不上")
GAME_BUSY = ModReply(ok=False, error_code="busy", error_message="游戏正忙")

GRACE_POLLS = WORLD_ABSENT_GRACE_MS // WORLD_POLL_INTERVAL_MS


class RestartableAgent:
    """能反复开停的 agent 假件：run 挂住到 stop，或按测试要求异常退出。"""

    def __init__(self) -> None:
        self.begins = 0
        self.runs = 0
        self.stops = 0
        self.is_quiet = False
        self._wake = asyncio.Event()
        self._error: Exception | None = None

    async def begin_online_session(self) -> None:
        self.begins += 1

    async def run(self) -> None:
        self.runs += 1
        self._wake.clear()
        await self._wake.wait()
        if self._error is not None:
            error, self._error = self._error, None
            raise error

    def stop(self) -> None:
        self.stops += 1
        self._wake.set()

    def crash(self) -> None:
        self._error = RuntimeError("测试异常")
        self._wake.set()


class Harness:
    """ClientSupervisor 与假 mod、假 agent 的组装；``step`` 走过指定次数的轮询间隔。"""

    def __init__(self, reply: ModReply, *, store: Any | None = None) -> None:
        self.reply = reply
        self.probes = 0
        self.clock = ManualClock()
        self.agent = RestartableAgent()
        self.maigo = FakeMaigoSessionHooks()
        self._permits = asyncio.Semaphore(0)
        self.supervisor = ClientSupervisor(
            call=self._call,
            agent=self.agent,
            store=store,
            maigo=self.maigo,
            clock=self.clock,
            sleep=self._sleep,
        )
        self._task: asyncio.Task[None] | None = None

    async def _call(self, name: str, arguments: dict[str, Any]) -> ModReply:
        assert (name, arguments) == ("observe", {"what": "self"})
        self.probes += 1
        return self.reply

    async def _sleep(self, seconds: float) -> None:
        await self._permits.acquire()
        self.clock.advance(seconds)

    async def start(self) -> None:
        self._task = asyncio.create_task(self.supervisor.run())
        await until(lambda: self.probes == 1)
        await self._settle()

    async def step(self, polls: int = 1) -> None:
        for _ in range(polls):
            target = self.probes + 1
            self._permits.release()
            await until(lambda target=target: self.probes >= target)
            await self._settle()

    async def _settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0)

    async def stop(self) -> None:
        assert self._task is not None
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task


async def test_waits_for_game_and_main_menu_then_starts() -> None:
    """游戏没开、停在主菜单都不启动 agent；进了世界才开始。"""
    harness = Harness(GAME_CLOSED)
    await harness.start()
    await harness.step(3)
    harness.reply = AT_MAIN_MENU
    await harness.step(3)
    assert harness.agent.runs == 0
    assert harness.supervisor.state is LifecycleState.STANDBY

    harness.reply = IN_WORLD
    await harness.step()
    assert (harness.agent.begins, harness.agent.runs) == (1, 1)
    assert harness.maigo.calls == ["begin"]
    assert harness.supervisor.state is LifecycleState.PRESENT
    await harness.stop()


async def test_busy_game_neither_starts_nor_ends_session() -> None:
    harness = Harness(GAME_BUSY)
    await harness.start()
    assert harness.agent.runs == 0
    harness.reply = IN_WORLD
    await harness.step()
    harness.reply = GAME_BUSY
    await harness.step(GRACE_POLLS * 2)
    assert harness.agent.stops == 0
    await harness.stop()


async def test_short_unreachable_keeps_agent_running() -> None:
    """端点短暂连不上：agent 自己会重连，这里不重开它，也不结束会话。"""
    harness = Harness(IN_WORLD)
    await harness.start()
    harness.reply = GAME_CLOSED
    await harness.step(GRACE_POLLS)
    harness.reply = IN_WORLD
    await harness.step()
    # 恢复后重新计时：再断一小段也不会累加成离开
    harness.reply = GAME_CLOSED
    await harness.step(GRACE_POLLS)
    assert (harness.agent.runs, harness.agent.stops) == (1, 0)
    assert harness.maigo.calls == ["begin"]
    await harness.stop()


async def test_quick_reentry_restarts_agent_in_same_session() -> None:
    """退出世界又很快回来：同一次会话里重开 agent，让它重读现场。"""
    harness = Harness(IN_WORLD)
    await harness.start()
    harness.reply = AT_MAIN_MENU
    await harness.step(2)
    harness.reply = IN_WORLD
    await harness.step(3)
    assert (harness.agent.begins, harness.agent.runs, harness.agent.stops) == (2, 2, 1)
    assert harness.maigo.calls == ["begin"]
    await harness.stop()


async def test_leaving_world_ends_session_and_next_entry_starts_new_one(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    harness = Harness(IN_WORLD, store=store)
    await harness.start()
    harness.reply = GAME_CLOSED
    await harness.step(GRACE_POLLS + 1)
    assert harness.agent.stops == 1
    assert harness.maigo.calls == ["begin", "end"]
    assert harness.supervisor.state is LifecycleState.STANDBY

    harness.reply = IN_WORLD
    await harness.step(2)
    assert harness.agent.runs == 2
    assert harness.maigo.calls == ["begin", "end", "begin"]
    await harness.stop()
    assert harness.maigo.calls == ["begin", "end", "begin", "end"]
    reasons = [row["end_reason"] for row in store.query("SELECT * FROM activity_sessions ORDER BY id")]
    assert reasons == [SESSION_END_LEFT_WORLD, SESSION_END_PROCESS_EXIT]
    store.close()


async def test_agent_crash_is_restarted() -> None:
    harness = Harness(IN_WORLD)
    await harness.start()
    harness.agent.crash()
    await harness.step()
    assert (harness.agent.begins, harness.agent.runs) == (2, 2)
    assert harness.maigo.calls == ["begin"]
    await harness.stop()


async def test_cancel_while_waiting_touches_nothing() -> None:
    harness = Harness(AT_MAIN_MENU)
    await harness.start()
    await harness.stop()
    assert harness.agent.stops == 0
    assert harness.maigo.calls == []
