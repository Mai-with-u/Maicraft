"""模型写给自己的长期目标、笔记和待办：每个 Minecraft 存档一份，落成 JSON 文件。

mod 用 64 位十六进制的存档编号区分存档，直接当文件名。还没认出存档时写下的内容
留在内存里没有归属，第一次认出存档时归它；读到的文件不覆盖本次运行里已写下的内容。
落盘先写临时文件再替换，避免写一半留下坏文件。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from maicraft.utils.logger import get_logger

__all__ = ["MAX_LONG_TERM_GOAL_CHARS", "MAX_NOTEBOOK_CHARS", "Notes", "TodoItem", "WorldNotes"]

logger = get_logger("Notes")

# 笔记本字符数上限：超过就截断
MAX_NOTEBOOK_CHARS = 2000

# 长期目标字符数上限：超过就截断。它每轮都给模型看，只写方向，具体步骤写进待办
MAX_LONG_TERM_GOAL_CHARS = 200

# 待办状态合法取值，其余一律按 pending
_TODO_STATUSES = ("pending", "in_progress", "done")


@dataclass(slots=True)
class TodoItem:
    """一条待办。

    ``parent`` 写上级待办的 ``id``，几条待办由此连成"大事下面有小步"的结构。
    除 ``content`` 和 ``status`` 外都可以不写。
    """

    content: str
    status: str = "pending"
    id: str = ""
    parent: str = ""
    reason: str = ""
    done_when: str = ""

    def document(self) -> dict[str, str]:
        """导出成字典，没写的字段不带。"""
        optional = {"id": self.id, "parent": self.parent, "reason": self.reason, "done_when": self.done_when}
        return {
            "content": self.content,
            "status": self.status,
            **{key: value for key, value in optional.items() if value},
        }


@dataclass(slots=True)
class WorldNotes:
    """一个存档的长期目标、笔记和待办。"""

    long_term_goal: str = ""
    notebook: str = ""
    todos: list[TodoItem] = field(default_factory=list)


def _optional_text(item: dict[str, Any], key: str) -> str:
    value = item.get(key)
    return "" if value is None else str(value).strip()


def _todo_from_dict(item: dict[str, Any]) -> TodoItem:
    status = item.get("status")
    return TodoItem(
        content=str(item.get("content", "")),
        status=status if status in _TODO_STATUSES else "pending",
        id=_optional_text(item, "id"),
        parent=_optional_text(item, "parent"),
        reason=_optional_text(item, "reason"),
        done_when=_optional_text(item, "done_when"),
    )


def _clear_broken_links(todos: list[TodoItem]) -> list[str]:
    """去掉重复的编号和接不上的上级，返回给模型看的说明。

    待办是全量覆盖的，整份退回会让这次写的内容全丢；所以照常保存，只把写错的那一处去掉并说明。
    """
    problems: list[str] = []
    by_id: dict[str, TodoItem] = {}
    for todo in todos:
        if not todo.id:
            continue
        if todo.id in by_id:
            first = by_id[todo.id].content
            problems.append(
                f"「{todo.content}」的 id「{todo.id}」和前面的「{first}」重复，已去掉；"
                f"上级写「{todo.id}」的待办都算在「{first}」下面"
            )
            todo.id = ""
        else:
            by_id[todo.id] = todo
    for todo in todos:
        if not todo.parent:
            continue
        if todo.parent not in by_id:
            problems.append(f"「{todo.content}」的上级「{todo.parent}」不在待办里，已改成没有上级")
            todo.parent = ""
        elif _is_own_ancestor(todo, by_id):
            problems.append(f"「{todo.content}」的上级「{todo.parent}」绕回了它自己，已改成没有上级")
            todo.parent = ""
    return problems


def _is_own_ancestor(todo: TodoItem, by_id: dict[str, TodoItem]) -> bool:
    """顺着上级往上走会不会回到自己。"""
    passed: set[str] = set()
    parent = todo.parent
    while parent in by_id and parent not in passed:
        if by_id[parent] is todo:
            return True
        passed.add(parent)
        parent = by_id[parent].parent
    return False


class Notes:
    """按存档隔离的长期目标、笔记与待办，写在 ``directory`` 下的 ``<存档编号>.json``。"""

    def __init__(self, directory: Path, *, max_notebook_chars: int = MAX_NOTEBOOK_CHARS) -> None:
        self._directory = directory
        self._max_notebook_chars = max_notebook_chars
        self._world_id: str | None = None
        self._notes = WorldNotes()
        # 还没认出存档时写下的内容，第一次认出存档时归它
        self._unassigned = WorldNotes()

    @property
    def world_id(self) -> str:
        """当前存档编号，还没认出存档时是空字符串。"""
        return self._world_id or ""

    def current(self) -> WorldNotes:
        """当前生效的长期目标、笔记和待办。"""
        return self._notes

    def use_world(self, world_id: str) -> None:
        """换到某个存档的那一份。

        没归属的内容按字段归到这个存档：内存里那个字段非空就用内存里的，否则用文件里的。
        长期目标反过来，文件里已经有就留文件里的：没认出存档时模型看不到它，另定的那个不该顶掉做到一半的事。
        文件读不出来（坏了）时记一条警告，从空的开始。
        """
        self._world_id = world_id
        loaded = self._load(world_id)
        if not loaded.long_term_goal:
            loaded.long_term_goal = self._unassigned.long_term_goal
        if self._unassigned.notebook:
            loaded.notebook = self._unassigned.notebook
        if self._unassigned.todos:
            loaded.todos = self._unassigned.todos
        self._unassigned = WorldNotes()
        self._notes = loaded
        self._save()

    def set_long_term_goal(self, content: str) -> None:
        """换掉模型自己定的长期目标，空字符串表示不要了；截断与落盘规则同笔记本。"""
        self._notes.long_term_goal = content.strip()[:MAX_LONG_TERM_GOAL_CHARS]
        self._save_or_hold()

    def set_notebook(self, content: str) -> None:
        """全量覆盖笔记本，超过上限截断；落盘到当前存档，还没认出存档时只留在内存里。"""
        self._notes.notebook = content[: self._max_notebook_chars]
        self._save_or_hold()

    def set_todos(self, items: list[dict[str, Any]]) -> list[str]:
        """全量覆盖待办；``status`` 只认 pending/in_progress/done，其余按 pending。落盘规则同笔记本。

        返回上下级写错的说明，没有就是空列表。
        """
        todos = [_todo_from_dict(item) for item in items]
        problems = _clear_broken_links(todos)
        self._notes.todos = todos
        self._save_or_hold()
        return problems

    def document(self) -> dict[str, Any]:
        """导出文件同款结构：``{"long_term_goal": str, "notebook": str, "todos": [待办]}``。"""
        return {
            "long_term_goal": self._notes.long_term_goal,
            "notebook": self._notes.notebook,
            "todos": [todo.document() for todo in self._notes.todos],
        }

    def _load(self, world_id: str) -> WorldNotes:
        path = self._path_for(world_id)
        if not path.exists():
            return WorldNotes()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            notes = WorldNotes(
                long_term_goal=_optional_text(data, "long_term_goal"),
                notebook=str(data.get("notebook", "")),
            )
            notes.todos = [_todo_from_dict(item) for item in data.get("todos", [])]
            return notes
        except (OSError, ValueError, AttributeError):
            logger.warning("笔记文件读不出来，按空的开头：%s", path)
            return WorldNotes()

    def _save_or_hold(self) -> None:
        if self._world_id is not None:
            self._save()
        else:
            self._unassigned = WorldNotes(
                long_term_goal=self._notes.long_term_goal,
                notebook=self._notes.notebook,
                todos=list(self._notes.todos),
            )

    def _save(self) -> None:
        assert self._world_id is not None
        self._directory.mkdir(parents=True, exist_ok=True)
        path = self._path_for(self._world_id)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.document(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(path)

    def _path_for(self, world_id: str) -> Path:
        return self._directory / f"{world_id}.json"
