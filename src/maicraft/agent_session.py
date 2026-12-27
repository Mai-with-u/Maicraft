"""在线会话的公共部分：把 agent 主循环跑起来、停下去，并记录每次会话的起止。

服务端模式（supervisor.py）和直播客户端模式（client_supervisor.py）判断角色何时在线的
依据不同，但会话开始与结束要做的事一样：开关 agent 主循环、写本地活动记录、签出与签入
MaiGO 场次。这些放在两者共同的父类里。
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable
from contextlib import suppress
from enum import Enum
from typing import Protocol

from maicraft.maigo_adapter import MaigoSessionHooks
from maicraft.storage import LocalStore
from maicraft.utils.logger import get_logger

logger = get_logger("AgentSession")

# 停 agent 主循环的时限：先请求停下，超过就强制取消
AGENT_STOP_TIMEOUT_S = 10.0


class LifecycleState(Enum):
    """agent 三态：待命（角色不在世界里）、在线—有人在、在线—没人在。"""

    STANDBY = "standby"
    PRESENT = "present"
    QUIET = "quiet"


class OnlineAgent(Protocol):
    """生命周期主循环手里的 agent：能开上线会话、常驻运行、被要求停下、报告当前空闲档位。"""

    async def begin_online_session(self) -> None:
        """刚被唤醒上线时调用：建立在线玩家名单、选定空闲档位。"""
        ...

    async def run(self) -> None:
        """常驻主循环；被取消或被要求停下时返回。"""
        ...

    def stop(self) -> None:
        """请求常驻主循环停下。"""
        ...

    @property
    def is_quiet(self) -> bool:
        """现在是不是没人在的安静档位。"""
        ...


class AgentSessionHost:
    """持有 agent 并管理一次在线会话的开始与结束；何时开始、何时结束由子类决定。"""

    def __init__(
        self,
        *,
        agent: OnlineAgent,
        store: LocalStore | None,
        maigo: MaigoSessionHooks | None,
        clock: Callable[[], float] | None,
        sleep: Callable[[float], Awaitable[None]],
        wall_now: Callable[[], dt.datetime] | None,
    ) -> None:
        self._agent = agent
        # MaiGO 场次钩子；联动部署时上线签出、下线签入，失败只记日志
        self._maigo = maigo
        # 本地 SQLite 存储；打不开时是 None，会话起止这次不落库
        self._local_store = store
        self._sleep = sleep
        self._clock: Callable[[], float] = clock if clock is not None else self._loop_time_s
        self._wall_now: Callable[[], dt.datetime] = (
            wall_now if wall_now is not None else lambda: dt.datetime.now(dt.timezone.utc)
        )
        self._online = False
        self._agent_task: asyncio.Task[None] | None = None
        self._session_row_id: int | None = None

    @property
    def state(self) -> LifecycleState:
        """当前三态；在线态的两档由 agent 按在线玩家名单定。"""
        if not self._online:
            return LifecycleState.STANDBY
        return LifecycleState.QUIET if self._agent.is_quiet else LifecycleState.PRESENT

    def _record_session_start(self) -> None:
        """上线会话开始记一行；结束时按这一行补下线原因。写坏了只记日志。"""
        if self._local_store is None:
            return
        try:
            self._session_row_id = self._local_store.record_session_start(self._wall_now_ms())
        except Exception as exc:  # noqa: BLE001 - 落库失败不影响会话
            logger.warning(f"写本地库失败（会话开始）：{type(exc).__name__}: {exc}")
            self._session_row_id = None

    def _record_session_end(self, reason: str) -> None:
        """给本次会话补上结束时刻与下线原因；没有记录过的开始行就不动。"""
        row_id, self._session_row_id = self._session_row_id, None
        if self._local_store is None or row_id is None:
            return
        try:
            self._local_store.record_session_end(row_id, self._wall_now_ms(), reason)
        except Exception as exc:  # noqa: BLE001 - 落库失败不影响会话收尾
            logger.warning(f"写本地库失败（会话结束）：{type(exc).__name__}: {exc}")

    async def _begin_maigo_session(self) -> None:
        """联动部署时签出 MaiGO 场次；单独部署没有钩子，什么都不做。"""
        if self._maigo is None:
            return
        try:
            await self._maigo.session_begin()
        except Exception as exc:  # noqa: BLE001 - MaiGO 不在时不影响游戏
            logger.warning(f"MaiGO 签出失败，本会话不带 MaiGO 继续：{type(exc).__name__}: {exc}")

    async def _end_maigo_session(self) -> None:
        """联动部署时签入 MaiGO 场次；单独部署没有钩子，什么都不做。"""
        if self._maigo is None:
            return
        try:
            await self._maigo.session_end()
        except Exception as exc:  # noqa: BLE001 - MaiGO 不在时不影响会话收尾
            logger.warning(f"MaiGO 签入失败：{type(exc).__name__}: {exc}")

    def _wall_now_ms(self) -> int:
        return int(self._wall_now().timestamp() * 1000)

    async def _restart_agent(self) -> None:
        """agent 循环意外退出而角色还在世界里：不经过唤醒，直接再开一个上线会话。"""
        self._agent_task = None
        await self._agent.begin_online_session()
        self._agent_task = asyncio.create_task(self._agent.run())

    async def _stop_agent(self, *, timeout_s: float = AGENT_STOP_TIMEOUT_S) -> None:
        """停掉 agent 主循环：先请求停下，时限内没停就强制取消。"""
        task, self._agent_task = self._agent_task, None
        if task is None:
            return
        self._agent.stop()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout_s)
        except asyncio.TimeoutError:
            logger.warning("agent 主循环没有在时限内停下，强制取消")
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 循环退出异常不影响会话收尾
            logger.warning(f"agent 主循环退出异常：{type(exc).__name__}: {exc}")

    @staticmethod
    def _loop_time_s() -> float:
        return asyncio.get_running_loop().time()
