"""Agent 在直播客户端模式下的行为：没有主动下线、没人时不放慢、重进世界立刻跑一轮。"""

from __future__ import annotations

from typing import Any

from maicraft.config import MaicraftConfig
from tests.agent.test_agent import Harness, make_config, until
from tests.fakes import ScriptedLLM


class ToolRecordingLLM(ScriptedLLM):
    """额外记下每次收到的工具定义的假模型。"""

    def __init__(self) -> None:
        super().__init__()
        self.tool_names: list[list[str]] = []

    async def chat_messages(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        self.tool_names.append([tool["function"]["name"] for tool in tools or []])
        return await super().chat_messages(messages, tools, **kwargs)


def make_client_config() -> MaicraftConfig:
    config = make_config()
    config.mod.mode = "client"
    return config


async def test_leave_game_not_offered_and_prompt_explains_client(tmp_path) -> None:
    llm = ToolRecordingLLM()
    harness = Harness(tmp_path, config=make_client_config(), llm=llm)
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: llm.call_count >= 1)
        messages, names = llm.calls[0], llm.tool_names[0]
        assert "leave_game" not in names
        assert "observe" in names and "notes" in names
        assert "真人打开的游戏客户端" in messages[0]["content"]
    finally:
        await harness.stop()


async def test_empty_server_keeps_present_tier(tmp_path) -> None:
    """服务器里没有别的玩家：客户端模式仍按 [agent] 的空闲间隔，不进安静档。"""
    harness = Harness(tmp_path, config=make_client_config())
    await harness.agent.begin_online_session()
    assert not harness.agent.is_quiet


async def test_reentering_world_runs_a_fresh_first_turn(tmp_path) -> None:
    """连接没断过的情况下再开一次会话：重读开局资料并立刻跑第一轮，不等空闲叫醒。"""
    harness = Harness(tmp_path, config=make_client_config())
    await harness.agent.begin_online_session()
    harness.start()
    await until(lambda: harness.llm.call_count == 1)
    await harness.stop()

    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count == 2)
    finally:
        await harness.stop()
