"""execute 表达类能力独立计数的集成测试：说话失败熔断不冻结走路，反之亦然。

execute 是一个工具，里面 goal.ability 才区分行为；熔断记账键按能力分开（chat、body_language
单独记），拒绝文案里的工具名仍写 execute。时间用 ManualClock，剧本与断言方式同 test_agent_breaker。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from maicraft.agent.mod_protocol import EXECUTE, reply_of
from tests.fakes import FakeMod, ManualClock, error_envelope, llm_text, llm_tool_call, tool_result

from .test_agent import Harness
from .test_agent_breaker import last_tool_message, wait_llm


def make_harness(tmp_path: Path, fail_ability: str) -> tuple[Harness, dict[str, int]]:
    """组装带故障剧本的 Harness：goal.ability 为 fail_ability 的 execute 回失败回复。

    forwarded 按能力记 execute 真正转发出去的次数，供"另一能力仍放行到 mod"的断言。
    """
    clock = ManualClock()
    mod = FakeMod(clock=clock)
    forwarded: dict[str, int] = {"chat": 0, "travel": 0}

    async def call(name: str, arguments: dict[str, Any]) -> Any:
        await asyncio.sleep(0)
        if name == EXECUTE:
            goal = arguments.get("goal")
            ability = str(goal.get("ability") or "").rsplit(":", 1)[-1] if isinstance(goal, dict) else ""
            if ability in forwarded:
                forwarded[ability] += 1
                if ability == fail_ability:
                    return reply_of(tool_result(error_envelope("boom", "工具坏了")))
        return reply_of(await mod.invoke(name, arguments))

    harness = Harness(tmp_path, mod=mod, call=call)
    return harness, forwarded


def step_execute(ability: str, message: str, call_id: str) -> dict[str, Any]:
    """剧本用：模型下达一次 execute，能力为 ability，消息只在 chat 时需要。"""
    return llm_tool_call(EXECUTE, {"goal": {"ability": ability, "parameters": {"message": message}}}, call_id)


async def test_chat_failures_do_not_freeze_travel(tmp_path: Path) -> None:
    """说话连续失败达到阈值熔断 execute:chat：说话被快速拒绝，走路仍正常放行到 mod。"""
    harness, forwarded = make_harness(tmp_path, "chat")
    for call_id in ("c1", "c2", "c3", "c4"):
        harness.llm.steps.append(step_execute("chat", "大家好", call_id))
    harness.llm.steps.append(step_execute("travel", "走到 x=10", "c5"))
    harness.llm.steps.append(llm_text())
    harness.start()
    try:
        await wait_llm(harness, 6)
        # 前三次说话真实转发并失败熔断，第四次说话被快速拒绝；走路不受影响，真实转发成功
        assert forwarded == {"chat": 3, "travel": 1}
        refusal = last_tool_message(harness.llm.calls, 4)
        assert "execute" in refusal
        assert "停用" in refusal
        travel_reply = last_tool_message(harness.llm.calls, 5)
        assert '"ok": true' in travel_reply.replace(" ", "") or '"ok":true' in travel_reply
    finally:
        await harness.stop()


async def test_travel_failures_do_not_freeze_chat(tmp_path: Path) -> None:
    """走路连续失败达到阈值熔断 execute：走路被快速拒绝，说话仍正常放行到 mod。"""
    harness, forwarded = make_harness(tmp_path, "travel")
    for call_id in ("c1", "c2", "c3", "c4"):
        harness.llm.steps.append(step_execute("travel", "走到 x=10", call_id))
    harness.llm.steps.append(step_execute("chat", "大家好", "c5"))
    harness.llm.steps.append(llm_text())
    harness.start()
    try:
        await wait_llm(harness, 6)
        # 前三次走路真实转发并失败熔断，第四次走路被快速拒绝；说话不受影响，真实转发成功
        assert forwarded == {"travel": 3, "chat": 1}
        refusal = last_tool_message(harness.llm.calls, 4)
        assert "execute" in refusal
        assert "停用" in refusal
        chat_reply = last_tool_message(harness.llm.calls, 5)
        assert '"ok": true' in chat_reply.replace(" ", "") or '"ok":true' in chat_reply
    finally:
        await harness.stop()
