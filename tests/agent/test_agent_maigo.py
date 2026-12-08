"""agent 与 MaiGO 上报钩子的接缝：聊天、玩家进出、目标完成与存档认出顺带上报。

enabled=false（不注入钩子）时这些落库点照旧走本地库，没有任何 MaiGO 动作。
"""

from __future__ import annotations

from pathlib import Path

from maicraft.storage import open_local_store
from tests.fakes import FakeMaigoReporter, ScriptedLLM, llm_text, llm_tool_call

from .test_agent import Harness, chat_message, pump, until


async def test_incoming_public_chat_reports_peer_speech(tmp_path: Path) -> None:
    reporter = FakeMaigoReporter()
    harness = Harness(tmp_path, store=open_local_store(tmp_path / "maicraft.db"), maigo=reporter)
    harness.start()
    try:
        # 事件流的首次读取当建流，不产生消息：先等第一轮跑完、建流任务空转一圈
        await until(lambda: harness.llm.call_count >= 1)
        await pump()
        chat_message(harness.mod, "Steve", "Mai 过来一下")
        await until(lambda: reporter.speeches != [])
        assert reporter.speeches == [("in", "Steve", "", "Mai 过来一下", False)]
    finally:
        await harness.stop()


async def test_incoming_private_chat_reports_private_visibility(tmp_path: Path) -> None:
    reporter = FakeMaigoReporter()
    harness = Harness(tmp_path, store=open_local_store(tmp_path / "maicraft.db"), maigo=reporter)
    harness.start()
    try:
        # 事件流的首次读取当建流，不产生消息：先等第一轮跑完、建流任务空转一圈
        await until(lambda: harness.llm.call_count >= 1)
        await pump()
        chat_message(harness.mod, "Steve", "悄悄话", private=True)
        await until(lambda: reporter.speeches != [])
        assert reporter.speeches == [("in", "Steve", "", "悄悄话", True)]
    finally:
        await harness.stop()


async def test_outgoing_chat_reports_self_speech(tmp_path: Path) -> None:
    reporter = FakeMaigoReporter()
    harness = Harness(
        tmp_path,
        llm=ScriptedLLM(
            [
                llm_tool_call("execute", {"goal": {"ability": "chat", "parameters": {"message": "我来了"}}}, "c1"),
                llm_text("说完了。"),
            ]
        ),
        store=open_local_store(tmp_path / "maicraft.db"),
        maigo=reporter,
    )
    harness.start()
    try:
        await until(lambda: len(harness.llm.calls) >= 2)
        await until(lambda: reporter.speeches != [])
        assert reporter.speeches == [("out", "", "", "我来了", False)]
    finally:
        await harness.stop()


async def test_player_join_and_left_report_interaction(tmp_path: Path) -> None:
    reporter = FakeMaigoReporter()
    harness = Harness(tmp_path, store=open_local_store(tmp_path / "maicraft.db"), maigo=reporter)
    harness.start()
    try:
        # 事件流的首次读取当建流，不产生事件：先等第一轮跑完、建流任务空转一圈
        await until(lambda: harness.llm.call_count >= 1)
        await pump()
        harness.mod.body_event("player_joined", "Steve 进入了服务器", {"player": {"name": "Steve", "uuid": "u-1"}})
        await until(lambda: reporter.joined != [])
        harness.mod.body_event("player_left", "Steve 离开了服务器", {"player": {"name": "Steve", "uuid": "u-1"}})
        await until(lambda: reporter.left != [])
        assert reporter.joined == [("Steve", "u-1")]
        assert reporter.left == [("Steve", "u-1")]
    finally:
        await harness.stop()


async def test_goal_finish_reports_milestone_with_save_id(tmp_path: Path) -> None:
    reporter = FakeMaigoReporter()
    harness = Harness(
        tmp_path,
        llm=ScriptedLLM(
            [
                llm_tool_call("execute", {"goal": {"ability": "mine", "purpose": "挖原木"}}, "c1"),
                llm_text("知道了。"),
            ]
        ),
        store=open_local_store(tmp_path / "maicraft.db"),
        maigo=reporter,
    )
    harness.start()
    try:
        await until(lambda: len(harness.llm.calls) >= 2)
        harness.mod.enter_world("world-1")
        await until(lambda: reporter.save_ids == ["world-1"])
        harness.mod.finish(1, summary="砍了 5 块原木")
        await until(lambda: reporter.milestones != [])
        ((summary, save_id),) = reporter.milestones
        assert "砍了 5 块原木" in summary
        assert save_id == "world-1"
    finally:
        await harness.stop()


async def test_without_maigo_nothing_is_reported(tmp_path: Path) -> None:
    harness = Harness(
        tmp_path,
        llm=ScriptedLLM(
            [
                llm_tool_call("execute", {"goal": {"ability": "chat", "parameters": {"message": "我来了"}}}, "c1"),
                llm_text("说完了。"),
            ]
        ),
        store=open_local_store(tmp_path / "maicraft.db"),
    )
    harness.start()
    try:
        await until(lambda: len(harness.llm.calls) >= 2)
        # 未启用联动：agent 手里没有钩子，聊天照常落本地库
        assert harness.agent._maigo is None
        assert harness.store_rows("activity_chat") != []
    finally:
        await harness.stop()
