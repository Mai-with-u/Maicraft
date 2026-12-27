"""命令行入口：解析参数、组装各模块、提供自检与版本信息。"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import signal
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

from maigo_client import HttpMaiGOClient

from maicraft.agent.agent import Agent
from maicraft.agent.memory_service import DisabledMemoryService, LocalMemoryService, MemoryService
from maicraft.agent.mod_protocol import (
    EVENTS,
    GOAL,
    OBSERVE,
    McpCall,
    ModReply,
    no_reply,
    reply_of,
)
from maicraft.agent.notes import Notes
from maicraft.agent.skills import SkillCatalog
from maicraft.agent_session import LifecycleState
from maicraft.client_supervisor import ClientSupervisor
from maicraft.config import ConfigValidationError, MaicraftConfig, load_config
from maicraft.control_client import ControlClient, ControlRejected, control_base_url
from maicraft.instance_lock import InstanceAlreadyRunningError, SingleInstanceLock
from maicraft.llm import LLMClient
from maicraft.maigo_adapter import MaigoAdapter, MaigoMemoryService
from maicraft.mod_client import ModClient, ModUnavailable
from maicraft.storage import LocalStore, open_local_store
from maicraft.supervisor import Supervisor
from maicraft.utils.logger import configure_from_config, get_logger

logger = get_logger("Main")

# Ctrl+C 退出的进程退出码：128 加上 SIGINT 的信号号 2，与常见 Unix 约定一致。
INTERRUPT_EXIT_CODE = 130
# 收到退出信号后等优雅下线的时限：超过就再取消一次，强制退出。
GRACEFUL_EXIT_TIMEOUT_S = 20.0
# 一次 MaiGO 请求的总时限（毫秒）：要短于优雅下线的时限，下线时的签入才来得及收尾。
MAIGO_TIMEOUT_MS = 10_000
# 单实例锁：已有实例时最多等这么久（覆盖服务管理器重启时旧实例还没退完的交接窗口），
# 每秒轮询一次；仍拿不到就退出码 0 退出（Restart=on-failure 不会因此无限重启）。
INSTANCE_LOCK_PATH = Path("data") / "maicraft.lock"
INSTANCE_LOCK_WAIT_TIMEOUT_S = 30.0
INSTANCE_LOCK_POLL_INTERVAL_S = 1.0


def build_call(mod: ModClient) -> McpCall:
    """把 ModClient 的工具调用包装成 Agent 用的统一调用。

    事件长轮询在 mod 侧要等 wait_ms 才空手返回，请求超时按它放大，否则会被客户端
    先掐断、再被当成断线去重连。连接不可用是给主循环重试的信号，包装成统一回复。
    """

    async def call(name: str, arguments: dict[str, Any]) -> ModReply:
        timeout_s: float | None = None
        if name == EVENTS:
            wait_ms = arguments.get("wait_ms")
            if isinstance(wait_ms, (int, float)) and not isinstance(wait_ms, bool):
                timeout_s = max(mod.request_timeout_s, wait_ms / 1000 + 10)
        try:
            result = await mod.call_tool(name, arguments, timeout_s=timeout_s)
        except ModUnavailable as exc:
            return no_reply(str(exc))
        return reply_of(result)

    return call


def build_memory(config: MaicraftConfig, store: LocalStore | None, maigo: MaigoAdapter | None) -> MemoryService:
    """按配置给记忆服务：本地实现打底；联动部署时叠一节 MaiGO 背景，库打不开退化成无记忆。"""
    if store is None:
        base: MemoryService = DisabledMemoryService()
    else:
        base = LocalMemoryService(store, max_chars=config.agent.memory_context_max_chars)
    if maigo is None:
        return base
    return MaigoMemoryService(base, maigo.context_source())


def build_maigo(config: MaicraftConfig) -> MaigoAdapter | None:
    """按配置给 MaiGO 联动适配层；未启用时返回 None，零行为。"""
    if not config.maigo.enabled:
        return None
    client = HttpMaiGOClient(
        config.maigo.url,
        token=config.maigo.token,
        timeout_ms=MAIGO_TIMEOUT_MS,
        # 签入也用这个短时限：下线要等它收尾，没发成的留在待发队列里下次再发
        heavy_write_timeout_ms=MAIGO_TIMEOUT_MS,
        # 系统配了代理时照样走代理，与连接 mod 的方式一致
        trust_env=True,
    )
    return MaigoAdapter(config.maigo, client=client, pending_path=Path("data") / "maigo_pending.jsonl")


def build_agent(config: MaicraftConfig, mod: ModClient, store: LocalStore | None, maigo: MaigoAdapter | None) -> Agent:
    """按配置组装常驻主循环；与 mod 的连接由调用方持有，退出时负责关掉。"""
    llm = LLMClient(config.llm, store=store, logs_dir=Path("logs"))
    notes = Notes(Path("data") / "notes")
    recall_sources = [maigo.recall_source()] if maigo is not None else []
    wall_now_ms = maigo.wall_now_ms if maigo is not None else (lambda: int(time.time() * 1000))
    return Agent(
        config,
        llm=llm,
        call=build_call(mod),
        mod=mod,
        memory=build_memory(config, store, maigo),
        notes=notes,
        store=store,
        maigo=maigo,
        extra_recall_sources=recall_sources,
        wall_now_ms=wall_now_ms,
    )


def build_supervisor(
    config: MaicraftConfig,
    mod: ModClient,
    control: ControlClient,
    agent: Agent,
    store: LocalStore | None,
    maigo: MaigoAdapter | None,
) -> Supervisor | ClientSupervisor:
    """按 ``[mod].mode`` 选生命周期主循环：服务端角色按作息上下线，客户端角色跟着真人进出世界。"""
    if config.mod.mode == "client":
        # 客户端由真人开关，不听跨端的上线、下线指令
        return ClientSupervisor(call=build_call(mod), agent=agent, store=store, maigo=maigo)
    return Supervisor(config, control=control, agent=agent, store=store, maigo=maigo, commands=maigo)


async def check_mod(mod: ModClient) -> str:
    """连一次 mod，汇总握手信息与角色、目标、技能的概况。连不上时抛 ModUnavailable。"""
    await mod.connect()
    server = mod.describe_server()
    lines = [
        f"服务端：{server.get('name') or '?'} {server.get('version') or '?'}"
        f"（协议 {server.get('protocol_version') or '?'}）",
        self_line(reply_of(await mod.call_tool(OBSERVE, {"what": "self"}))),
        goals_line(reply_of(await mod.call_tool(GOAL, {"operation": "list"}))),
    ]
    skills = SkillCatalog(mod)
    await skills.refresh()
    lines.append(f"技能 {len(skills.all())} 项")
    return "\n".join(lines)


def self_line(reply: ModReply) -> str:
    """把 observe(what=self) 的回复写成一行摘要。"""
    if not reply.ok:
        return f"读不到自己：{reply.error_message}"
    position = reply.data.get("position") if isinstance(reply.data.get("position"), dict) else {}
    pos = f"({position.get('x')}, {position.get('y')}, {position.get('z')})" if "x" in position else "未知"
    goal = reply.data.get("goal") if isinstance(reply.data.get("goal"), dict) else {}
    return (
        f"角色 {reply.data.get('name') or '?'}：位置 {pos}，"
        f"生命 {reply.data.get('health') or '?'}，饱食度 {reply.data.get('food') or '?'}，"
        f"正在 {goal.get('doing') or '未知'}"
    )


def goals_line(reply: ModReply) -> str:
    """把 goal(operation=list) 的回复写成一行条数。"""
    if not reply.ok:
        return f"读不到目标：{reply.error_message}"
    goals = reply.data.get("goals") if isinstance(reply.data.get("goals"), list) else []
    return f"目标 {len(goals)} 条"


def print_version() -> None:
    """打印包版本号；包元数据读不到时打印 unknown。"""
    try:
        print(package_version("maicraft"))
    except PackageNotFoundError:
        print("unknown")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="maicraft", description="基于 MaiCraftMod 的常驻 Minecraft agent")
    parser.add_argument("--config", help="配置文件路径，默认用运行目录下的 config.toml")
    parser.add_argument("--check", action="store_true", help="连一次 mod 打印握手与状态后退出")
    parser.add_argument("--version", action="store_true", help="打印版本号")
    args = parser.parse_args(argv)

    if args.version:
        print_version()
        return 0

    try:
        config = load_config(args.config)
    except ConfigValidationError as exc:
        # 配置无法使用（缺模板、校验不通过）：把中文说明打到标准错误，非零退出
        print(str(exc), file=sys.stderr)
        return 1
    configure_from_config(config.logging.model_dump())

    if args.check:
        return run_check(config)
    return run_resident(config)


def run_check(config: MaicraftConfig) -> int:
    """连一次 mod 打印概况后退出；连不上时把原因写进标准错误。"""

    async def check_once() -> str:
        mod = ModClient(config.mod.url, bearer_token=config.mod.bearer_token)
        try:
            return await check_mod(mod)
        finally:
            await mod.close()

    try:
        print(asyncio.run(check_once()))
    except ModUnavailable as exc:
        print(f"连不上 MaiCraftMod：{exc}", file=sys.stderr)
        return 1
    return 0


def run_resident(config: MaicraftConfig) -> int:
    """常驻运行：生命周期主循环管上线与下线；Ctrl+C 与 SIGTERM 先优雅下线再退出。

    组装之前先拿单实例锁：已有实例时最多等 ``INSTANCE_LOCK_WAIT_TIMEOUT_S`` 秒，
    仍拿不到就按退出码 0 退出。退出路径统一释放锁。
    """
    lock = SingleInstanceLock(INSTANCE_LOCK_PATH)
    try:
        lock.acquire(wait_timeout_s=INSTANCE_LOCK_WAIT_TIMEOUT_S, poll_interval_s=INSTANCE_LOCK_POLL_INTERVAL_S)
    except InstanceAlreadyRunningError as exc:
        logger.warning(f"已有实例在运行，本进程不启动：{exc}")
        return 0
    try:
        return _run_resident_locked(config)
    finally:
        lock.release()


def write_shutdown_log(logs_dir: Path, *, reason: str, state: str, duration_ms: int, wall_now: dt.datetime) -> None:
    """收尾路径写停机日志：``logs/shutdown/<YYYYMMDD>.log`` 一天一个文件，追加一行 JSON。

    写失败（目录建不出、磁盘满等）只记告警，不影响退出。
    """
    record = {
        "timestamp_ms": int(wall_now.timestamp() * 1000),
        "reason": reason,
        "state": state,
        "duration_ms": duration_ms,
    }
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        path = logs_dir / f"{wall_now.strftime('%Y%m%d')}.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning(f"停机日志写入失败：{exc}")


def _run_resident_locked(config: MaicraftConfig, *, wall_now: Callable[[], dt.datetime] | None = None) -> int:
    """持有单实例锁后的常驻运行主体。``wall_now`` 回带时区的现在时刻（停机日志用），测试里注入。"""
    now = wall_now if wall_now is not None else (lambda: dt.datetime.now().astimezone())
    supervisor: Supervisor | ClientSupervisor | None = None
    shutdown_reason = "其他"
    shutdown_started_ms = int(now().timestamp() * 1000)

    def mark_stop(reason: str) -> None:
        """记下收尾触发原因与触发时刻（收尾耗时从触发时刻起算）。"""
        nonlocal shutdown_reason, shutdown_started_ms
        shutdown_reason = reason
        shutdown_started_ms = int(now().timestamp() * 1000)

    async def run_and_close() -> None:
        nonlocal supervisor
        mod = ModClient(config.mod.url, bearer_token=config.mod.bearer_token)
        control = ControlClient(control_base_url(config.mod.url), bearer_token=config.mod.bearer_token)
        store = open_local_store(Path("data") / "maicraft.db")
        maigo = build_maigo(config)
        if maigo is not None:
            await maigo.start()
        agent = build_agent(config, mod, store, maigo)
        supervisor = build_supervisor(config, mod, control, agent, store, maigo)
        runner = asyncio.create_task(supervisor.run())
        _install_stop_handler(runner, lambda: mark_stop("SIGTERM"))
        try:
            try:
                await runner
            except asyncio.CancelledError:
                # 退出信号打断了主循环：限时等它收尾（停 agent、请求 mod 优雅休眠），超时再取消强制退出
                try:
                    await asyncio.wait_for(asyncio.shield(runner), GRACEFUL_EXIT_TIMEOUT_S)
                except asyncio.TimeoutError:
                    logger.warning("优雅下线没有在时限内完成，强制退出")
                    runner.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await runner
        finally:
            await mod.close()
            await control.close()
            if maigo is not None:
                await maigo.close()

    exit_code = 0
    try:
        asyncio.run(run_and_close())
    except KeyboardInterrupt:
        mark_stop("SIGINT")
        exit_code = INTERRUPT_EXIT_CODE
    except ControlRejected as exc:
        if exc.status_code != 404:
            raise
        # 控制接口整个不存在：连到的是游戏客户端的端点，服务端模式在它上面跑不了
        mark_stop("配置错误")
        print(
            f"{config.mod.url} 没有服务端控制接口，多半是游戏客户端的端点。"
            '要操作本机客户端里的角色，把 config.toml 的 [mod].mode 改成 "client"；'
            "要操作服务端角色，把 [mod].url 改成服务端的端点（端口默认 8767）。",
            file=sys.stderr,
        )
        exit_code = 1
    finally:
        # 退出路径统一写停机日志；supervisor 还没组装出来时按待命态记
        write_shutdown_log(
            Path("logs") / "shutdown",
            reason=shutdown_reason,
            state=supervisor.state.value if supervisor is not None else LifecycleState.STANDBY.value,
            duration_ms=int(now().timestamp() * 1000) - shutdown_started_ms,
            wall_now=now(),
        )
    return exit_code


def _install_stop_handler(runner: asyncio.Task[None], on_stop: Callable[[], None]) -> None:
    """退出信号（systemd 的 SIGTERM）转成取消主循环任务；Windows 没有事件循环信号机制时退回 signal.signal。"""

    def request_stop() -> None:
        on_stop()
        runner.cancel()

    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, request_stop)
    except NotImplementedError:
        signal.signal(signal.SIGTERM, lambda *_args: loop.call_soon_threadsafe(request_stop))
