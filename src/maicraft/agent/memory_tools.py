"""记忆写入工具：模型只提议，校验全在代码，通过了才落库。

四个工具对应本地库的长期记忆写入：玩家卡片（set_player_card）、约定（含关闭）、
规矩、世界事实。每次调用先过代码校验：玩家要能对上名册或近期聊天、引用的原话必须
是聊天记录里的逐字原文、内容有长度上限、每个存档有条数上限、重复内容不收。
通过校验的当场采纳（调 storage 落库），没通过的驳回并说明原因让模型当场改；
采纳与驳回都记一条 activity_milestones 留审计底料。工具调用拦截在本地执行，不转发 mod。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from maicraft.storage import (
    COMMITMENT_CLOSED,
    COMMITMENT_OPEN,
    COMMITMENT_VOID,
    LocalStore,
)
from maicraft.utils.logger import get_logger

__all__ = [
    "MEMORY_TOOL_NAMES",
    "MemoryTools",
    "memory_tool_definitions",
]

logger = get_logger("MemoryTools")

MEMORY_TOOL_NAMES = ("set_player_card", "record_commitment", "add_rule", "add_world_fact")

# 玩家解析认近期聊天发送者的时间窗（天）；再早的发送者不再算认识
RECENT_CHAT_WINDOW_DAYS = 7
# 各类内容的长度上限（字符）
COMMITMENT_CONTENT_MAX_CHARS = 200
RULE_CONTENT_MAX_CHARS = 120
WORLD_FACT_CONTENT_MAX_CHARS = 120
# 每个存档的条数上限；超限时驳回并提示先删最旧的
RULES_MAX_PER_SAVE = 12
WORLD_FACTS_MAX_PER_SAVE = 30

_DAY_MS = 24 * 60 * 60 * 1000

# 关约定时 status 的合法取值
_CLOSE_STATUSES = (COMMITMENT_CLOSED, COMMITMENT_VOID)


def memory_tool_definitions() -> list[dict[str, Any]]:
    """四个记忆写入工具的 OpenAI 工具格式定义。"""
    return [
        {
            "type": "function",
            "function": {
                "name": "set_player_card",
                "description": (
                    "维护一个玩家的卡片：称呼（你平时怎么叫 ta）、备注、角色，"
                    "只覆盖给了的字段。玩家填现名或曾用名，最近聊天里出现过的名字也认。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "player": {"type": "string", "description": "玩家名（现名或曾用名）"},
                        "display_name": {
                            "type": ["string", "null"],
                            "description": "称呼；不给或为 null 表示不改",
                        },
                        "note": {"type": ["string", "null"], "description": "备注；不给或为 null 表示不改"},
                        "role": {"type": ["string", "null"], "description": "角色；不给或为 null 表示不改"},
                    },
                    "required": ["player"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "record_commitment",
                "description": (
                    "记一条约定，或关掉一条已有的开放约定。记：填 player（对全体玩家的约定留空）"
                    "和 content（200 字以内），可填 quote 引玩家说过的原话（必须是聊天记录里的逐字原文，"
                    "编造的会被驳回）。关：填 commitment_id、status（closed 履行完 / void 作废）和 reason。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "player": {"type": "string", "description": "约定的玩家；对全体玩家的约定留空"},
                        "content": {"type": "string", "description": "约定内容，200 字以内"},
                        "quote": {
                            "type": ["string", "null"],
                            "description": "引用的玩家原话，逐字原文；不给或为 null 表示没有要引的",
                        },
                        "commitment_id": {
                            "type": ["integer", "null"],
                            "description": "要关掉的约定编号（recall 的约定结果里有）；只关约定时填",
                        },
                        "status": {
                            "type": ["string", "null"],
                            "enum": ["closed", "void", None],
                            "description": "closed 是履行完，void 是作废；只关约定时填",
                        },
                        "reason": {
                            "type": ["string", "null"],
                            "description": "关约定的理由；只关约定时必填",
                        },
                    },
                    "required": ["content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "add_rule",
                "description": (
                    "记一条当前存档的交代规矩（120 字以内）。每个存档最多 12 条，满了会被驳回，要先删最旧的再记。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"content": {"type": "string", "description": "规矩内容，120 字以内"}},
                    "required": ["content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "add_world_fact",
                "description": "记一条当前存档的世界事实（120 字以内）。每个存档最多 30 条，满了会被驳回。",
                "parameters": {
                    "type": "object",
                    "properties": {"content": {"type": "string", "description": "事实内容，120 字以内"}},
                    "required": ["content"],
                },
            },
        },
    ]


class MemoryTools:
    """执行记忆写入提议：先校验，通过就落库并记审计，不通过就驳回并给自纠建议。"""

    def __init__(
        self,
        store: LocalStore | None,
        *,
        get_save_id: Callable[[], str],
        now_ms: Callable[[], int],
        resolve_remote_commitment: Callable[[int, str, str], Awaitable[bool]] | None = None,
    ) -> None:
        """``store`` 是本地库（打不开降级时是 None，所有写入驳回）；``get_save_id`` 回当前存档编号。"""
        self._store = store
        self._get_save_id = get_save_id
        self._now_ms = now_ms
        self._resolve_remote_commitment = resolve_remote_commitment

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "set_player_card":
            return self._set_player_card(arguments)
        if name == "record_commitment":
            return await self._record_commitment(arguments)
        if name == "add_rule":
            return self._add_fact("规矩", "rules", RULES_MAX_PER_SAVE, RULE_CONTENT_MAX_CHARS, arguments)
        if name == "add_world_fact":
            return self._add_fact(
                "世界事实", "world_facts", WORLD_FACTS_MAX_PER_SAVE, WORLD_FACT_CONTENT_MAX_CHARS, arguments
            )
        return f"没有名为 {name} 的记忆写入工具。"

    # ----- 玩家卡片 -----

    def _set_player_card(self, arguments: dict[str, Any]) -> str:
        store = self._require_store()
        if store is None:
            return "本地记忆这次写不了：本地数据库不可用。"
        player = str(arguments.get("player") or "").strip()
        if not player:
            return self._reject("set_player_card", "", "player 不能为空", "填玩家的现名或曾用名再试")
        resolved = self._resolve_player(store, player)
        if resolved is None:
            return self._reject(
                "set_player_card",
                player,
                f"不认识玩家 {player}：名册和最近 {RECENT_CHAT_WINDOW_DAYS} 天的聊天里都对不上",
                "先用 recall 查清楚这个玩家是谁，或换用名册里的名字再试",
            )
        uuid, seen_name, from_chat = resolved
        fields: dict[str, str] = {}
        for argument, column in (("display_name", "display_name"), ("note", "note"), ("role", "role")):
            value = arguments.get(argument)
            if isinstance(value, str) and value.strip():
                fields[column] = value.strip()
        if not fields:
            return self._reject("set_player_card", player, "称呼、备注、角色一个都没给", "至少给一个要写的字段再试")
        # 只靠近期聊天认出来的玩家名册里还没有这行：把聊天里的名字一并写上，卡片有名字可查
        name = seen_name if from_chat else None
        store.set_player_card(uuid, name=name, **fields)
        summary = f"给玩家 {player} 写卡片：{'、'.join(fields)}"
        self._audit(accepted=True, tool="set_player_card", detail=summary)
        return f"已采纳：{summary}。"

    # ----- 约定 -----

    async def _record_commitment(self, arguments: dict[str, Any]) -> str:
        store = self._require_store()
        if store is None:
            return "本地记忆这次写不了：本地数据库不可用。"
        status = arguments.get("status")
        if status is not None:
            return await self._close_commitment(store, arguments)
        return self._add_commitment(store, arguments)

    def _add_commitment(self, store: LocalStore, arguments: dict[str, Any]) -> str:
        player = str(arguments.get("player") or "").strip()
        content = str(arguments.get("content") or "").strip()
        if not content:
            return self._reject("record_commitment", "", "content 不能为空", "写清楚约定内容再试")
        if len(content) > COMMITMENT_CONTENT_MAX_CHARS:
            return self._reject(
                "record_commitment",
                content,
                f"约定内容有 {len(content)} 字，超过 {COMMITMENT_CONTENT_MAX_CHARS} 字上限",
                f"改短到 {COMMITMENT_CONTENT_MAX_CHARS} 字以内再试",
            )
        uuid = ""
        seen_name = ""
        if player:
            resolved = self._resolve_player(store, player)
            if resolved is None:
                return self._reject(
                    "record_commitment",
                    content,
                    f"不认识玩家 {player}：名册和最近 {RECENT_CHAT_WINDOW_DAYS} 天的聊天里都对不上",
                    "先用 recall 查清楚这个玩家是谁，或换用名册里的名字再试",
                )
            uuid, seen_name, _from_chat = resolved
            quote = arguments.get("quote")
            if isinstance(quote, str) and quote.strip():
                if not self._quote_in_recent_chat(store, uuid, seen_name, quote.strip()):
                    return self._reject(
                        "record_commitment",
                        content,
                        "引用的原话在这个玩家最近的聊天记录里找不到",
                        "引用必须逐字照抄玩家说过的原话；查不到就删掉 quote 或换 recall 查到的原文再试",
                    )
        normalized = _normalize(content)
        for row in store.open_commitments():
            if str(row["player_uuid"]) == uuid and _normalize(str(row["content"])) == normalized:
                return self._reject(
                    "record_commitment", content, "已有同样的开放约定", "不要重复记；要改动就先关掉旧的那条"
                )
        store.add_commitment(uuid, content, self._now_ms())
        who = player if player else "全体玩家"
        summary = f"记约定（{who}）：{content}"
        self._audit(accepted=True, tool="record_commitment", detail=summary)
        return f"已采纳：{summary}。"

    async def _close_commitment(self, store: LocalStore, arguments: dict[str, Any]) -> str:
        commitment_id = arguments.get("commitment_id")
        status = str(arguments.get("status") or "")
        reason = str(arguments.get("reason") or "").strip()
        if isinstance(commitment_id, bool) or not isinstance(commitment_id, int) or commitment_id <= 0:
            return self._reject(
                "record_commitment", "", "关约定要给 commitment_id（要关的约定编号）", "编号在 recall 的约定结果里"
            )
        if status not in _CLOSE_STATUSES:
            return self._reject(
                "record_commitment",
                "",
                f"status 只能是 closed（履行完）或 void（作废），收到的是 {status or '（空）'}",
                "改合法的值再试",
            )
        if not reason:
            return self._reject("record_commitment", "", "关约定要给 reason 说明结果", "写清楚为什么关再试")
        row = store.query("SELECT * FROM commitments WHERE id = ?", (commitment_id,))
        if not row:
            if self._resolve_remote_commitment is not None:
                resolved_remote = await self._resolve_remote_commitment(commitment_id, status, reason)
                if resolved_remote:
                    summary = f"关约定 #{commitment_id} 为 {status}：{reason}（同步 MaiGO）"
                    self._audit(accepted=True, tool="record_commitment", detail=summary)
                    return f"已采纳：{summary}。"
            return self._reject(
                "record_commitment",
                "",
                f"没有编号 {commitment_id} 的开放约定",
                "先用 recall 查确认编号；已经关过的约定不用再关",
            )
        if str(row[0]["status"]) != COMMITMENT_OPEN:
            return self._reject(
                "record_commitment",
                "",
                f"没有编号 {commitment_id} 的开放约定",
                "先用 recall 查确认编号；已经关过的约定不用再关",
            )
        store.close_commitment(commitment_id, status, self._now_ms())
        summary = f"关约定 #{commitment_id} 为 {status}：{reason}"
        self._audit(accepted=True, tool="record_commitment", detail=summary)
        return f"已采纳：{summary}。"

    # ----- 规矩与世界事实 -----

    def _add_fact(self, label: str, table: str, max_per_save: int, max_chars: int, arguments: dict[str, Any]) -> str:
        tool = "add_rule" if table == "rules" else "add_world_fact"
        store = self._require_store()
        if store is None:
            return "本地记忆这次写不了：本地数据库不可用。"
        save_id = self._get_save_id()
        content = str(arguments.get("content") or "").strip()
        if not save_id:
            return self._reject(
                tool, content, "还不知道在哪个存档，规矩和世界事实都按存档记", "等程序认出当前存档后再试"
            )
        if not content:
            return self._reject(tool, "", "content 不能为空", f"写清楚这条{label}再试")
        if len(content) > max_chars:
            return self._reject(
                tool,
                content,
                f"{label}内容有 {len(content)} 字，超过 {max_chars} 字上限",
                f"改短到 {max_chars} 字以内再试",
            )
        normalized = _normalize(content)
        existing = store.query(f"SELECT content FROM {table} WHERE save_id = ?", (save_id,))
        if any(_normalize(str(row["content"])) == normalized for row in existing):
            return self._reject(tool, content, f"已有同样的{label}", "不要重复记")
        if len(existing) >= max_per_save:
            return self._reject(
                tool,
                content,
                f"当前存档的{label}已有 {len(existing)} 条，达到 {max_per_save} 条上限",
                "先删掉最旧的一条再记",
            )
        created_ms = self._now_ms()
        if table == "rules":
            store.add_rule(save_id, content, created_ms)
        else:
            store.add_world_fact(save_id, content, created_ms)
        summary = f"记{label}：{content}"
        self._audit(accepted=True, tool=tool, detail=summary)
        return f"已采纳：{summary}。"

    # ----- 玩家解析与引文核对 -----

    def _resolve_player(self, store: LocalStore, player: str) -> tuple[str, str, bool] | None:
        """把玩家参数对到一个人：返回（记忆编号，名字，是否只靠聊天认出）；四条路径任一命中即可。

        路径是名册现名、曾用名、占位编号（``name:名字``）、近几天的聊天发送者；
        前三条回名册行，第四条按聊天里的编号与名字回。全对不上返回 None。
        """
        row = store.query(
            "SELECT uuid, name FROM players WHERE uuid = ? OR uuid = ? OR name = ? OR display_name = ?",
            (player, f"name:{player}", player, player),
        )
        if row:
            return str(row[0]["uuid"]), str(row[0]["name"]), False
        for candidate in store.query("SELECT uuid, name, former_names FROM players WHERE former_names != '[]'"):
            if player in _former_names(str(candidate["former_names"])):
                return str(candidate["uuid"]), str(candidate["name"]), False
        since_ms = self._now_ms() - RECENT_CHAT_WINDOW_DAYS * _DAY_MS
        chat_rows = store.query(
            "SELECT sender_id, sender_name FROM activity_chat "
            "WHERE direction = 'in' AND at_ms >= ? AND (sender_id = ? OR sender_name = ?) "
            "ORDER BY at_ms DESC, id DESC LIMIT 1",
            (since_ms, player, player),
        )
        if chat_rows:
            sender_id = str(chat_rows[0]["sender_id"]) or f"name:{chat_rows[0]['sender_name']}"
            return sender_id, str(chat_rows[0]["sender_name"]), True
        return None

    def _quote_in_recent_chat(self, store: LocalStore, uuid: str, seen_name: str, quote: str) -> bool:
        """引文必须逐字出现在这个玩家近几天的聊天原文里；两个编号形态都查。"""
        since_ms = self._now_ms() - RECENT_CHAT_WINDOW_DAYS * _DAY_MS
        rows = store.query(
            "SELECT text FROM activity_chat WHERE direction = 'in' AND at_ms >= ? AND (sender_id = ? OR sender_name = ?)",
            (since_ms, uuid, seen_name),
        )
        return any(quote in str(row["text"]) for row in rows)

    # ----- 审计与驳回 -----

    def _reject(self, tool: str, content: str, reason: str, advice: str) -> str:
        """驳回一次提议：给模型原因与自纠建议，审计里留底。"""
        self._audit(accepted=False, tool=tool, detail=f"{content[:50]}（{reason}）")
        return f"驳回：{reason}。{advice}。"

    def _audit(self, *, accepted: bool, tool: str, detail: str) -> None:
        """一次提议（采纳或驳回）记一条要事，留审计底料；写坏了只记日志。"""
        store = self._store
        if store is None:
            return
        verdict = "采纳" if accepted else "驳回"
        try:
            store.record_milestone("memory_proposal", f"记忆提议{verdict}（{tool}）：{detail}", self._now_ms())
        except Exception as exc:  # noqa: BLE001 - 审计写失败不影响主流程
            logger.warning(f"记忆提议审计写库失败：{type(exc).__name__}: {exc}")

    def _require_store(self) -> LocalStore | None:
        if self._store is None:
            logger.warning("记忆写入工具在本地数据库不可用时被调用，提议被驳回")
        return self._store


def _normalize(text: str) -> str:
    """内容比对用的规范化：去掉所有空白字符，其余原样（重复判定更稳，中文不受断行影响）。"""
    return "".join(text.split())


def _former_names(raw: str) -> list[str]:
    """名册行的曾用名列表；坏数据按空处理。"""
    try:
        names = json.loads(raw)
    except ValueError:
        return []
    return [str(name) for name in names] if isinstance(names, list) else []
