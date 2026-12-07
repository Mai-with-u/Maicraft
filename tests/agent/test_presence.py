"""在线玩家名单与两档空闲：名单的维护与防抖、玩家进出事件的叫醒规则、Agent 的档位切换。"""

from __future__ import annotations

from maicraft.agent.presence import (
    PresenceTracker,
    online_player_names_of,
    player_name_of,
)
from maicraft.agent.wake_rules import player_joined, player_left

# 名单维护


def test_reset_replaces_names_and_clears_signals():
    tracker = PresenceTracker(debounce=2)
    tracker.reset(["Steve", "Alex"])
    assert tracker.player_names == ("Steve", "Alex")
    assert not tracker.empty_recheck()


def test_joined_reports_empty_to_non_empty_edge():
    tracker = PresenceTracker(debounce=2)
    assert tracker.joined("Steve")
    assert not tracker.joined("Alex")
    assert not tracker.joined("Steve")  # 重复事件不加也不报边沿
    assert tracker.player_names == ("Steve", "Alex")


def test_left_needs_debounce_empty_signals_to_confirm():
    tracker = PresenceTracker(debounce=2)
    tracker.reset(["Steve", "Alex"])
    assert not tracker.left("Steve")  # 名单还剩人：不算信号
    assert not tracker.left("Alex")  # 第一次空信号
    assert tracker.left("Steve")  # 第二次空信号：达到防抖次数
    assert tracker.player_names == ()


def test_empty_recheck_counts_toward_debounce():
    tracker = PresenceTracker(debounce=3)
    tracker.reset([])
    assert not tracker.empty_recheck()
    assert not tracker.empty_recheck()
    assert tracker.empty_recheck()


def test_joined_resets_empty_signals():
    tracker = PresenceTracker(debounce=2)
    tracker.reset([])
    assert not tracker.empty_recheck()
    tracker.joined("Steve")
    tracker.left("Steve")
    # 进服把之前的空信号清了零：这一次退服只算第一次空信号
    assert tracker.player_names == ()


def test_reset_overrides_roster():
    tracker = PresenceTracker(debounce=2)
    tracker.reset(["Steve"])
    tracker.reset(["Alex"])
    assert tracker.player_names == ("Alex",)


# 事件与场景的字段解读


def test_player_name_of_event():
    assert player_name_of({"kind": "player_joined", "player": {"name": "Steve", "uuid": "u1"}}) == "Steve"
    assert player_name_of({"kind": "player_left"}) == ""
    assert player_name_of({"kind": "player_left", "player": "Steve"}) == ""


def test_online_player_names_of_scene():
    data = {"online_players": [{"name": "Steve", "uuid": "u1"}, {"name": "Alex", "uuid": "u2"}]}
    assert online_player_names_of(data) == ["Steve", "Alex"]
    assert online_player_names_of({"online_players": ["Steve"]}) == ["Steve"]
    assert online_player_names_of({"online_players": []}) == []
    assert online_player_names_of({}) == []


# 叫醒规则


def test_player_joined_rule_wakes_with_name():
    decision = player_joined("Steve")
    assert decision.wake
    assert "Steve" in decision.message
    assert decision.message.startswith("[系统]")


def test_player_left_rule_carries_without_waking():
    decision = player_left("Steve")
    assert not decision.wake
    assert "Steve" in decision.message
