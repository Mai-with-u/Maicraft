"""本地记忆服务与空实现。

接口 ``MemoryService`` 是取背景、上报要事两个用法。默认实现 ``LocalMemoryService``
从本地 SQLite（``maicraft.storage``）拼每轮"记忆背景"：在服玩家的往来卡优先，然后
开放约定、当前存档的交代规矩、最近要事与最近的聊天，总长度有上限。``DisabledMemoryService``
什么都不做，数据库打不开降级时用它。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from maicraft.storage import LocalStore, PlayerCard
from maicraft.utils.logger import get_logger

__all__ = ["DisabledMemoryService", "LocalMemoryService", "MemoryContext", "MemoryService"]

logger = get_logger("MemoryService")

# 最近要事与最近聊天各取几条
_RECENT_MILESTONE_LIMIT = 10
_RECENT_CHAT_LIMIT = 8
# 玩家卡里"最近见面"的显示格式
_SEEN_FORMAT = "%Y-%m-%d %H:%M"


@dataclass(frozen=True, slots=True)
class MemoryContext:
    """放进提示词的一段背景。"""

    stable_brief: str = ""
    live_context: str = ""


@runtime_checkable
class MemoryService(Protocol):
    """记忆服务的接口。"""

    async def context(
        self,
        *,
        presence_names: Sequence[str] = (),
        save_id: str = "",
    ) -> MemoryContext:
        """取一段背景，放进提示词；在服玩家名单与当前存档编号由调用方随取随给。"""
        ...

    async def report_event(
        self,
        kind: str,
        summary: str,
        *,
        occurred_at_ms: int | None = None,
        player_uuid: str | None = None,
    ) -> None:
        """上报一件事；``kind`` 用 MaiGO 的取值：speech/interaction/milestone/promise_update/forget_request。

        带玩家 UUID 时顺带更新名册里这个玩家的末见时刻。
        """
        ...


class DisabledMemoryService:
    """什么都不做的空实现：取背景得到空、上报不做事。"""

    async def context(
        self,
        *,
        presence_names: Sequence[str] = (),
        save_id: str = "",
    ) -> MemoryContext:
        return MemoryContext()

    async def report_event(
        self,
        kind: str,
        summary: str,
        *,
        occurred_at_ms: int | None = None,
        player_uuid: str | None = None,
    ) -> None:
        return None


class LocalMemoryService:
    """从本地 SQLite 拼记忆背景、把要事写进活动记录的本地实现。"""

    def __init__(
        self, store: LocalStore, *, max_chars: int = 1500, wall_now_ms: Callable[[], int] | None = None
    ) -> None:
        self._store = store
        self._max_chars = max_chars
        self._wall_now_ms = wall_now_ms if wall_now_ms is not None else _system_now_ms

    async def context(
        self,
        *,
        presence_names: Sequence[str] = (),
        save_id: str = "",
    ) -> MemoryContext:
        """拼记忆背景：在服玩家卡（放进 live_context）、开放约定、规矩、最近要事（stable_brief）。

        按段落顺序逐段累加，超过 ``max_chars`` 就截断；没有可说的各段都是空，取出来是空背景。
        """
        live_parts: list[str] = []
        stable_parts: list[str] = []
        budget = self._max_chars

        cards = self._store.player_cards_for_names(list(presence_names))
        card_lines = [self._card_line(card) for card in cards if card is not None]
        if card_lines:
            section = "现在在服的玩家：\n" + "\n".join(card_lines)
            used, section = _fit(section, budget)
            if used:
                live_parts.append(section)
                budget -= used

        commitments = self._store.open_commitments()
        if commitments:
            lines = [f"- {row['content']}" for row in commitments]
            section = "还开放的约定：\n" + "\n".join(lines)
            used, section = _fit(section, budget)
            if used:
                stable_parts.append(section)
                budget -= used

        if save_id:
            rules = self._store.rules_for(save_id)
            if rules:
                section = "这服交代的规矩：\n" + "\n".join(f"- {rule.content}" for rule in rules)
                used, section = _fit(section, budget)
                if used:
                    stable_parts.append(section)
                    budget -= used

        highlights = self._recent_highlights()
        if highlights:
            used, section = _fit(highlights, budget)
            if used:
                stable_parts.append(section)
                budget -= used

        return MemoryContext(stable_brief="\n\n".join(stable_parts), live_context="\n\n".join(live_parts))

    async def report_event(
        self,
        kind: str,
        summary: str,
        *,
        occurred_at_ms: int | None = None,
        player_uuid: str | None = None,
    ) -> None:
        """写一条要事进活动记录；带玩家 UUID 时更新名册末见。时刻缺省取墙钟。"""
        at_ms = occurred_at_ms if occurred_at_ms is not None else self._wall_now_ms()
        self._store.record_milestone(kind, summary, at_ms)
        if player_uuid:
            self._store.touch_player(player_uuid, at_ms)

    def _recent_highlights(self) -> str:
        """最近要事与最近聊天拼成一段；两边都没有时是空串。"""
        lines: list[str] = []
        for row in self._store.recent_milestones(_RECENT_MILESTONE_LIMIT):
            lines.append(f"- {row['summary']}")
        chats = self._store.recent_chat(_RECENT_CHAT_LIMIT, direction="in")
        for row in reversed(chats):
            sender = str(row["sender_name"]) or "（不知道谁）"
            suffix = "（私聊）" if row["private"] else ""
            lines.append(f"- {sender}说过：{row['text']}{suffix}")
        if not lines:
            return ""
        return "最近发生的事：\n" + "\n".join(lines)

    def _card_line(self, card: PlayerCard) -> str:
        """一张玩家卡写一行：称呼、备注、角色与最近见面，只有名字时也有一行。"""
        pieces = [card.name]
        label = card.display_name or card.role
        if label:
            pieces.append(f"（{label}）")
        if card.note:
            pieces.append(f"备注：{card.note}")
        if card.last_seen_ms is not None:
            pieces.append(f"最近见面 {_format_seen_ms(card.last_seen_ms)}")
        return "- " + " ".join(pieces)


def _fit(section: str, budget: int) -> tuple[int, str]:
    """把一段装进剩余配额：装不下整段时按字符截断；配额用完返回 (0, "")。"""
    if budget <= 0:
        return 0, ""
    if len(section) <= budget:
        return len(section), section
    return budget, section[:budget]


def _format_seen_ms(at_ms: int) -> str:
    """毫秒时刻转成本地时间的一行字。"""
    return dt.datetime.fromtimestamp(at_ms / 1000).strftime(_SEEN_FORMAT)


def _system_now_ms() -> int:
    return int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
