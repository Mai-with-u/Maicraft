"""查记忆工具 recall：按关键词、玩家、时间窗搜本地 SQLite 里的活动记录与记忆。

搜索范围是本地库的明细与长期记忆：聊天原话、目标的开始与结果、上报的要事、
约定、规矩、世界事实，以及玩家名册本身。结果合并去重后按时间新到旧给模型，
每条带来源类型与时间；查不到、查不了都回一句说明，不让模型空猜。
工具调用由主循环拦截在本地执行，不转发给 mod。
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from maicraft.storage import LocalStore
from maicraft.utils.logger import get_logger

__all__ = [
    "LocalRecallSource",
    "RecallHit",
    "RecallSearch",
    "recall_tool_definition",
]

logger = get_logger("Recall")

# 结果条数：模型不给 limit 时的默认值与上限
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 50
# 名册条目里的时刻显示格式
_TIME_FORMAT = "%Y-%m-%d %H:%M"
# 一天的毫秒数
_DAY_MS = 24 * 60 * 60 * 1000


def recall_tool_definition() -> dict[str, Any]:
    """查记忆工具的 OpenAI 工具格式定义。"""
    return {
        "type": "function",
        "function": {
            "name": "recall",
            "description": (
                "查记忆与活动记录（本地库；联动部署时同时查 MaiGO 一路）："
                "游戏里说过的话、目标的开始与结果、上报的要事、"
                "约定、规矩、世界事实、玩家名册。按关键词在各处文字里搜，"
                "可按玩家和最近天数收窄；结果按时间新到旧给出，每条带来源与时间。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "关键词或问句；按里面出现的词在各处文字里搜，词都要命中",
                    },
                    "player": {
                        "type": "string",
                        "description": "玩家名（含曾用名）或 UUID；给了就只看和这个玩家有关的聊天与约定",
                    },
                    "days": {"type": "integer", "description": "只看最近这么多天内的记录；不给就看全部"},
                    "limit": {"type": "integer", "description": "最多返回几条，默认 20"},
                },
                "required": ["query"],
            },
        },
    }


@dataclass(frozen=True, slots=True)
class RecallHit:
    """一次召回里的一条命中：来源类型、时刻、给模型看的一行、去重用的（来源，行号）。"""

    source: str
    at_ms: int
    text: str
    identity: tuple[str, int]


class RecallSource(Protocol):
    """recall 工具的一个结果来源。"""

    async def search(self, query: str, player: str, since_ms: int | None, limit: int) -> list[RecallHit]:
        """按条件搜一遍，返回命中（每路来源各返回至多 ``limit`` 条）。"""
        ...


class LocalRecallSource:
    """从本地 SQLite 搜活动记录与记忆。库打不开降级时 ``store`` 是 None，查询会抛错。"""

    def __init__(self, store: LocalStore | None) -> None:
        self._store = store

    async def search(self, query: str, player: str, since_ms: int | None, limit: int) -> list[RecallHit]:
        """六张表加玩家名册各搜一遍：关键词逐表过滤，玩家过滤只作用在带玩家信息的表。"""
        if self._store is None:
            raise RuntimeError("本地数据库不可用")
        tokens = [token for token in query.split() if token]
        player_ids, player_names, player_rows = self._resolve_player(player)
        # 给了玩家参数但名册里对不上：带玩家信息的表按"没有这个玩家"处理，不给任何行
        unknown_player = bool(player) and not player_ids and not player_names
        hits: list[RecallHit] = []
        hits.extend(self._search_chat(tokens, player_ids, player_names, unknown_player, since_ms, limit))
        hits.extend(self._search_goals(tokens, since_ms, limit))
        hits.extend(self._search_milestones(tokens, since_ms, limit))
        hits.extend(self._search_commitments(tokens, player_ids, unknown_player, since_ms, limit))
        hits.extend(self._search_facts("规矩", "rules", tokens, since_ms, limit))
        hits.extend(self._search_facts("世界事实", "world_facts", tokens, since_ms, limit))
        hits.extend(self._player_card_hits(player, tokens, player_rows))
        return hits

    # ----- 玩家过滤 -----

    def _resolve_player(self, player: str) -> tuple[list[str], list[str], list[Any]]:
        """把玩家参数（名字、曾用名或 UUID）对到名册：返回（编号集合，名字集合，命中的名册行）。

        编号集合含真 UUID 与只报得出名字时的占位编号（形如 ``name:XX``），聊天记录的
        ``sender_id`` 与约定的 ``player_uuid`` 两者都可能存的是占位编号。
        """
        if not player:
            return [], [], []
        rows = self._store.query(
            "SELECT rowid AS rid, * FROM players WHERE uuid = ? OR name = ? OR display_name = ?",
            (player, player, player),
        )
        for candidate in self._store.query("SELECT rowid AS rid, * FROM players WHERE former_names != '[]'"):
            if player in json.loads(str(candidate["former_names"])):
                rows.append(candidate)
        ids = [str(row["uuid"]) for row in rows]
        names = [str(row[key]) for row in rows for key in ("name", "display_name") if row[key]]
        for row in rows:
            names.extend(str(name) for name in json.loads(str(row["former_names"])))
        return ids, names, rows

    def _player_card_hits(self, player: str, tokens: list[str], rows: list[Any]) -> list[RecallHit]:
        """命中的名册行各出一条：给了玩家参数时靠名册对上就算，只给关键词时全表按卡片字段搜。"""
        if not player:
            rows = list(self._store.query("SELECT rowid AS rid, * FROM players"))
        hits: list[RecallHit] = []
        for row in rows:
            text = _player_card_text(row)
            if player or _row_matches(text, tokens):
                hits.append(
                    RecallHit(
                        source="玩家名册",
                        at_ms=_row_time_ms(row, ("last_seen_ms", "first_seen_ms")),
                        text=text,
                        identity=("players", int(row["rid"])),
                    )
                )
        return hits

    # ----- 各表搜索 -----

    def _search_chat(
        self,
        tokens: list[str],
        player_ids: list[str],
        player_names: list[str],
        unknown_player: bool,
        since_ms: int | None,
        limit: int,
    ) -> list[RecallHit]:
        condition, params = _keyword_condition(("text", "sender_name"), tokens)
        clauses = [condition] if condition else []
        if unknown_player:
            clauses.append("0")
        elif player_ids or player_names:
            clauses.append(f"(sender_id IN ({_marks(player_ids)}) OR sender_name IN ({_marks(player_names)}))")
            params.extend(player_ids)
            params.extend(player_names)
        rows = self._select("activity_chat", clauses, params, since_ms, "at_ms", limit)
        hits: list[RecallHit] = []
        for row in rows:
            private = "（私聊）" if row["private"] else ""
            if str(row["direction"]) == "out":
                text = f"角色说：{row['text']}{private}"
            else:
                text = f"{row['sender_name'] or '（不知道谁）'}说：{row['text']}{private}"
            hits.append(
                RecallHit(
                    source="聊天",
                    at_ms=int(row["at_ms"]),
                    text=text,
                    identity=("activity_chat", int(row["id"])),
                )
            )
        return hits

    def _search_goals(self, tokens: list[str], since_ms: int | None, limit: int) -> list[RecallHit]:
        condition, params = _keyword_condition(("ability", "purpose", "result_summary"), tokens)
        rows = self._select(
            "activity_goals", [condition] if condition else [], params, since_ms, "started_at_ms", limit
        )
        hits: list[RecallHit] = []
        for row in rows:
            pieces = [str(row["ability"])]
            if row["purpose"]:
                pieces.append(str(row["purpose"]))
            if row["result_summary"]:
                pieces.append(f"结果（{row['result_status'] or '不知道状态'}）：{row['result_summary']}")
            hits.append(
                RecallHit(
                    source="目标",
                    at_ms=_row_time_ms(row, ("ended_at_ms", "started_at_ms")),
                    text="，".join(pieces),
                    identity=("activity_goals", int(row["id"])),
                )
            )
        return hits

    def _search_milestones(self, tokens: list[str], since_ms: int | None, limit: int) -> list[RecallHit]:
        condition, params = _keyword_condition(("summary",), tokens)
        rows = self._select(
            "activity_milestones", [condition] if condition else [], params, since_ms, "occurred_at_ms", limit
        )
        return [
            RecallHit(
                source="要事",
                at_ms=int(row["occurred_at_ms"]),
                text=str(row["summary"]),
                identity=("activity_milestones", int(row["id"])),
            )
            for row in rows
        ]

    def _search_commitments(
        self, tokens: list[str], player_ids: list[str], unknown_player: bool, since_ms: int | None, limit: int
    ) -> list[RecallHit]:
        condition, params = _keyword_condition(("content",), tokens)
        clauses = [condition] if condition else []
        if unknown_player:
            clauses.append("0")
        elif player_ids:
            clauses.append(f"player_uuid IN ({_marks(player_ids)})")
            params.extend(player_ids)
        rows = self._select("commitments", clauses, params, since_ms, "created_at_ms", limit)
        return [
            RecallHit(
                source="约定",
                at_ms=int(row["created_at_ms"]),
                text=f"{row['content']}（{'还开放' if row['status'] == 'open' else '已了结'}）",
                identity=("commitments", int(row["id"])),
            )
            for row in rows
        ]

    def _search_facts(
        self, source: str, table: str, tokens: list[str], since_ms: int | None, limit: int
    ) -> list[RecallHit]:
        condition, params = _keyword_condition(("content",), tokens)
        rows = self._select(table, [condition] if condition else [], params, since_ms, "created_at_ms", limit)
        return [
            RecallHit(
                source=source,
                at_ms=int(row["created_at_ms"]),
                text=str(row["content"]),
                identity=(table, int(row["id"])),
            )
            for row in rows
        ]

    def _select(
        self,
        table: str,
        clauses: list[str],
        params: list[object],
        since_ms: int | None,
        time_column: str,
        limit: int,
    ) -> list[Any]:
        """拼一条带时间窗与条数上限的只读查询。"""
        if since_ms is not None:
            clauses.append(f"{time_column} >= ?")
            params.append(since_ms)
        sql = f"SELECT * FROM {table}"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += f" ORDER BY {time_column} DESC LIMIT ?"
        params.append(limit)
        return self._store.query(sql, params)


class RecallSearch:
    """执行一次 recall 查询：向各结果来源要命中，合并去重、按时间排序后拼成给模型的文字。

    来源在构造时注入：本地 SQLite 一路总是有；联动部署时再注入 MaiGO 一路
    （它不可用时自己回空），查询的拼装与降级都在这里统一处理。
    """

    def __init__(self, sources: Sequence[RecallSource], *, now_ms: Callable[[], int]) -> None:
        self._sources = list(sources)
        self._now_ms = now_ms

    async def run(self, arguments: dict[str, Any]) -> str:
        """执行一次查询，返回给模型看的文字；任何异常都变成一句"暂不可用"，不打断那一轮。"""
        try:
            return await self._run(arguments)
        except Exception as exc:  # noqa: BLE001 - 工具结果是一段文字，异常不许打断模型的这一轮
            logger.warning(f"recall 查询失败：{type(exc).__name__}: {exc}")
            return "记忆查询暂不可用：本地记忆这次查不了。"

    async def _run(self, arguments: dict[str, Any]) -> str:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return "recall 需要参数 query：想查的关键词或问句。"
        player = str(arguments.get("player") or "").strip()
        since_ms = self._since_ms(arguments.get("days"))
        limit = _clamp_limit(arguments.get("limit"))
        hits: list[RecallHit] = []
        seen: set[tuple[str, int]] = set()
        failed_sources = 0
        for source in self._sources:
            try:
                source_hits = await source.search(query, player, since_ms, limit)
            except Exception as exc:  # noqa: BLE001 - 一路来源坏掉不拖垮其余来源
                logger.warning(f"recall 的一路来源查询失败，这一路跳过：{type(source).__name__}: {exc}")
                failed_sources += 1
                continue
            for hit in source_hits:
                if hit.identity in seen:
                    continue
                seen.add(hit.identity)
                hits.append(hit)
        if not hits and failed_sources == len(self._sources):
            # 所有来源都查不了：按整体不可用处理，不冒充"没查到"
            raise RuntimeError(f"全部 {len(self._sources)} 路来源都查询失败")
        hits.sort(key=lambda hit: -hit.at_ms)
        hits = hits[:limit]
        if not hits:
            return "没查到相关记忆。可以换更短的关键词，或放宽天数与玩家条件再试。"
        lines = [f"[{hit.source}] {_format_ms(hit.at_ms)} {hit.text}" for hit in hits]
        return f"查到 {len(hits)} 条，时间新到旧：\n" + "\n".join(lines)

    def _since_ms(self, days: Any) -> int | None:
        """days 参数换算成时刻下限；不给或不是正数就看全部。"""
        if isinstance(days, (int, float)) and days > 0:
            return self._now_ms() - int(days * _DAY_MS)
        return None


def _clamp_limit(value: Any) -> int:
    """limit 参数收到 1 到上限之间；不给或不是数用默认值。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return _DEFAULT_LIMIT
    return min(value, _MAX_LIMIT)


def _keyword_condition(fields: Sequence[str], tokens: list[str]) -> tuple[str, list[object]]:
    """关键词条件：每个词在给定字段里都要命中（字段间或、词间与），空词表给空条件。"""
    clauses: list[str] = []
    params: list[object] = []
    for token in tokens:
        pattern = f"%{_escape_like(token)}%"
        alternatives = " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for field in fields)
        clauses.append(f"({alternatives})")
        params.extend([pattern] * len(fields))
    return " AND ".join(clauses), params


def _escape_like(text: str) -> str:
    """把 LIKE 通配符当普通字处理。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _marks(values: Sequence[object]) -> str:
    return ", ".join("?" for _ in values)


def _row_matches(text: str, tokens: list[str]) -> bool:
    """一行拼出来的文字里每个词都出现才算命中。"""
    lowered = text.lower()
    return all(token.lower() in lowered for token in tokens)


def _row_time_ms(row: Any, columns: Sequence[str]) -> int:
    """取一行里第一个非空的时刻列；都空就是 0（显示成时间不详）。"""
    for column in columns:
        if row[column] is not None:
            return int(row[column])
    return 0


def _player_card_text(row: Any) -> str:
    """一张玩家名册卡拼成一行：现名、曾用名、称呼、备注、角色。"""
    pieces = [str(row["name"])]
    former = [str(name) for name in json.loads(str(row["former_names"]))]
    if former:
        pieces.append(f"曾用名 {'、'.join(former)}")
    for label, column in (("称呼", "display_name"), ("备注", "note"), ("角色", "role")):
        if row[column]:
            pieces.append(f"{label} {row[column]}")
    return "，".join(pieces)


def _format_ms(at_ms: int) -> str:
    """毫秒时刻转成本地时间；没记下时刻的写时间不详。"""
    if at_ms <= 0:
        return "时间不详"
    return dt.datetime.fromtimestamp(at_ms / 1000).strftime(_TIME_FORMAT)
