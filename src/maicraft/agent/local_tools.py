"""程序自己加给模型的本地工具：笔记、读技能、取回收起的结果、查记忆、主动下线与四个记忆写入。

它们不走 mod，直接读程序自己的状态；工具定义用 OpenAI 的 function 格式，
和 mod 的四个工具放在一起交给模型。调用结果一律返回给模型看的文字，不抛异常。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .context import ContextStore
from .goal_registry import json_text
from .memory_tools import MEMORY_TOOL_NAMES, MemoryTools, memory_tool_definitions
from .notes import Notes
from .recall import RecallSearch, recall_tool_definition
from .skills import SkillCatalog

__all__ = ["LOCAL_TOOL_NAMES", "LocalTools", "local_tool_definitions"]

LOCAL_TOOL_NAMES = ("notes", "read_skill", "retrieve", "recall", "leave_game", *MEMORY_TOOL_NAMES)


def local_tool_definitions() -> list[dict[str, Any]]:
    """全部本地工具的 OpenAI 工具格式定义。"""
    return [
        {
            "type": "function",
            "function": {
                "name": "notes",
                "description": (
                    "读写当前存档的笔记和待办，按存档跨重启保留。notebook 与 todos 都给时全量覆盖两者，"
                    "只给一个时只覆盖那一个；两个都不给就是读取当前内容。"
                    "这是当前存档的笔记，换存档后是另一份。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "notebook": {
                            "type": ["string", "null"],
                            "description": "笔记本全文，全量覆盖；不给或为 null 表示不改",
                        },
                        "todos": {
                            "type": ["array", "null"],
                            "description": "待办全文，全量覆盖；不给或为 null 表示不改",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "content": {"type": "string", "description": "要做的事"},
                                    "status": {
                                        "type": "string",
                                        "enum": ["pending", "in_progress", "done"],
                                        "description": "推进状态",
                                    },
                                },
                                "required": ["content", "status"],
                            },
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_skill",
                "description": "按名字读一篇 mod 发布的技能文档。可用技能的目录在每轮消息里。",
                "parameters": {
                    "type": "object",
                    "properties": {"name": {"type": "string", "description": "技能名，见技能目录"}},
                    "required": ["name"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "retrieve",
                "description": '按编号取回被收起的工具结果原文，编号形如 "r3"，写在收起时的占位说明里。',
                "parameters": {
                    "type": "object",
                    "properties": {"handle": {"type": "string", "description": '收起结果的编号，如 "r3"'}},
                    "required": ["handle"],
                },
            },
        },
        recall_tool_definition(),
        {
            "type": "function",
            "function": {
                "name": "leave_game",
                "description": (
                    "彻底断开角色并退出 Minecraft 服务器，结束本次上线会话。仅在本次游玩整体告一段落、"
                    "决定下线休息时调用；如果还有未完成或排队中的目标，或正在等待睡觉、吃饭、避险等"
                    "后台生存任务完成，属于等待而不是下线——直接不调任何工具结束本轮等程序通知即可，"
                    "切勿调用 leave_game。如果游戏里还有朋友在，可在参数里附一句简短道别或先用 chat 说完再调。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reason": {
                            "type": "string",
                            "description": "简短说明为什么现在下线（会写入本次游玩结束记录）",
                        },
                        "farewell": {
                            "type": "string",
                            "description": "可选：下线前在游戏公屏顺手说的一句道别话；已经说过或没人在时留空",
                        },
                    },
                    "required": ["reason"],
                },
            },
        },
        *memory_tool_definitions(),
    ]


class LocalTools:
    """执行本地工具调用，返回给模型看的文字。"""

    def __init__(
        self,
        notes: Notes,
        skills: SkillCatalog,
        store: ContextStore,
        recall: RecallSearch,
        memory: MemoryTools,
        *,
        on_leave_game: Callable[[str, str], Awaitable[str]] | None = None,
    ) -> None:
        self._notes = notes
        self._skills = skills
        self._store = store
        self._recall = recall
        self._memory = memory
        self._on_leave_game = on_leave_game

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if name in MEMORY_TOOL_NAMES:
            return await self._memory.call(name, arguments)
        if name == "notes":
            return self._notes_tool(arguments)
        if name == "read_skill":
            return await self._skills.read(str(arguments.get("name") or ""))
        if name == "retrieve":
            return self._retrieve_tool(str(arguments.get("handle") or ""))
        if name == "recall":
            return await self._recall.run(arguments)
        if name == "leave_game":
            return await self._leave_game_tool(arguments)
        return f"没有名为 {name} 的本地工具。"

    async def _leave_game_tool(self, arguments: dict[str, Any]) -> str:
        if self._on_leave_game is None:
            return "当前运行模式不支持主动下线工具。"
        reason = str(arguments.get("reason") or "").strip() or "主动下线休息"
        farewell = str(arguments.get("farewell") or "").strip()
        return await self._on_leave_game(reason, farewell)

    def _notes_tool(self, arguments: dict[str, Any]) -> str:
        notebook = arguments.get("notebook")
        todos = arguments.get("todos")
        if isinstance(notebook, str):
            self._notes.set_notebook(notebook)
        if isinstance(todos, list):
            self._notes.set_todos(todos)
        return json_text(self._notes.document())

    def _retrieve_tool(self, handle: str) -> str:
        kept = self._store.get(handle)
        if kept is None:
            return f"没有编号为 {handle} 的收起结果。编号写在收起时的占位说明里，当前这一轮里收起了 {len(self._store)} 条。"
        return kept.text
