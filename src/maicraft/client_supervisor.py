"""直播客户端模式的生命周期主循环：角色在世界里就让 agent 玩，离开世界就停下等。

这个模式操作本机游戏客户端里的角色，客户端的 mod 端点没有 ``/control`` 控制接口，
角色何时进出世界由开客户端的真人决定。这里只靠 ``observe(what=self)`` 判断角色在不在
世界里：读得到就开始一次会话，持续读不到就结束会话，然后继续等下一次进世界。
真人在线是这个模式的前提，不会因此让位。

短暂读不到不结束会话：端点连不上（游戏卡顿、超时）由 agent 自己重连；角色退出世界又很快
回来（换服务器、掉线重进）时端点一直是通的，agent 察觉不到，由这里重开它，让它重读现场。
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable
from enum import Enum

from maicraft.agent.mod_protocol import NO_REPLY, NOT_IN_WORLD, OBSERVE, McpCall
from maicraft.agent_session import AgentSessionHost, OnlineAgent
from maicraft.maigo_adapter import MaigoSessionHooks
from maicraft.storage import LocalStore
from maicraft.utils.logger import get_logger

logger = get_logger("ClientSupervisor")

# 多久看一次角色在不在世界里（毫秒）
WORLD_POLL_INTERVAL_MS = 5_000
# 持续读不到角色这么久才结束会话（毫秒）：换服务器、短暂断线不算离开
WORLD_ABSENT_GRACE_MS = 30_000

SESSION_END_LEFT_WORLD = "客户端离开世界或游戏已关闭"
SESSION_END_PROCESS_EXIT = "agent 进程退出，停止操作客户端里的角色"


class WorldPresence(Enum):
    """一次探测的结论。"""

    IN_WORLD = "in_world"
    # 游戏开着，但角色不在世界里
    NOT_IN_WORLD = "not_in_world"
    # 连不上 mod 的端点：游戏没开，或卡住没有回复
    UNREACHABLE = "unreachable"
    # mod 回了别的错误（比如正忙），说明不了在不在
    UNKNOWN = "unknown"


class ClientSupervisor(AgentSessionHost):
    """跟着客户端进出世界开关 agent 的生命周期主循环。``run`` 一直运行到被取消。"""

    def __init__(
        self,
        *,
        call: McpCall,
        agent: OnlineAgent,
        store: LocalStore | None = None,
        maigo: MaigoSessionHooks | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall_now: Callable[[], dt.datetime] | None = None,
    ) -> None:
        """``call`` 调用 mod 的工具；连不上时要回 ``no_reply`` 的统一回复，而不是抛异常。"""
        super().__init__(agent=agent, store=store, maigo=maigo, clock=clock, sleep=sleep, wall_now=wall_now)
        self._call = call

    async def run(self) -> None:
        """常驻：被取消时停掉 agent、结束会话，然后返回。客户端本身不受影响。"""
        try:
            while True:
                await self._wait_until_in_world()
                await self._online_session()
        except asyncio.CancelledError:
            logger.info("收到退出信号，停止操作客户端里的角色")
        finally:
            await self._end_session(SESSION_END_PROCESS_EXIT)

    async def _wait_until_in_world(self) -> None:
        """等到角色在世界里：游戏没开、停在主菜单都继续等。"""
        waiting_logged = False
        while await self._probe_world() is not WorldPresence.IN_WORLD:
            if not waiting_logged:
                logger.info("等待游戏客户端进入世界")
                waiting_logged = True
            await self._sleep(WORLD_POLL_INTERVAL_MS / 1000)

    async def _online_session(self) -> None:
        """跑 agent 主循环，直到角色持续不在世界里。"""
        self._online = True
        self._record_session_start()
        await self._agent.begin_online_session()
        await self._begin_maigo_session()
        self._agent_task = asyncio.create_task(self._agent.run())
        logger.info("客户端已进入世界，agent 主循环已启动")
        absent_since_ms: int | None = None
        left_world = False
        while True:
            await self._sleep(WORLD_POLL_INTERVAL_MS / 1000)
            presence = await self._probe_world()
            if presence is WorldPresence.UNKNOWN:
                continue
            if presence is not WorldPresence.IN_WORLD:
                left_world = left_world or presence is WorldPresence.NOT_IN_WORLD
                now_ms = self._now_ms()
                if absent_since_ms is None:
                    absent_since_ms = now_ms
                if now_ms - absent_since_ms >= WORLD_ABSENT_GRACE_MS:
                    logger.info("客户端已离开世界，结束这次会话")
                    await self._end_session(SESSION_END_LEFT_WORLD)
                    return
                continue
            absent_since_ms = None
            if left_world:
                left_world = False
                logger.info("客户端很快回到了世界里，重开 agent 主循环并重读现场")
                await self._stop_agent()
                await self._restart_agent()
            elif self._agent_task is not None and self._agent_task.done():
                self._log_agent_exit(self._agent_task)
                await self._restart_agent()

    async def _end_session(self, reason: str) -> None:
        """停掉 agent 并给会话收尾；没有进行中的会话时只确保 agent 已停。"""
        await self._stop_agent()
        if not self._online:
            return
        self._online = False
        self._record_session_end(reason)
        await self._end_maigo_session()

    async def _probe_world(self) -> WorldPresence:
        """读一次自己，判断角色在不在世界里；游戏没开也算不在。"""
        reply = await self._call(OBSERVE, {"what": "self"})
        if reply.ok:
            return WorldPresence.IN_WORLD
        if reply.error_code == NOT_IN_WORLD:
            return WorldPresence.NOT_IN_WORLD
        if reply.error_code == NO_REPLY:
            return WorldPresence.UNREACHABLE
        logger.warning(f"读不出角色在不在世界里，稍后再看：{reply.error_code} {reply.error_message}")
        return WorldPresence.UNKNOWN

    @staticmethod
    def _log_agent_exit(task: asyncio.Task[None]) -> None:
        """agent 主循环不该自己退出：把原因写进日志，再由调用方重新启动。"""
        exc = None if task.cancelled() else task.exception()
        detail = f"：{type(exc).__name__}: {exc}" if exc is not None else ""
        logger.warning(f"agent 主循环提前退出，重新启动{detail}")

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)
