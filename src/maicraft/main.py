"""命令行入口：解析参数、组装各模块、提供自检与版本信息。"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from contextlib import suppress
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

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
from maicraft.config import ConfigValidationError, MaicraftConfig, load_config
from maicraft.control_client import ControlClient, control_base_url
from maicraft.instance_lock import InstanceAlreadyRunningError, SingleInstanceLock
from maicraft.llm import LLMClient
from maicraft.maigo_adapter import MaigoAdapter, MaigoMemoryService
from maicraft.maigo_client import MaigoClient
from maicraft.mod_client import ModClient, ModUnavailable
from maicraft.storage import LocalStore, open_local_store
from maicraft.supervisor import Supervisor
from maicraft.utils.logger import configure_from_config, get_logger

logger = get_logger("Main")

# Ctrl+C 退出的进程退出码：128 加上 SIGINT 的信号号 2，与常见 Unix 约定一致。
INTERRUPT_EXIT_CODE = 130
# 收到退出信号后等优雅下线的时限：超过就再取消一次，强制退出。
GRACEFUL_EXIT_TIMEOUT_S = 20.0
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
    client = MaigoClient(config.maigo.url, bearer_token=config.maigo.token)
    return MaigoAdapter(config.maigo, client=client, pending_path=Path("data") / "maigo_pending.jsonl")


def build_agent(config: MaicraftConfig, mod: ModClient, store: LocalStore | None, maigo: MaigoAdapter | None) -> Agent:
    """按配置组装常驻主循环；与 mod 的连接由调用方持有，退出时负责关掉。"""
    llm = LLMClient(config.llm, store=store, logs_dir=Path("logs"))
    notes = Notes(Path("data") / "notes")
    recall_sources = [maigo.recall_source()] if maigo is not None else []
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
    )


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


def _run_resident_locked(config: MaicraftConfig) -> int:
    """持有单实例锁后的常驻运行主体。"""

    async def run_and_close() -> None:
        mod = ModClient(config.mod.url, bearer_token=config.mod.bearer_token)
        control = ControlClient(control_base_url(config.mod.url), bearer_token=config.mod.bearer_token)
        store = open_local_store(Path("data") / "maicraft.db")
        maigo = build_maigo(config)
        if maigo is not None:
            await maigo.start()
        agent = build_agent(config, mod, store, maigo)
        supervisor = Supervisor(config, control=control, agent=agent, store=store, maigo=maigo)
        runner = asyncio.create_task(supervisor.run())
        _install_stop_handler(runner)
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

    try:
        asyncio.run(run_and_close())
    except KeyboardInterrupt:
        return INTERRUPT_EXIT_CODE
    return 0


def _install_stop_handler(runner: asyncio.Task[None]) -> None:
    """退出信号（systemd 的 SIGTERM）转成取消主循环任务；Windows 没有事件循环信号机制时退回 signal.signal。"""

    def request_stop() -> None:
        runner.cancel()

    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, request_stop)
    except NotImplementedError:
        signal.signal(signal.SIGTERM, lambda *_args: loop.call_soon_threadsafe(request_stop))
