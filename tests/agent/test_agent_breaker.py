"""熔断接入主循环的集成测试：模型反复调同一个坏工具时熔断摘除，冷却半开恢复，重连清零。

时间用 ManualClock，sleep 用推进假时钟并让出事件循环的替身；lookup 的失败按调用 ID
由替身决定（fail_ids 里的 ID 回失败回复），不受测试推进时机影响，序号是确定性的。
forwarded 计数用来断言熔断后的调用没有真的发出去。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from maicraft.agent.mod_protocol import LOOKUP, reply_of
from maicraft.mod_client import ModUnavailable
from tests.fakes import FakeMod, ManualClock, error_envelope, llm_text, llm_tool_call, tool_result

from .test_agent import Harness, pump, until


def make_harness(tmp_path: Path, fail_ids: set[str]) -> tuple[Harness, list[int], dict[str, bool]]:
    """组装带故障剧本的 Harness：ID 在 fail_ids 里的 lookup 回失败回复，down 为真时全部调用断线。

    开局资料里程序代读的 lookup({}) 不算在内：只认模型发起的 topic=abilities 的查询。
    forwarded 记下这类 lookup 真正转发出去的次数，供"没有发往 mod"的断言。
    """
    flags = {"down": False}
    clock = ManualClock()
    mod = FakeMod(clock=clock)
    forwarded: list[int] = []

    async def call(name: str, arguments: dict[str, Any]) -> Any:
        await asyncio.sleep(0)
        if flags["down"]:
            raise ModUnavailable("与 mod 的连接断了")
        if name == LOOKUP and arguments.get("topic") == "abilities":
            forwarded.append(1)
            if str(arguments.get("id")) in fail_ids:
                return reply_of(tool_result(error_envelope("boom", "工具坏了")))
        return reply_of(await mod.invoke(name, arguments))

    harness = Harness(tmp_path, mod=mod, call=call)
    return harness, forwarded, flags


def assert_refusal(content: str) -> None:
    """断言一段工具回执是熔断拒绝文案：只认关键词，不锁全文，文案措辞改动不牵连测试。"""
    assert "停用" in content
    assert "最近一次失败" in content
    assert "还剩" in content


def step_lookup(call_id: str) -> dict[str, Any]:
    """剧本用：模型查一次能力索引，调用 ID 写进参数里让替身按 ID 决定成败。"""
    return llm_tool_call("lookup", {"topic": "abilities", "id": call_id}, call_id)


async def wait_llm(harness: Harness, count: int) -> None:
    """等模型调用次数到位并让事件循环稳定。"""
    await until(lambda: harness.llm.call_count >= count, tries=20000)
    await pump(30)


async def wake(harness: Harness, before: int) -> None:
    """用一个计时到点事件叫醒 agent，等下一次模型调用发生（startup 轮不适用，它本来就在跑）。"""
    harness.mod.body_event("timer_due", f"计时到点：等到第 {before} 次模型调用")
    await wait_llm(harness, before)


def last_tool_message(llm_calls: list[list[dict[str, Any]]], index: int) -> str:
    """第 index 次模型调用收到的最后一条 tool 角色消息的内容。

    每轮消息会带上此前几轮的工具往返当资料，所以取最后一条才是这次工具调用的回执。
    """
    contents = [str(m.get("content")) for m in llm_calls[index] if m.get("role") == "tool"]
    return contents[-1] if contents else ""


async def test_three_failures_trip_and_fourth_call_is_refused(tmp_path: Path) -> None:
    """连续 3 次失败后熔断：第 4 次调用拿到拒绝文案，没有再转发。"""
    harness, forwarded, _flags = make_harness(tmp_path, {"c1", "c2", "c3"})
    for call_id in ("c1", "c2", "c3", "c4"):
        harness.llm.steps.append(step_lookup(call_id))
    harness.llm.steps.append(llm_text())
    harness.start()
    try:
        await wait_llm(harness, 5)
        # c1、c2、c3 真实转发并失败，紧接着（冷却期内）的 c4 被快速拒绝
        assert len(forwarded) == 3
        assert_refusal(last_tool_message(harness.llm.calls, 4))
    finally:
        await harness.stop()


async def test_success_resets_count_between_failures(tmp_path: Path) -> None:
    """失败之间夹一次成功就清零：五次调用全部真实转发，攒不满阈值不熔断。"""
    harness, forwarded, _flags = make_harness(tmp_path, {"c1", "c2", "c4", "c5"})
    for call_id in ("c1", "c2", "c3", "c4", "c5"):
        harness.llm.steps.append(step_lookup(call_id))
    harness.llm.steps.append(llm_text())
    harness.start()
    try:
        await wait_llm(harness, 6)
        # c3 成功清零，前后各两次失败攒不满阈值：全部转发，没有拒绝
        assert len(forwarded) == 5
        assert "暂不可用" not in last_tool_message(harness.llm.calls, 5)
    finally:
        await harness.stop()


async def test_tripped_breaker_does_not_affect_local_tools(tmp_path: Path) -> None:
    """lookup 熔断后本地工具照常执行：notes 不经过熔断，不拿拒绝文案。"""
    harness, forwarded, _flags = make_harness(tmp_path, {"c1", "c2", "c3"})
    for call_id in ("c1", "c2", "c3"):
        harness.llm.steps.append(step_lookup(call_id))
    harness.start()
    try:
        await wait_llm(harness, 4)
        harness.llm.steps.append(llm_tool_call("notes", {"notebook": "随手记"}, "c-notes"))
        harness.llm.steps.append(llm_text())
        await wake(harness, 5)
        assert "暂不可用" not in last_tool_message(harness.llm.calls, 4)
        assert len(forwarded) == 3
    finally:
        await harness.stop()


async def test_cooldown_refuses_then_expired_probe_success_recovers(tmp_path: Path) -> None:
    """冷却期内继续拒绝；冷却期满放行一次探测，成功后熔断关闭恢复转发。"""
    harness, forwarded, _flags = make_harness(tmp_path, {"c1", "c2", "c3"})
    for call_id in ("c1", "c2", "c3", "c4"):
        harness.llm.steps.append(step_lookup(call_id))
    harness.llm.steps.append(llm_text())
    harness.start()
    try:
        # 三次失败后熔断，冷却期内的 c4 被拒绝
        await wait_llm(harness, 5)
        assert len(forwarded) == 3
        assert_refusal(last_tool_message(harness.llm.calls, 4))
        # 推过 600 秒冷却：放行探测并成功，熔断关闭（全程没有重连，状态不是被清零的）
        harness.llm.steps.append(step_lookup("c5"))
        harness.llm.steps.append(llm_text())
        harness.clock.advance(600)
        await wake(harness, 6)
        assert harness.agent._connected
        assert len(forwarded) == 4
        assert json.loads(last_tool_message(harness.llm.calls, 6)).get("ok") is True
    finally:
        await harness.stop()


async def test_cooldown_expired_failing_probe_retrips(tmp_path: Path) -> None:
    """冷却期满放行的探测仍失败：重回熔断并重新计时，下一次调用继续快速拒绝。"""
    harness, forwarded, _flags = make_harness(tmp_path, {"c1", "c2", "c3", "c5"})
    for call_id in ("c1", "c2", "c3", "c4"):
        harness.llm.steps.append(step_lookup(call_id))
    harness.llm.steps.append(llm_text())
    harness.start()
    try:
        # 冷却期内的 c4 被拒绝
        await wait_llm(harness, 5)
        assert len(forwarded) == 3
        assert_refusal(last_tool_message(harness.llm.calls, 4))
        # 推过冷却期：放行 c5 探测仍失败，重新熔断，c6 继续被拒绝
        harness.llm.steps.append(step_lookup("c5"))
        harness.llm.steps.append(step_lookup("c6"))
        harness.llm.steps.append(llm_text())
        harness.clock.advance(600)
        await wake(harness, 7)
        assert len(forwarded) == 4
        assert_refusal(last_tool_message(harness.llm.calls, 7))
    finally:
        await harness.stop()


async def test_reconnect_success_clears_breaker(tmp_path: Path) -> None:
    """与 mod 重连成功后熔断全部清零：重启过的 mod 工具直接恢复转发。"""
    harness, forwarded, flags = make_harness(tmp_path, {"c1", "c2", "c3"})
    for call_id in ("c1", "c2", "c3"):
        harness.llm.steps.append(step_lookup(call_id))
    harness.start()
    try:
        await wait_llm(harness, 4)
        assert len(forwarded) == 3
        # 断线：后台调用的连接异常让 agent 回到重连；恢复后重连成功点清掉熔断状态
        flags["down"] = True
        await until(lambda: not harness.agent._connected, tries=20000)
        flags["down"] = False
        await until(lambda: harness.agent._connected, tries=20000)
        harness.llm.steps.append(step_lookup("c4"))
        harness.llm.steps.append(llm_text())
        await wake(harness, 5)
        assert len(forwarded) == 4
        assert json.loads(last_tool_message(harness.llm.calls, 5)).get("ok") is True
    finally:
        await harness.stop()
