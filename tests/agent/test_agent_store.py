"""agent 主循环的落库时机：聊天、玩家进出、目标起止、模型用量都写进本地库。

复用主循环测试的组装：本地库用真实 SQLite（临时目录），其余用假件。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from maicraft.storage import open_local_store
from tests.agent.test_agent import Harness, pump, until
from tests.agent.test_agent_presence import wait_event_stream_ready
from tests.fakes import ScriptedLLM, llm_tool_call


def response_with_usage() -> dict[str, Any]:
    """带用量字段的模型回复剧本。"""
    return {
        "success": True,
        "content": None,
        "finish_reason": "stop",
        "model": "test-model",
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


def make_harness(tmp_path: Path, script: Any = None) -> Harness:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    return Harness(tmp_path, store=store, llm=ScriptedLLM(script))


async def test_incoming_chat_is_recorded(tmp_path: Path) -> None:
    harness = make_harness(tmp_path)
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        harness.mod.body_event(
            "player",
            "在吗",
            fields={"cursor": 1, "kind": "player", "sender": "Steve", "sender_id": "uuid-1", "text": "在吗"},
        )
        await until(lambda: len(harness.llm.calls) >= 1)
        await until(
            lambda: [
                row for row in harness.store_rows("activity_chat") if row["direction"] == "in" and row["text"] == "在吗"
            ]
        )
        row = [
            row for row in harness.store_rows("activity_chat") if row["direction"] == "in" and row["text"] == "在吗"
        ][0]
        assert row["sender_name"] == "Steve"
        assert row["sender_id"] == "uuid-1"
        assert row["private"] == 0
    finally:
        await harness.stop()


async def test_player_joined_updates_roster(tmp_path: Path) -> None:
    harness = make_harness(tmp_path)
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        harness.mod.body_event(
            "player_joined",
            "Steve 进入了游戏",
            fields={"player": {"name": "Steve", "uuid": "uuid-1"}},
        )
        await until(lambda: len(harness.store_rows("players")) == 1)
        row = harness.store_rows("players")[0]
        assert row["uuid"] == "uuid-1"
        assert row["name"] == "Steve"
    finally:
        await harness.stop()


async def test_executed_goal_start_and_finish_recorded(tmp_path: Path) -> None:
    harness = make_harness(
        tmp_path,
        script=[llm_tool_call("execute", {"goal": {"ability": "maicraft:gather", "purpose": "砍木头"}}, "call-1")],
    )
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await until(lambda: len(harness.store_rows("activity_goals")) == 1)
        row = harness.store_rows("activity_goals")[0]
        assert row["ability"] == "maicraft:gather"
        assert row["purpose"] == "砍木头"
        assert row["ended_at_ms"] is None
        # 目标结束：补上结果列
        harness.mod.finish(next(iter(harness.mod.goals)), status="done", summary="砍了 5 块原木")
        await until(lambda: harness.store_rows("activity_goals")[0]["ended_at_ms"] is not None)
        row = harness.store_rows("activity_goals")[0]
        assert row["result_status"] == "done"
        assert row["result_summary"] == "砍了 5 块原木"
    finally:
        await harness.stop()


async def test_outgoing_chat_recorded(tmp_path: Path) -> None:
    harness = make_harness(
        tmp_path,
        script=[llm_tool_call("execute", {"goal": {"ability": "chat", "parameters": {"message": "你好呀"}}}, "call-2")],
    )
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: len(harness.llm.calls) >= 1)
        await until(
            lambda: [
                row
                for row in harness.store_rows("activity_chat")
                if row["direction"] == "out" and row["text"] == "你好呀"
            ]
        )
    finally:
        await harness.stop()


async def test_model_usage_recorded(tmp_path: Path) -> None:
    """一次成功的模型调用由引擎的观测出库写两行：用量账（activity_usage）与
    调用明细（activity_llm_calls）；落账键用模型注册名。"""
    from maicraft.llm import LLMClient
    from maicraft.llm.payload import Response, Usage
    from tests.fakes import FakeProviderClient, make_llm_config

    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    provider = FakeProviderClient(
        [
            Response(
                success=True,
                content=None,
                usage=Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
                finish_reason="stop",
            )
        ]
    )
    llm = LLMClient(
        make_llm_config(),
        store=store,
        logs_dir=tmp_path / "logs",
        client_factory=lambda cfg: provider,
    )
    harness = Harness(tmp_path, store=store, llm=llm)
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: len(provider.requests) >= 1)
        await until(lambda: len(harness.store_rows("activity_usage")) == 1)
        row = harness.store_rows("activity_usage")[0]
        assert row["model"] == "test-model"
        assert row["prompt_tokens"] == 100
        assert row["total_tokens"] == 120
        calls = harness.store_rows("activity_llm_calls")
        assert len(calls) == 1
        assert calls[0]["model_name"] == "test-model"
        assert calls[0]["success"] == 1
        assert calls[0]["profile_name"] == "agent"
    finally:
        await harness.stop()


async def test_agent_runs_without_store(tmp_path: Path) -> None:
    """降级路径：本地库打不开（store 为 None）时 agent 照常跑，只是不落库。"""
    harness = Harness(tmp_path, store=None)
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        harness.mod.body_event("player_joined", "Steve 进入了游戏", fields={"player": {"name": "Steve"}})
        await pump(200)
        # 跑过事件处理且没有抛异常即降级成立
        assert harness.agent._presence.player_names == ("Steve",)  # noqa: SLF001 - 降级行为要看内部名单
    finally:
        await harness.stop()


async def test_agent_survives_store_write_failure(tmp_path: Path) -> None:
    """本地库坏了（写入抛 sqlite 错误）时 agent 照常跑一轮。"""
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    harness = Harness(tmp_path, store=store)
    store.close()  # 关掉连接让每次写入都失败
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        harness.mod.body_event("player_joined", "Steve 进入了游戏", fields={"player": {"name": "Steve"}})
        await pump(200)
        assert harness.agent._presence.player_names == ("Steve",)  # noqa: SLF001
    finally:
        await harness.stop()
