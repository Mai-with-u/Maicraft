"""程序自己加给模型的本地工具：笔记、读技能、取回收起的结果、查记忆、主动下线、群聊转达与四个记忆写入。

它们不走 mod，直接读程序自己的状态；工具定义用 OpenAI 的 function 格式，
和 mod 的四个工具放在一起交给模型。调用结果一律返回给模型看的文字，不抛异常。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .context import ContextStore
from .goal_registry import json_text
from .memory_tools import MEMORY_TOOL_NAMES, MemoryTools, memory_tool_definitions
from .notes import MAX_LONG_TERM_GOAL_CHARS, Notes
from .recall import RecallSearch, recall_tool_definition
from .skills import SkillCatalog

__all__ = ["LOCAL_TOOL_NAMES", "PASSIVE_TOOL_NAMES", "LocalTools", "local_tool_definitions"]

# 两次群聊转达之间的最小间隔：转达是低频捎话，防止模型拿来刷屏
_RELAY_COOLDOWN_MS = 30 * 60_000

# 只查资料或只改笔记的工具：一轮里只用了它们，不算有实际动作
PASSIVE_TOOL_NAMES = frozenset({"notes", "read_skill", "retrieve", "recall"})
LOCAL_TOOL_NAMES = ("notes", "read_skill", "retrieve", "recall", "leave_game", "relay_to_group", *MEMORY_TOOL_NAMES)


def local_tool_definitions(*, can_leave_game: bool = True) -> list[dict[str, Any]]:
    """本地工具的 OpenAI 工具格式定义；``can_leave_game`` 为假时不给主动下线工具。"""
    definitions = [
        {
            "type": "function",
            "function": {
                "name": "notes",
                "description": (
                    "读写当前存档的长期目标、笔记和待办，按存档跨重启保留。"
                    "给了哪一项就全量覆盖哪一项，没给的不动；都不给就是读取当前内容。"
                    "这是当前存档的笔记，换存档后是另一份。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "long_term_goal": {
                            "type": ["string", "null"],
                            "description": (
                                f"你自己定的长期目标，一两句话写清想做成什么，最多 {MAX_LONG_TERM_GOAL_CHARS} 字；"
                                "空字符串表示不要了，不给或为 null 表示不改"
                            ),
                        },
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
                                    "id": {
                                        "type": "string",
                                        "description": "这条待办的短编号，自己起，不能重复；下面有小步时才需要",
                                    },
                                    "parent": {
                                        "type": "string",
                                        "description": "上级待办的 id，表示这是它下面的一步",
                                    },
                                    "reason": {"type": "string", "description": "为什么做"},
                                    "done_when": {"type": "string", "description": "看到什么算做完"},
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
                    "决定下线休息时调用；如果用 execute 下达的目标还在跑或排队，或正在等待睡觉、吃饭、避险等"
                    "后台生存任务完成，属于等待而不是下线——直接不调任何工具结束本轮等程序通知即可，"
                    "切勿调用 leave_game（长期目标和没做完的待办不算，留到下次上线接着做）。如果游戏里还有朋友在，可在参数里附一句简短道别或先用 chat 说完再调。"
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
        {
            "type": "function",
            "function": {
                "name": "relay_to_group",
                "description": (
                    "把一句话转交到 QQ 群聊，群里的朋友们看得见（你在游戏里的公屏发言他们也能看到，这个工具是给"
                    "不在线时也能捎话用的）。只在这些时刻用：卡在物理上需要别人搭手的地方（够不着、被墙挡、要许可）、"
                    "做出值得说的重要成果、群里朋友问起游戏里的进展。一次只说一句话，求助时说清卡点与坐标；"
                    "这是捎话通道不是聊天窗口，短时间不要连着发。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "要转达的那句话，说清事由；求助时带上位置坐标和你试过的办法",
                        },
                    },
                    "required": ["content"],
                },
            },
        },
        *memory_tool_definitions(),
    ]
    if can_leave_game:
        return definitions
    return [item for item in definitions if item["function"]["name"] != "leave_game"]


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
        on_relay_to_group: Callable[[str], Awaitable[bool]] | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._notes = notes
        self._skills = skills
        self._store = store
        self._recall = recall
        self._memory = memory
        self._on_leave_game = on_leave_game
        self._on_relay_to_group = on_relay_to_group
        self._now_ms = now_ms
        self._last_relay_ms = 0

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
        if name == "relay_to_group":
            return await self._relay_to_group_tool(arguments)
        return f"没有名为 {name} 的本地工具。"

    async def _leave_game_tool(self, arguments: dict[str, Any]) -> str:
        if self._on_leave_game is None:
            return "当前运行模式不支持主动下线工具。"
        reason = str(arguments.get("reason") or "").strip() or "主动下线休息"
        farewell = str(arguments.get("farewell") or "").strip()
        return await self._on_leave_game(reason, farewell)

    async def _relay_to_group_tool(self, arguments: dict[str, Any]) -> str:
        if self._on_relay_to_group is None:
            return "当前运行模式没有接通群聊转达，直接在游戏公屏说话就好。"
        content = str(arguments.get("content") or "").strip()
        if not content:
            return "转达内容是空的：把想说的那句话写进 content 再调一次。"
        now_ms = int(self._now_ms()) if self._now_ms is not None else 0
        if now_ms and self._last_relay_ms and now_ms - self._last_relay_ms < _RELAY_COOLDOWN_MS:
            wait_min = (_RELAY_COOLDOWN_MS - (now_ms - self._last_relay_ms)) // 60_000 + 1
            return f"刚转达过一句话，群里还没消化，先等约 {wait_min} 分钟再转达；急事就直接在游戏公屏再说一遍。"
        delivered = await self._on_relay_to_group(content)
        if delivered:
            self._last_relay_ms = now_ms
            return "已把这句话转达到群里，群里的朋友们看到后可能会回应，也可能要等一会儿。"
        return "这次没能转达到群里（MaiGO 没连上或当前没有进行中的场次），先在游戏公屏说话，稍后再试。"

    def _notes_tool(self, arguments: dict[str, Any]) -> str:
        long_term_goal = arguments.get("long_term_goal")
        notebook = arguments.get("notebook")
        todos = arguments.get("todos")
        problems: list[str] = []
        if isinstance(long_term_goal, str):
            self._notes.set_long_term_goal(long_term_goal)
        if isinstance(notebook, str):
            self._notes.set_notebook(notebook)
        if isinstance(todos, list):
            problems = self._notes.set_todos(todos)
        document = json_text(self._notes.document())
        if not problems:
            return document
        return document + "\n已保存，但有几处上下级没接上：" + "；".join(problems) + "。"

    def _retrieve_tool(self, handle: str) -> str:
        kept = self._store.get(handle)
        if kept is None:
            return f"没有编号为 {handle} 的收起结果。编号写在收起时的占位说明里，当前这一轮里收起了 {len(self._store)} 条。"
        return kept.text
