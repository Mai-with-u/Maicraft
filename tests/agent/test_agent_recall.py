"""recall 在主循环里的表现：合并进模型工具列表、拦截在本地执行、库不可用时照常跑轮。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import mcp_types

from maicraft.storage import open_local_store
from tests.fakes import ScriptedLLM, llm_text, llm_tool_call

from .test_agent import Harness, all_text, until


def _recall_then_stop(query: str) -> list[Any]:
    """模型先调一次 recall，再正常说话结束。"""
    return [
        llm_tool_call("recall", {"query": query}, "call-recall"),
        llm_text("查完了。"),
    ]


async def test_recall_in_model_tool_list_alongside_mod_tools(tmp_path: Path) -> None:
    harness = Harness(tmp_path, store=open_local_store(tmp_path / "maicraft.db"))
    # 假 mod 的工具清单里多一个它自己的工具：合并不挤掉它，也不少本地四个
    harness.endpoint.tools.append(
        mcp_types.Tool(name="mod_extra_tool", description="mod 的另一个工具", input_schema={"type": "object"})
    )
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        names = [item["function"]["name"] for item in harness.agent._tools]
        # mod 清单里不在模型工具面上的名字不混进来；本地四个齐全，recall 只有一个
        assert "mod_extra_tool" not in names
        for mod_name in ("observe", "lookup", "execute", "goal"):
            assert mod_name in names
        for local_name in ("notes", "read_skill", "retrieve", "recall"):
            assert local_name in names
        assert names.count("recall") == 1
    finally:
        await harness.stop()


async def test_recall_call_executes_locally_and_never_reaches_mod(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_chat("in", "Steve", "uuid-steve", "我在攒钻石", False, 1_700_000_000_000)
    harness = Harness(tmp_path, store=store, llm=ScriptedLLM(_recall_then_stop("钻石")))
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 2)
        # 没有转发给 mod：mod 收到的调用里没有 recall
        assert all(name != "recall" for name, _arguments in harness.mod.calls)
        # 工具消息带着查询结果回到了模型
        tool_messages = [m for m in harness.llm.calls[1] if m.get("role") == "tool"]
        assert any("攒钻石" in str(m.get("content")) for m in tool_messages)
    finally:
        await harness.stop()


async def test_recall_without_store_degrades_and_turn_continues(tmp_path: Path) -> None:
    harness = Harness(tmp_path, store=None, llm=ScriptedLLM(_recall_then_stop("钻石")))
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 2)
        tool_messages = [m for m in harness.llm.calls[1] if m.get("role") == "tool"]
        assert any("记忆查询暂不可用" in str(m.get("content")) for m in tool_messages)
        # 降级不打断这一轮：降级说明之后模型照常收到消息并结束了这一轮
        assert len(harness.llm.calls) == 2
        assert "记忆查询暂不可用" not in all_text(harness.llm.calls[0])
    finally:
        await harness.stop()
