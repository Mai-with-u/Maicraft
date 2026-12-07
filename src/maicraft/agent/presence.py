"""在线玩家名单：现在服务器里有哪些别的玩家。

初始名单来自上线后的一次 ``observe(what=scene)``（重启后事件不补发，全量读是唯一
初始来源）；此后按 ``player_joined`` / ``player_left`` 事件维护。"有人在 / 没人在"
按名单空不空判定：变有人在立即认定；变没人在要连续 ``debounce`` 次"名单为空"的
信号（退服事件或定时复核）才认定，吸收玩家进出的抖动。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from typing import Any


class PresenceTracker:
    """在线玩家名单与"连续名单为空"的防抖计数。"""

    def __init__(self, *, debounce: int = 2) -> None:
        self._debounce = max(1, debounce)
        self._players: deque[str] = deque()
        self._empty_signals = 0

    @property
    def player_names(self) -> tuple[str, ...]:
        """现在的名单（按进服先后）。"""
        return tuple(self._players)

    def reset(self, names: Iterable[str]) -> None:
        """用一份全量名单覆盖现在记着的（上线初建与定时复核用），防抖计数清零。"""
        self._players = deque(dict.fromkeys(name.strip() for name in names if name and name.strip()))
        self._empty_signals = 0

    def joined(self, name: str) -> bool:
        """玩家进服：加进名单；名单从空变非空时返回 True（该立即切回有人在）。"""
        was_empty = not self._players
        stripped = name.strip()
        if stripped and stripped not in self._players:
            self._players.append(stripped)
        self._empty_signals = 0
        return was_empty

    def left(self, name: str) -> bool:
        """玩家退服：移出名单；名单因此为空就记一次"空"信号，连续空信号达到防抖次数时返回 True。"""
        stripped = name.strip()
        with_queued = deque(item for item in self._players if item != stripped)
        self._players = with_queued
        if self._players:
            self._empty_signals = 0
            return False
        self._empty_signals += 1
        return self._empty_signals >= self._debounce

    def empty_recheck(self) -> bool:
        """定时复核确认名单仍为空：与退服事件同用的"空"信号计数，达到防抖次数时返回 True。"""
        if self._players:
            self._empty_signals = 0
            return False
        self._empty_signals += 1
        return self._empty_signals >= self._debounce


def player_name_of(event: dict[str, Any]) -> str:
    """player_joined / player_left 事件里的玩家名；事件没写就空串。"""
    player = event.get("player")
    if not isinstance(player, dict):
        return ""
    return str(player.get("name") or "").strip()


def online_player_names_of(scene_data: dict[str, Any]) -> list[str]:
    """observe(what=scene) 回复里的在线玩家名（不含角色自己）；字段缺失或为空时是空表。"""
    return [name for name, _uuid in online_players_of(scene_data)]


def online_players_of(scene_data: dict[str, Any]) -> list[tuple[str, str]]:
    """observe(what=scene) 回复里的在线玩家（名字、UUID），不含角色自己；UUID 没报就空串。"""
    players = scene_data.get("online_players")
    if not isinstance(players, list):
        return []
    seen: list[tuple[str, str]] = []
    for item in players:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            uuid = str(item.get("uuid") or "").strip()
        else:
            name = str(item).strip()
            uuid = ""
        if name:
            seen.append((name, uuid))
    return seen


def player_uuid_of(event: dict[str, Any]) -> str:
    """player_joined / player_left 事件里的玩家 UUID；事件没写就空串。"""
    player = event.get("player")
    if not isinstance(player, dict):
        return ""
    return str(player.get("uuid") or "").strip()
