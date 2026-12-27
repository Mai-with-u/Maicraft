"""长期目标、笔记与待办直测：落盘与读回、换存档隔离、没归属的内容归第一个存档、上下级、截断与坏文件。"""

from __future__ import annotations

import json
from typing import Any

from maicraft.agent.notes import MAX_LONG_TERM_GOAL_CHARS, MAX_NOTEBOOK_CHARS, Notes


def _read_file(directory: Any, world_id: str) -> dict[str, Any]:
    return json.loads((directory / f"{world_id}.json").read_text(encoding="utf-8"))


def test_save_and_reload(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.use_world("a" * 64)
    notes.set_notebook("家在出生点附近")
    notes.set_todos(
        [
            {"content": "挖三组铁", "status": "in_progress"},
            {"content": "造一张床", "status": "done"},
        ]
    )
    assert notes.world_id == "a" * 64
    assert _read_file(tmp_path, "a" * 64) == {
        "long_term_goal": "",
        "notebook": "家在出生点附近",
        "todos": [
            {"content": "挖三组铁", "status": "in_progress"},
            {"content": "造一张床", "status": "done"},
        ],
    }

    reloaded = Notes(tmp_path)
    reloaded.use_world("a" * 64)
    assert reloaded.current().notebook == "家在出生点附近"
    assert [t.content for t in reloaded.current().todos] == ["挖三组铁", "造一张床"]
    assert [t.status for t in reloaded.current().todos] == ["in_progress", "done"]


def test_worlds_are_isolated(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.use_world("a" * 64)
    notes.set_notebook("存档甲的笔记")
    notes.use_world("b" * 64)
    notes.set_notebook("存档乙的笔记")
    assert notes.current().notebook == "存档乙的笔记"

    notes.use_world("a" * 64)
    assert notes.current().notebook == "存档甲的笔记"
    assert _read_file(tmp_path, "a" * 64)["notebook"] == "存档甲的笔记"
    assert _read_file(tmp_path, "b" * 64)["notebook"] == "存档乙的笔记"


def test_unassigned_content_belongs_to_first_world(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.set_notebook("还没认出存档就写下的")
    notes.set_todos([{"content": "问主人去哪"}])
    assert _read_file_names(tmp_path) == []

    notes.use_world("a" * 64)
    assert notes.current().notebook == "还没认出存档就写下的"
    assert [t.content for t in notes.current().todos] == ["问主人去哪"]
    assert _read_file_names(tmp_path) == [f"{'a' * 64}.json"]

    # 归属之后切走再回来，内容跟着存档走，不再二次合并
    notes.set_notebook("存档甲的笔记")
    notes.use_world("b" * 64)
    notes.use_world("a" * 64)
    assert notes.current().notebook == "存档甲的笔记"


def _read_file_names(directory: Any) -> list[str]:
    return sorted(p.name for p in directory.glob("*.json"))


def test_set_todos_rejects_unknown_status(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.use_world("a" * 64)
    notes.set_todos([{"content": "挖矿", "status": "someday"}])
    assert notes.current().todos[0].status == "pending"


def test_notebook_truncated(tmp_path) -> None:
    notes = Notes(tmp_path, max_notebook_chars=10)
    notes.use_world("a" * 64)
    notes.set_notebook("字" * (MAX_NOTEBOOK_CHARS + 5))
    assert len(notes.current().notebook) == 10
    assert _read_file(tmp_path, "a" * 64)["notebook"] == "字" * 10


def test_broken_file_starts_empty(tmp_path) -> None:
    (tmp_path / "a.json").write_text("{不是 JSON", encoding="utf-8")
    notes = Notes(tmp_path)
    notes.use_world("a")
    assert notes.current().notebook == ""
    assert notes.current().todos == []


def test_document_export(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.use_world("a" * 64)
    notes.set_notebook("笔记")
    notes.set_todos([{"content": "挖矿"}])
    assert notes.document() == {
        "long_term_goal": "",
        "notebook": "笔记",
        "todos": [{"content": "挖矿", "status": "pending"}],
    }


def test_long_term_goal_belongs_to_one_world(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.set_long_term_goal("在海边建一座灯塔")
    # 旧版笔记文件没有长期目标，照常读出；认出存档前定的长期目标归它
    (tmp_path / "a.json").write_text('{"notebook": "以前的笔记", "todos": []}', encoding="utf-8")
    notes.use_world("a")
    assert (notes.current().long_term_goal, notes.current().notebook) == ("在海边建一座灯塔", "以前的笔记")

    notes.use_world("b")
    assert notes.current().long_term_goal == ""

    reloaded = Notes(tmp_path)
    reloaded.use_world("a")
    assert reloaded.current().long_term_goal == "在海边建一座灯塔"
    reloaded.set_long_term_goal("")
    assert _read_file(tmp_path, "a")["long_term_goal"] == ""


def test_saved_long_term_goal_wins_over_one_set_before_the_world_is_known(tmp_path) -> None:
    before = Notes(tmp_path)
    before.use_world("a")
    before.set_long_term_goal("在海边建一座灯塔")
    restarted = Notes(tmp_path)
    restarted.set_long_term_goal("在山上盖木屋")
    restarted.use_world("a")
    assert restarted.current().long_term_goal == "在海边建一座灯塔"


def test_long_term_goal_truncated(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.set_long_term_goal("字" * (MAX_LONG_TERM_GOAL_CHARS + 5))
    assert len(notes.current().long_term_goal) == MAX_LONG_TERM_GOAL_CHARS


def test_todo_tree_survives_reload(tmp_path) -> None:
    todos = [
        {"content": "建灯塔", "status": "in_progress", "id": "塔", "reason": "晚上回家找得到路"},
        {"content": "烧一组玻璃", "status": "pending", "parent": "塔", "done_when": "背包里有 64 块玻璃"},
    ]
    notes = Notes(tmp_path)
    notes.use_world("a")
    assert notes.set_todos(todos) == []

    reloaded = Notes(tmp_path)
    reloaded.use_world("a")
    assert reloaded.document()["todos"] == todos


def test_broken_links_are_cleared_and_explained(tmp_path) -> None:
    notes = Notes(tmp_path)
    problems = notes.set_todos(
        [
            {"content": "甲", "id": "1", "parent": "2"},
            {"content": "乙", "id": "2", "parent": "1"},
            {"content": "丙", "id": "2", "parent": "1"},
            {"content": "丁", "parent": "没有这条"},
            {"content": "戊", "id": "5", "parent": "5"},
            {"content": "己", "id": None, "parent": None},
        ]
    )
    todos = notes.current().todos
    # 甲乙互为上级时只断开一处，内容一条不丢
    assert [(todo.content, todo.id, todo.parent) for todo in todos] == [
        ("甲", "1", ""),
        ("乙", "2", "1"),
        ("丙", "", "1"),
        ("丁", "", ""),
        ("戊", "5", ""),
        ("己", "", ""),
    ]
    assert len(problems) == 4
    assert any("「丙」" in problem and "都算在「乙」下面" in problem for problem in problems)
    for content in ("甲", "丙", "丁", "戊"):
        assert any(f"「{content}」" in problem for problem in problems)


def test_numeric_todo_ids_link_up(tmp_path) -> None:
    notes = Notes(tmp_path)
    assert notes.set_todos([{"content": "建灯塔", "id": 1}, {"content": "烧玻璃", "parent": 1}]) == []
    assert [(todo.id, todo.parent) for todo in notes.current().todos] == [("1", ""), ("", "1")]


def test_todo_below_a_loop_keeps_its_parent(tmp_path) -> None:
    notes = Notes(tmp_path)
    notes.set_todos(
        [
            {"content": "小步", "parent": "1"},
            {"content": "甲", "id": "1", "parent": "2"},
            {"content": "乙", "id": "2", "parent": "1"},
        ]
    )
    assert [todo.parent for todo in notes.current().todos] == ["1", "", "1"]
