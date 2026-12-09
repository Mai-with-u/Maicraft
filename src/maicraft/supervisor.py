"""生命周期主循环：待命、在线—有人在、在线—没人在三态的切换与上线会话的接续。

启动读 ``/control/status`` 认处境：上个进程留下的会话（SERVER_BOT_ONLINE）直接接管进
在线；真人客户端在玩（CLIENT_ONLINE / HANDING_OVER）就等真人退服再缓冲；离线按作息
算唤醒时刻进待命。到点 ``wake`` 把角色送进世界，把 agent 主循环跑起来，同时按
``poll_interval_seconds`` 盯 mod 的状态：被真人顶掉就停掉 agent 等退服；mod 主动下线
（时段结束、单趟上限、空闲、服务器关闭）不解析原因，用"是否仍在时段内"判断——仍在
时段内立即重新唤醒（整段在线是多趟接起来），出时段回待命睡到下一窗。退出时停掉
agent，角色还在世界里就请求 mod 优雅休眠。时钟、墙钟、随机数与时区加载都从构造
函数注入，测试里用假件。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import random
from collections.abc import Awaitable, Callable
from contextlib import suppress
from enum import Enum
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from maicraft.config import MaicraftConfig
from maicraft.control_client import ControlClient, ControlRejected, ControlUnavailable
from maicraft.guardrail import WakePlan, guardrail_of, wake_moment
from maicraft.maigo_adapter import BranchCommandMessage, MaigoCommandChannel, MaigoSessionHooks
from maicraft.storage import LocalStore
from maicraft.utils.logger import get_logger

logger = get_logger("Supervisor")

# 控制请求失败后的退避间隔（秒）：mod 可能在重启，逐档放慢，最慢一分钟一次。
CONTROL_RETRY_DELAYS_S = (2.0, 5.0, 15.0, 30.0, 60.0)
# 停 agent 主循环的时限：先请求停下，超过就强制取消；响应外部下线指令时给更短宽限以便同步回执
AGENT_STOP_TIMEOUT_S = 10.0
EXTERNAL_SLEEP_STOP_TIMEOUT_S = 2.0

WAKE_REASON_FIRST = "到达作息时段，角色上线"
WAKE_REASON_HANDOVER = "真人退服，角色重新上线"
WAKE_REASON_RESUME = "仍在时段内，接续上线"
LOGOUT_REASON = "agent 进程退出，角色优雅下线"
# 会话结束的下线原因（写进本地库活动记录）
SESSION_END_KICKED = "真人客户端上线，角色被顶下线"
SESSION_END_MOD_OFFLINE = "mod 让角色下线（时段结束或达到单趟上限）"
SESSION_END_VOLUNTARY = "角色主动下线"
SESSION_END_EXTERNAL_SLEEP = "收到外部下线指令"


class LifecycleState(Enum):
    """agent 三态：待命（角色不在世界里）、在线—有人在、在线—没人在。"""

    STANDBY = "standby"
    PRESENT = "present"
    QUIET = "quiet"


class OnlineAgent(Protocol):
    """Supervisor 手里的 agent：能开上线会话、常驻运行、被要求停下、报告当前空闲档位。"""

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


class Supervisor:
    """管角色上下线的生命周期主循环。服务对象从构造函数注入；``run`` 一直运行到被取消。"""

    def __init__(
        self,
        config: MaicraftConfig,
        *,
        control: ControlClient,
        agent: OnlineAgent,
        store: LocalStore | None = None,
        maigo: MaigoSessionHooks | None = None,
        commands: MaigoCommandChannel | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall_now: Callable[[], dt.datetime] | None = None,
        rng: Callable[[], float] | None = None,
        tz_loader: Callable[[str], dt.tzinfo] = ZoneInfo,
    ) -> None:
        """组装生命周期主循环。``wall_now`` 回带时区的现在时刻（算作息用），缺省取 UTC 的系统时刻；
        ``rng`` 回 0~1 的随机数（唤醒偏移用），``tz_loader`` 按时区名加载时区，测试里都可注入。
        ``maigo`` 是联动部署时的 MaiGO 场次钩子（签出/签入），``commands`` 是跨端控制指令通道，
        单独部署时都不给。
        """
        self._control = control
        self._agent = agent
        # MaiGO 场次钩子；联动部署时上线签出、下线签入，失败只记日志
        self._maigo = maigo
        # MaiGO 跨端控制指令通道；on_demand / hybrid 模式下接收外部唤醒与下线指令
        self._commands = commands
        self._wake_mode = config.server_bot.wake_mode
        # 本地 SQLite 存储；打不开时是 None，会话起止这次不落库
        self._local_store = store
        self._sleep = sleep
        self._clock: Callable[[], float] = clock if clock is not None else self._loop_time_s
        self._wall_now: Callable[[], dt.datetime] = (
            wall_now if wall_now is not None else lambda: dt.datetime.now(dt.timezone.utc)
        )
        self._rng: Callable[[], float] = rng if rng is not None else random.random
        self._tz_loader = tz_loader
        self._poll_s = float(config.server_bot.poll_interval_seconds)
        self._handover_wait_s = float(config.server_bot.handover_wait_minutes * 60)
        self._max_offset_s = float(config.server_bot.max_wake_offset_minutes * 60)
        self._online = False
        self._take_over = False
        self._agent_task: asyncio.Task[None] | None = None
        self._command_task: asyncio.Task[None] | None = None
        self._command_lock = asyncio.Lock()
        self._wake_ready_event = asyncio.Event()
        self._external_sleep_event = asyncio.Event()
        self._external_sleep_reason = ""
        self._external_sleep_done: asyncio.Event | None = None
        self._pending_resume_in_on_demand = False
        self._voluntary_standby = False
        self._session_row_id: int | None = None
        self._retry_index = 0
        self._next_wake_reason = WAKE_REASON_FIRST

    @property
    def state(self) -> LifecycleState:
        """当前三态；在线态的两档由 agent 按在线玩家名单定。"""
        if not self._online:
            return LifecycleState.STANDBY
        return LifecycleState.QUIET if self._agent.is_quiet else LifecycleState.PRESENT

    async def run(self) -> None:
        """常驻：被取消时停掉 agent、请求 mod 优雅休眠，然后返回。"""
        if self._commands is not None and self._wake_mode in ("on_demand", "hybrid"):
            self._commands.start_command_listener()
            self._command_task = asyncio.create_task(self._command_loop())
        try:
            await self._lifecycle_loop()
        except asyncio.CancelledError:
            logger.info("收到退出信号，准备下线")
        finally:
            await self._wind_down()

    # ----- 状态流转 -----

    async def _lifecycle_loop(self) -> None:
        await self._startup_dispatch()
        while True:
            if self._take_over:
                # 上个进程留下的会话还在：跳过唤醒，直接进在线
                self._take_over = False
            else:
                await self._wake_until_online()
            await self._online_session()

    async def _startup_dispatch(self) -> None:
        """启动认处境：上个进程留下的会话直接接管（跳过唤醒）；真人在线按唤醒模式处理；离线交给唤醒流程。"""
        status = await self._status_backoff()
        state = _state_of(status)
        logger.info(f"启动：mod 状态 {state}（唤醒模式 {self._wake_mode}）")
        if state == "SERVER_BOT_ONLINE":
            logger.info("上个进程留下的会话还在，直接接管")
            self._take_over = True
            return
        if state in ("CLIENT_ONLINE", "HANDING_OVER"):
            if self._wake_mode == "on_demand":
                logger.info("按需模式启动时真人客户端在线，保持待命直到收到外部上线指令")
                return
            self._next_wake_reason = WAKE_REASON_HANDOVER
            await self._wait_client_offline()

    async def _wake_until_online(self) -> None:
        """把角色送进世界为止：on_demand 待命等外部指令；schedule/hybrid 按作息算唤醒时刻。"""
        if self._wake_mode == "on_demand":
            if self._pending_resume_in_on_demand:
                self._pending_resume_in_on_demand = False
                if await self._try_resume_once_on_demand():
                    return
            logger.info("按需模式待命中，等待外部上线指令")
            await self._wake_ready_event.wait()
            self._wake_ready_event.clear()
            return
        if self._wake_mode == "hybrid" and self._voluntary_standby:
            logger.info("角色已主动下线，混合模式保持待命直到收到外部上线指令")
            await self._wake_ready_event.wait()
            self._wake_ready_event.clear()
            self._voluntary_standby = False
            return
        while True:
            if self._wake_ready_event.is_set():
                self._wake_ready_event.clear()
                return
            status = await self._status_backoff()
            guardrail = guardrail_of(_status_body(status), tz_loader=self._tz_loader)
            now = self._wall_now()
            plan = wake_moment(now, guardrail, max_offset_seconds=self._max_offset_s, rng=self._rng)
            if plan.moment > now:
                delay_s = max(0.0, (plan.moment - now).total_seconds())
                logger.info(
                    f"不在允许时段，睡到 {plan.moment.isoformat(timespec='minutes')} 唤醒（{delay_s / 60:.0f} 分钟后）"
                )
                if self._wake_mode == "hybrid":
                    if await self._sleep_or_wake_ready(delay_s):
                        return
                else:
                    await self._sleep(delay_s)
                continue
            if await self._try_wake(plan):
                return

    async def _sleep_or_wake_ready(self, delay_s: float) -> bool:
        """混合模式待命睡眠：期间若收到外部唤醒指令立即中断睡眠并返回 True。"""
        sleep_task = asyncio.create_task(self._sleep(delay_s))
        wake_task = asyncio.create_task(self._wake_ready_event.wait())
        try:
            await asyncio.wait({sleep_task, wake_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleep_task, wake_task):
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
        if self._wake_ready_event.is_set():
            self._wake_ready_event.clear()
            return True
        return False

    async def _try_resume_once_on_demand(self) -> bool:
        """按需模式下有玩家在场却触发单趟时长上限时，尝试无缝续接一次；被拒则回待命不死循环。"""
        try:
            status = await self._control.status()
        except ControlUnavailable as exc:
            logger.warning(f"按需模式接续前查状态失败，转回待命：{exc}")
            return False
        state = _state_of(status)
        if state == "SERVER_BOT_ONLINE":
            return True
        if state in ("CLIENT_ONLINE", "HANDING_OVER"):
            logger.info("按需模式接续时真人客户端已上线，转回待命")
            return False
        guardrail = guardrail_of(_status_body(status), tz_loader=self._tz_loader)
        now = self._wall_now()
        plan = wake_moment(now, guardrail, max_offset_seconds=0.0, rng=self._rng)
        if plan.moment > now:
            logger.info("按需模式接续时已超出允许时段，转回待命")
            return False
        try:
            await self._control.wake(reason=self._next_wake_reason, duration_seconds=plan.duration_seconds)
            return True
        except (ControlRejected, ControlUnavailable) as exc:
            logger.warning(f"按需模式单趟接续唤醒未通过，转回待命：{exc}")
            return False

    async def _try_wake(self, plan: WakePlan) -> bool:
        """尝试一次唤醒；被拒按状态码分派，需要换个处境再来时返回 False。"""
        try:
            await self._control.wake(reason=self._next_wake_reason, duration_seconds=plan.duration_seconds)
            self._next_wake_reason = WAKE_REASON_RESUME
            return True
        except ControlRejected as rejected:
            if rejected.status_code == 409:
                logger.info("真人客户端在线，等退服后再唤醒")
                self._next_wake_reason = WAKE_REASON_HANDOVER
                await self._wait_client_offline()
                return False
            if rejected.status_code == 403:
                # 防御分支：算好的唤醒时刻不该出时段；重算一遍，隔一个轮询间隔防止空转
                logger.warning(f"唤醒被拒（不在允许时段），重新计算唤醒时刻：{rejected.message}")
                await self._sleep(self._poll_s)
                return False
            logger.warning(f"唤醒被拒（{rejected.code or rejected.status_code}），退避后重试：{rejected.message}")
            await self._sleep(self._retry_delay())
            return False
        except ControlUnavailable as exc:
            logger.warning(f"唤醒请求发不出去（mod 可能在重启），退避后重试：{exc}")
            await self._sleep(self._retry_delay())
            return False

    async def _wait_client_offline(self) -> None:
        """等真人退服：状态回到 OFFLINE 后再等一段缓冲，吸收开播前反复登录测试的情形。"""
        while True:
            status = await self._status_backoff()
            if _state_of(status) == "OFFLINE":
                break
            await self._sleep(self._poll_s)
        logger.info(f"真人已退服，再等 {self._handover_wait_s / 60:.0f} 分钟缓冲")
        await self._sleep(self._handover_wait_s)

    async def _online_session(self) -> None:
        """在线：跑 agent 主循环，同时按间隔盯 mod 的状态；返回时会话已结束、agent 已停。

        状态变 CLIENT_ONLINE / HANDING_OVER 是被真人顶掉：schedule/hybrid 下停 agent 等退服
        缓冲再重新唤醒，on_demand 下停 agent 直接回待命。变 OFFLINE 是 mod 主动下线：on_demand
        下仅当仍有真实玩家在服时尝试接续一次，无人时直接回待命；schedule 下按是否仍在时段内
        决定接续或回待命。角色调用 leave_game 或收到外部 sleep 指令时，立刻优雅下线并回待命。
        """
        self._external_sleep_event.clear()
        self._external_sleep_reason = ""
        self._voluntary_standby = False
        self._online = True
        self._record_session_start()
        await self._agent.begin_online_session()
        await self._begin_maigo_session()
        self._agent_task = asyncio.create_task(self._agent.run())
        logger.info("agent 主循环已启动")
        while True:
            await self._wait_online_tick()
            if self._external_sleep_event.is_set():
                # 收到外部下线指令：停 agent、签入 MaiGO、请求 mod 优雅休眠后通知回执方
                self._external_sleep_event.clear()
                reason = self._external_sleep_reason or SESSION_END_EXTERNAL_SLEEP
                done_event, self._external_sleep_done = self._external_sleep_done, None
                logger.info(f"执行外部下线指令：{reason}")
                await self._stop_agent(timeout_s=EXTERNAL_SLEEP_STOP_TIMEOUT_S)
                self._record_session_end(f"{SESSION_END_EXTERNAL_SLEEP}：{reason}")
                await self._end_maigo_session()
                self._online = False
                self._voluntary_standby = True
                await self._graceful_sleep(reason)
                if done_event is not None:
                    done_event.set()
                return
            if self._agent_task is not None and self._agent_task.done():
                if _agent_leave_requested(self._agent):
                    # 角色主动调用 leave_game（或按需安静兜底）：不重启 agent，直接优雅下线回待命
                    reason = _agent_leave_reason(self._agent) or SESSION_END_VOLUNTARY
                    with suppress(asyncio.CancelledError, Exception):
                        await self._agent_task
                    self._agent_task = None
                    logger.info(f"角色主动下线，结束本次会话：{reason}")
                    self._record_session_end(f"{SESSION_END_VOLUNTARY}：{reason}")
                    await self._end_maigo_session()
                    self._online = False
                    self._voluntary_standby = True
                    await self._graceful_sleep(reason)
                    return
                logger.warning("agent 主循环提前退出，重新启动")
                await self._restart_agent()
                continue
            status = await self._status_or_backoff()
            if status is None:
                continue
            state = _state_of(status)
            if state in ("CLIENT_ONLINE", "HANDING_OVER"):
                logger.info("真人客户端上线接管，停掉 agent")
                await self._stop_agent()
                self._record_session_end(SESSION_END_KICKED)
                await self._end_maigo_session()
                self._online = False
                if self._wake_mode == "on_demand":
                    logger.info("按需模式下被真人顶号，回到待命不自动重连")
                    return
                self._next_wake_reason = WAKE_REASON_HANDOVER
                await self._wait_client_offline()
                return
            if state == "OFFLINE":
                was_quiet = self._agent.is_quiet
                logger.info("mod 让角色下线了，结束这趟会话")
                await self._stop_agent()
                self._record_session_end(SESSION_END_MOD_OFFLINE)
                await self._end_maigo_session()
                self._online = False
                if self._wake_mode == "on_demand":
                    if not was_quiet:
                        logger.info("按需模式下被 mod 下线但仍有玩家在线，尝试接续上线一次")
                        self._pending_resume_in_on_demand = True
                        self._next_wake_reason = WAKE_REASON_RESUME
                    else:
                        logger.info("按需模式下服务器无人，角色下线后回到待命")
                else:
                    self._next_wake_reason = WAKE_REASON_RESUME
                return

    async def _wait_online_tick(self) -> None:
        """在线监督等待一拍：轮询间隔、agent 主动退出、外部下线指令三者谁先到就先响应谁。"""
        sleep_task = asyncio.create_task(self._sleep(self._poll_s))
        ext_sleep_task = asyncio.create_task(self._external_sleep_event.wait())
        waitables: set[asyncio.Task[Any]] = {sleep_task, ext_sleep_task}
        if self._agent_task is not None:
            waitables.add(self._agent_task)
        try:
            await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleep_task, ext_sleep_task):
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    async def _graceful_sleep(self, reason: str) -> None:
        """请求 mod 让角色优雅休眠；失败只记日志，由 mod 空闲计时兜底。"""
        logger.info(f"请求 mod 让角色优雅下线：{reason}")
        try:
            await self._control.sleep(mode="graceful", reason=reason)
        except (ControlUnavailable, ControlRejected) as exc:
            logger.warning(f"优雅下线请求没有成功，角色由 mod 的空闲计时兜底下线：{exc}")

    # ----- 跨端控制指令处理 -----

    async def _command_loop(self) -> None:
        """后台监听 MaiGO 跨端控制指令并逐条执行与回执。"""
        assert self._commands is not None
        while True:
            cmd = await self._commands.next_command()
            try:
                await self._handle_command(cmd)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单条指令异常不杀死监听循环
                logger.warning(f"处理跨端指令 {cmd.command_id}({cmd.action}) 出错：{type(exc).__name__}: {exc}")
                await self._commands.ack_command(
                    cmd.command_id,
                    status="rejected",
                    outcome="error",
                    message=f"处理控制指令时出现内部异常：{type(exc).__name__}",
                )

    async def _handle_command(self, cmd: BranchCommandMessage) -> None:
        assert self._commands is not None
        action = cmd.action.strip().lower()
        if action == "wake":
            await self._handle_wake_command(cmd)
            return
        if action == "sleep":
            await self._handle_sleep_command(cmd)
            return
        await self._commands.ack_command(
            cmd.command_id,
            status="rejected",
            outcome="unsupported_action",
            message=f"不支持的控制动作：{cmd.action}",
        )

    async def _handle_wake_command(self, cmd: BranchCommandMessage) -> None:
        assert self._commands is not None
        async with self._command_lock:
            if self._online or self._wake_ready_event.is_set():
                _notify_agent_external_wake(self._agent, cmd.reason, cmd.requester)
                await self._commands.ack_command(
                    cmd.command_id,
                    status="completed",
                    outcome="already_online",
                    message="角色已经在 Minecraft 服务器里在线，已把消息转告给游戏内的她。",
                )
                return
            try:
                status = await self._control.status()
            except ControlUnavailable as exc:
                logger.warning(f"收到外部唤醒指令但连不上 mod：{exc}")
                await self._commands.ack_command(
                    cmd.command_id,
                    status="rejected",
                    outcome="server_offline",
                    message="现在连不上 Minecraft 服务端控制接口，暂时无法上号。",
                )
                return
            state = _state_of(status)
            if state == "SERVER_BOT_ONLINE":
                _notify_agent_external_wake(self._agent, cmd.reason, cmd.requester)
                self._wake_ready_event.set()
                await self._commands.ack_command(
                    cmd.command_id,
                    status="completed",
                    outcome="already_online",
                    message="角色已经在 Minecraft 服务器里在线，已接管会话并转告。",
                )
                return
            if state in ("CLIENT_ONLINE", "HANDING_OVER"):
                await self._commands.ack_command(
                    cmd.command_id,
                    status="rejected",
                    outcome="client_online",
                    message="真人客户端正在 Minecraft 里在线，服务端角色暂时不能顶号上线。",
                )
                return
            guardrail = guardrail_of(_status_body(status), tz_loader=self._tz_loader)
            now = self._wall_now()
            plan = wake_moment(now, guardrail, max_offset_seconds=0.0, rng=self._rng)
            if plan.moment > now:
                await self._commands.ack_command(
                    cmd.command_id,
                    status="rejected",
                    outcome="outside_allowed_window",
                    message="当前不在 Minecraft 服务端允许自动上线的时段内。",
                )
                return
            wake_reason = f"QQ 自主决定上线：{cmd.reason}" if cmd.reason else "收到外部指令，角色上线"
            try:
                await self._control.wake(reason=wake_reason, duration_seconds=plan.duration_seconds)
            except ControlRejected as rejected:
                outcome, msg = _classify_wake_rejection(rejected)
                logger.info(f"外部唤醒指令被 mod 拒绝（{outcome}）：{msg}")
                await self._commands.ack_command(
                    cmd.command_id,
                    status="rejected",
                    outcome=outcome,
                    message=msg,
                )
                return
            except ControlUnavailable as exc:
                logger.warning(f"外部唤醒请求发送失败：{exc}")
                await self._commands.ack_command(
                    cmd.command_id,
                    status="rejected",
                    outcome="server_offline",
                    message="Minecraft 服务端暂时不可达，这次没能上线。",
                )
                return
            _notify_agent_external_wake(self._agent, cmd.reason, cmd.requester)
            self._wake_ready_event.set()
            logger.info(f"已响应外部唤醒指令（{cmd.command_id}），角色进入 Minecraft 服务器")
            await self._commands.ack_command(
                cmd.command_id,
                status="completed",
                outcome="woken",
                message="已上线进入 Minecraft 服务器。",
            )

    async def _handle_sleep_command(self, cmd: BranchCommandMessage) -> None:
        assert self._commands is not None
        async with self._command_lock:
            if not self._online:
                await self._commands.ack_command(
                    cmd.command_id,
                    status="completed",
                    outcome="already_offline",
                    message="角色本来就没在 Minecraft 服务器里在线。",
                )
                return
            done_event = asyncio.Event()
            self._external_sleep_done = done_event
            self._external_sleep_reason = cmd.reason or SESSION_END_EXTERNAL_SLEEP
            self._external_sleep_event.set()
            try:
                await asyncio.wait_for(done_event.wait(), timeout=AGENT_STOP_TIMEOUT_S + 5.0)
            except asyncio.TimeoutError:
                logger.warning(f"等待外部下线指令 {cmd.command_id} 收尾超时")
                await self._commands.ack_command(
                    cmd.command_id,
                    status="rejected",
                    outcome="sleep_timeout",
                    message="已触发下线但收尾耗时过长，请稍后确认状态。",
                )
                return
            await self._commands.ack_command(
                cmd.command_id,
                status="completed",
                outcome="slept",
                message="已优雅下线离开 Minecraft 服务器并进入待命。",
            )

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

    async def _wind_down(self) -> None:
        """退出收尾：停掉跨端指令监听与 agent；角色还在世界里就请求 mod 优雅休眠。收尾本身不再抛异常。"""
        try:
            cmd_task, self._command_task = self._command_task, None
            if cmd_task is not None:
                cmd_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await cmd_task
            await self._stop_agent()
            if self._online:
                self._record_session_end(LOGOUT_REASON)
                await self._end_maigo_session()
                self._online = False
                await self._graceful_sleep(LOGOUT_REASON)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 收尾失败不影响进程退出
            logger.warning(f"退出收尾出错：{type(exc).__name__}: {exc}")

    # ----- 控制接口 -----

    async def _status_backoff(self) -> dict[str, Any]:
        """读一次控制状态；连不上按退避等待重试（mod 可能在重启），读到为止。"""
        while True:
            try:
                return await self._control.status()
            except ControlUnavailable as exc:
                logger.warning(f"读控制状态失败，退避后重试：{exc}")
                await self._sleep(self._retry_delay())

    async def _status_or_backoff(self) -> dict[str, Any] | None:
        """在线监督里读一次状态；连不上记日志、退避等待并返回 None，保持在线态监督。"""
        try:
            return await self._control.status()
        except ControlUnavailable as exc:
            logger.warning(f"读控制状态失败，保持在线监督并退避重试：{exc}")
            await self._sleep(self._retry_delay())
            return None

    def _retry_delay(self) -> float:
        delay = CONTROL_RETRY_DELAYS_S[min(self._retry_index, len(CONTROL_RETRY_DELAYS_S) - 1)]
        self._retry_index += 1
        return delay

    @staticmethod
    def _loop_time_s() -> float:
        return asyncio.get_running_loop().time()


def _status_body(status: dict[str, Any]) -> dict[str, Any]:
    """取出 /control/status 回复里的状态主体。

    MaiCraftMod 服务端控制接口把 state、guardrail 等字段平铺在顶层；
    如果上游或测试假件把它们包在 data 对象下，也回退读取 data，避免形态失配导致误判离线。
    """
    if "state" in status or "guardrail" in status:
        return status
    data = status.get("data")
    return data if isinstance(data, dict) else status


def _state_of(status: dict[str, Any]) -> str:
    return str(_status_body(status).get("state") or "")


def _agent_leave_requested(agent: OnlineAgent) -> bool:
    return bool(getattr(agent, "leave_requested", False))


def _agent_leave_reason(agent: OnlineAgent) -> str:
    return str(getattr(agent, "leave_reason", "") or "").strip()


def _notify_agent_external_wake(agent: OnlineAgent, reason: str, requester: str) -> None:
    notifier = getattr(agent, "note_external_wake", None)
    if callable(notifier):
        notifier(reason, requester)


def _classify_wake_rejection(rejected: ControlRejected) -> tuple[str, str]:
    """把 mod /control/wake 的拒绝响应归类为跨端回执用的标准结果码与中文说明。"""
    code = (rejected.code or "").strip().lower()
    if rejected.status_code == 409 or code in ("client_online", "handing_over"):
        return "client_online", rejected.message or "真人客户端正在游戏里在线，服务端角色暂时不能顶号。"
    if rejected.status_code == 403 or code == "outside_allowed_window":
        return "outside_allowed_window", rejected.message or "当前不在服务端允许自动上线的时段内。"
    if code == "low_tps":
        return "low_tps", rejected.message or "服务器当前 TPS 偏低，暂不允许自动上线。"
    if code == "disabled":
        return "server_disabled", rejected.message or "服务端暂未开启服务端角色模式。"
    return code or f"http_{rejected.status_code}", rejected.message or "服务端拒绝了本次上线请求。"
