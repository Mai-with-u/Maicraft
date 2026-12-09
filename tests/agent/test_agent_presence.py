"""Agent 的在线感知与两档空闲接入：玩家进出事件、启动名单、安静档位切换、可控停止。

生产流程是 Supervisor 唤醒后先调 begin_online_session 再 run，这里的测试都按这个
顺序来。时间用 ManualClock，等待靠让出事件循环推进；假时钟下到点的空闲计时器会
立刻推进到点，所以断言只看档位与叫醒内容，不数轮次。
"""

from __future__ import annotations

from typing import Any

from maicraft.config import MaicraftConfig
from tests.agent.test_agent import Harness, all_user_text, make_config, pump, until
from tests.fakes import ScriptedLLM, llm_text, llm_tool_call


def make_presence_config(**agent_overrides: Any) -> MaicraftConfig:
    """在线感知用的配置：轮询间隔缩到 1 秒，有人在档 10 分钟一轮、连续 2 轮停。"""
    config = make_config(idle_replan_minutes=10, max_empty_turns=2, **agent_overrides)
    config.server_bot.poll_interval_seconds = 1
    return config


def set_scene_players(harness: Harness, names: list[str]) -> None:
    harness.mod.scene_view = {**harness.mod.scene_view, "online_players": [{"name": name} for name in names]}


def clear_scene_players(harness: Harness) -> None:
    harness.mod.scene_view = {key: value for key, value in harness.mod.scene_view.items() if key != "online_players"}


async def wait_event_stream_ready(harness: Harness) -> None:
    """等 GoalWatch 越过首次读取（首次只建游标、旧事件不补发），进入带游标的常规读取，再往事件流里追加。"""

    def goal_watch_reading() -> bool:
        reads = [arguments for name, arguments in harness.mod.calls if name == "events" and "topic" not in arguments]
        return bool(reads) and "stream_id" in reads[-1]

    await until(goal_watch_reading)


# 玩家进出事件


async def test_player_joined_event_wakes_model_and_switches_to_present(tmp_path) -> None:
    harness = Harness(tmp_path, config=make_presence_config())
    await harness.agent.begin_online_session()  # 场景没人：安静档起步
    assert harness.agent.is_quiet
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        harness.mod.body_event("player_joined", "Steve 加入了游戏", fields={"player": {"name": "Steve", "uuid": "u1"}})
        await until(lambda: harness.llm.call_count >= 2)
        assert "[系统] 玩家 Steve 进入了服务器" in all_user_text(harness.llm)
        assert not harness.agent.is_quiet  # 名单从空变非空：立即切回有人在
    finally:
        await harness.stop()


async def test_player_left_event_carries_without_waking(tmp_path) -> None:
    harness = Harness(tmp_path, config=make_presence_config())
    set_scene_players(harness, ["Steve", "Alex"])
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        harness.mod.body_event("player_left", "Alex 离开了游戏", fields={"player": {"name": "Alex", "uuid": "u2"}})
        await pump()
        # 名单还剩人：既不叫醒也不切档
        assert not harness.agent.is_quiet
    finally:
        await harness.stop()


# 启动名单与档位


async def test_begin_online_session_empty_scene_uses_quiet_tier(tmp_path) -> None:
    harness = Harness(tmp_path, config=make_presence_config())
    await harness.agent.begin_online_session()
    assert harness.agent.is_quiet
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 2)  # 首轮 + 安静档空闲叫醒
        # 假时钟下安静档的空闲轮会连续跑到连续空轮上限；叫醒间隔用的是安静档的 60 分钟
        assert "你已经空闲 60 分钟" in all_user_text(harness.llm)
        assert "你已经空闲 10 分钟" not in all_user_text(harness.llm)
    finally:
        await harness.stop()


async def test_begin_online_session_with_players_uses_present_tier(tmp_path) -> None:
    harness = Harness(tmp_path, config=make_presence_config())
    set_scene_players(harness, ["Steve"])
    await harness.agent.begin_online_session()
    assert not harness.agent.is_quiet
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 2)
        assert "你已经空闲 10 分钟" in all_user_text(harness.llm)
        assert "你已经空闲 60 分钟" not in all_user_text(harness.llm)
    finally:
        await harness.stop()


# 名单变化驱动档位切换


async def test_player_left_signals_switch_to_quiet_after_debounce(tmp_path) -> None:
    config = make_presence_config()
    harness = Harness(tmp_path, config=config)
    set_scene_players(harness, ["Steve", "Alex"])
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        # 场景里的名单清掉，免得定时复核把退服的玩家又加回名单
        clear_scene_players(harness)
        harness.mod.body_event("player_left", "Alex 离开了游戏", fields={"player": {"name": "Alex", "uuid": "u2"}})
        await until(lambda: "Alex" not in harness.agent._presence.player_names)
        assert not harness.agent.is_quiet  # 名单还有 Steve：不算空信号
        harness.mod.body_event("player_left", "Steve 离开了游戏", fields={"player": {"name": "Steve", "uuid": "u1"}})
        await until(lambda: not harness.agent._presence.player_names)
        # 连续空信号达到防抖次数（默认 2）：切安静档；切档本身不叫醒模型
        await until(lambda: harness.agent.is_quiet)
    finally:
        await harness.stop()


async def test_presence_recheck_polls_scene_while_present_and_empty(tmp_path) -> None:
    """有人在档而名单为空时，定时复核读场景兜底，空信号攒够防抖次数切安静档。"""
    config = make_presence_config()
    config.server_bot.presence_debounce = 3
    harness = Harness(tmp_path, config=config)
    set_scene_players(harness, ["Steve"])
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        await wait_event_stream_ready(harness)
        clear_scene_players(harness)  # 复核读到的场景是空的
        harness.mod.body_event("player_left", "Steve 离开了游戏", fields={"player": {"name": "Steve", "uuid": "u1"}})
        await until(lambda: not harness.agent._presence.player_names)
        assert not harness.agent.is_quiet  # 事件侧只有一次空信号
        # 定时复核每秒读一次场景，逐次累计空信号到防抖次数
        await until(lambda: harness.agent.is_quiet)
    finally:
        await harness.stop()


async def test_quiet_tier_does_not_poll_scene(tmp_path) -> None:
    """安静档不发额外的场景读取：mod 的空闲计时由事件长轮询刷新。"""
    harness = Harness(tmp_path, config=make_presence_config())
    await harness.agent.begin_online_session()  # 没人：安静档
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 2)  # 首轮 + 安静档空闲轮
        await pump(50)

        def scene_reads() -> int:
            return sum(
                1 for name, arguments in harness.mod.calls if name == "observe" and arguments.get("what") == "scene"
            )

        # 开局资料 + 上线名单，各一次；安静档期间不再增长
        assert scene_reads() == 2
        await pump(50)
        assert scene_reads() == 2
    finally:
        await harness.stop()


# 可控停止


async def test_stop_ends_run(tmp_path) -> None:
    harness = Harness(tmp_path, config=make_presence_config())
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        harness.agent.stop()
        await until(lambda: harness._task.done())
        assert harness._task.exception() is None
    finally:
        if not harness._task.done():
            await harness.stop()


# 主动下线（leave_game）、外部唤醒提示与按需安静兜底


async def test_leave_game_tool_sends_farewell_and_stops_agent(tmp_path) -> None:
    """模型调用 leave_game：顺手发一句公屏道别，标记主动下线并立刻结束本轮和主循环。"""
    harness = Harness(
        tmp_path,
        config=make_presence_config(),
        llm=ScriptedLLM(
            [
                llm_tool_call(
                    "leave_game", {"reason": "玩累了先下线休息", "farewell": "大家拜拜，我先下啦"}, "c-leave"
                ),
                llm_text("不应再调用这步"),
            ]
        ),
    )
    set_scene_players(harness, ["Steve"])
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness._task.done())
        assert harness._task.exception() is None
        assert harness.agent.leave_requested is True
        assert harness.agent.leave_reason == "玩累了先下线休息"
        # 调完 leave_game 立即收尾，不再多发一次模型请求
        assert harness.llm.call_count == 1
        chat_calls = [
            args
            for name, args in harness.mod.calls
            if name == "execute" and args.get("goal", {}).get("ability") == "maicraft:chat"
        ]
        assert len(chat_calls) == 1
        assert chat_calls[0]["goal"]["parameters"]["message"] == "大家拜拜，我先下啦"
    finally:
        if not harness._task.done():
            await harness.stop()


async def test_note_external_wake_injects_qq_context_into_first_turn(tmp_path) -> None:
    """外部唤醒缘由通过 note_external_wake 注入后，首轮对话能直接看到为什么上号。"""
    harness = Harness(tmp_path, config=make_presence_config())
    harness.agent.note_external_wake("群里喊 111 上号一起盖房子", "群友")
    await harness.agent.begin_online_session()
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 1)
        user_text = all_user_text(harness.llm)
        assert "群里喊 111 上号一起盖房子" in user_text
        assert "群友" in user_text
    finally:
        await harness.stop()


async def test_on_demand_quiet_empty_turns_triggers_auto_leave(tmp_path) -> None:
    """按需模式下服务器无人且连续空轮达到上限时，自动标记主动下线并退出主循环。"""
    config = make_presence_config()
    config.server_bot.wake_mode = "on_demand"
    config.server_bot.quiet_max_empty_turns = 2
    harness = Harness(tmp_path, config=config)
    await harness.agent.begin_online_session()  # 场景无人：安静档
    assert harness.agent.is_quiet
    harness.start()
    try:
        await until(lambda: harness._task.done())
        assert harness._task.exception() is None
        assert harness.agent.leave_requested is True
        assert "自动下线" in harness.agent.leave_reason
    finally:
        if not harness._task.done():
            await harness.stop()
