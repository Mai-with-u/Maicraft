"""本地工具直测：笔记读写、读技能、按编号取回收起的结果、查记忆。"""

from __future__ import annotations

from pathlib import Path

from maicraft.agent.context import ContextStore
from maicraft.agent.local_tools import LOCAL_TOOL_NAMES, LocalTools, local_tool_definitions
from maicraft.agent.memory_tools import MemoryTools
from maicraft.agent.notes import Notes
from maicraft.agent.recall import LocalRecallSource, RecallSearch
from maicraft.agent.skills import SkillCatalog
from tests.fakes import FakeMod, FakeModEndpoint


def _tools(tmp_path: Path, store: object | None = None) -> LocalTools:
    notes = Notes(tmp_path / "notes")
    catalog = SkillCatalog(FakeModEndpoint(FakeMod()))
    recall = RecallSearch([LocalRecallSource(store)], now_ms=lambda: 1_000_000_000_000)
    memory = MemoryTools(None, get_save_id=lambda: "", now_ms=lambda: 1_000_000_000_000)
    return LocalTools(notes, catalog, ContextStore(), recall, memory)


def test_local_tool_definitions_names_and_parameters() -> None:
    definitions = local_tool_definitions()
    assert [item["function"]["name"] for item in definitions] == list(LOCAL_TOOL_NAMES)
    notes = definitions[0]["function"]["parameters"]["properties"]
    assert notes["notebook"]["type"] == ["string", "null"]
    assert notes["todos"]["type"] == ["array", "null"]
    assert notes["long_term_goal"]["type"] == ["string", "null"]
    assert notes["todos"]["items"]["required"] == ["content", "status"]
    assert {"id", "parent", "reason", "done_when"} <= set(notes["todos"]["items"]["properties"])
    assert "换存档后是另一份" in definitions[0]["function"]["description"]
    leave_def = next(item for item in definitions if item["function"]["name"] == "leave_game")
    assert "退出 Minecraft 服务器" in leave_def["function"]["description"]
    assert "等待而不是下线" in leave_def["function"]["description"]
    for item in definitions:
        assert item["type"] == "function"
        assert item["function"]["parameters"]["type"] == "object"


async def test_notes_read_returns_document_json(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    result = await tools.call("notes", {})
    assert '"notebook":""' in result.replace(" ", "")
    assert '"todos":[]' in result.replace(" ", "")


async def test_notes_write_overrides_and_invalid_status_falls_back(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    await tools.call("notes", {"notebook": "家里的坐标", "todos": [{"content": "挖矿", "status": "in_progress"}]})
    result = await tools.call("notes", {})
    assert "家里的坐标" in result
    assert '"status":"in_progress"' in result.replace(" ", "")
    await tools.call("notes", {"todos": [{"content": "回家", "status": "怪状态"}]})
    result = await tools.call("notes", {})
    assert "家里的坐标" in result  # 只给 todos 时笔记本不动
    assert '"status":"pending"' in result.replace(" ", "")


async def test_read_skill_needs_refreshed_catalog(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    # 目录还没刷新时找不到技能，返回说明文字
    assert "没有名为" in await tools.call("read_skill", {"name": "survival-opening"})


async def test_read_skill_returns_text(tmp_path: Path) -> None:
    notes = Notes(tmp_path / "notes")
    catalog = SkillCatalog(FakeModEndpoint(FakeMod()))
    await catalog.refresh()
    tools = LocalTools(
        notes,
        catalog,
        ContextStore(),
        RecallSearch([LocalRecallSource(None)], now_ms=lambda: 1_000_000_000_000),
        MemoryTools(None, get_save_id=lambda: "", now_ms=lambda: 1_000_000_000_000),
    )
    result = await tools.call("read_skill", {"name": "survival-opening"})
    assert "生存开局" in result
    assert "没有名为" in await tools.call("read_skill", {"name": "nope"})


async def test_retrieve_returns_kept_text_or_explanation(tmp_path: Path) -> None:
    store = ContextStore()
    notes = Notes(tmp_path / "notes")
    recall = RecallSearch([LocalRecallSource(None)], now_ms=lambda: 1_000_000_000_000)
    tools = LocalTools(
        notes,
        SkillCatalog(FakeModEndpoint(FakeMod())),
        store,
        recall,
        MemoryTools(None, get_save_id=lambda: "", now_ms=lambda: 1_000_000_000_000),
    )
    long_text = "很长" * 20000
    handle = store.keep("observe", {}, long_text, call_id="call-1")
    assert handle == "r1"
    assert await tools.call("retrieve", {"handle": "r1"}) == long_text
    assert "没有编号为 r9" in await tools.call("retrieve", {"handle": "r9"})


async def test_unknown_tool_name_gets_explanation(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    assert "没有名为 write_file 的本地工具" in await tools.call("write_file", {})


async def test_leave_game_invokes_callback_with_reason_and_farewell(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    async def on_leave(reason: str, farewell: str) -> str:
        calls.append((reason, farewell))
        return f"已下线：{reason}"

    notes = Notes(tmp_path / "notes")
    tools = LocalTools(
        notes,
        SkillCatalog(FakeModEndpoint(FakeMod())),
        ContextStore(),
        RecallSearch([LocalRecallSource(None)], now_ms=lambda: 1_000_000_000_000),
        MemoryTools(None, get_save_id=lambda: "", now_ms=lambda: 1_000_000_000_000),
        on_leave_game=on_leave,
    )
    reply = await tools.call("leave_game", {"reason": "挖够铁矿先歇会", "farewell": "我先下啦"})
    assert reply == "已下线：挖够铁矿先歇会"
    assert calls == [("挖够铁矿先歇会", "我先下啦")]

    # 未接线回调时给出可读提示，不抛异常
    disabled = _tools(tmp_path)
    assert "不支持主动下线" in await disabled.call("leave_game", {"reason": "累了"})


async def test_relay_to_group_invokes_callback_then_cooldown(tmp_path: Path) -> None:
    calls: list[str] = []
    now = {"ms": 1_000_000_000_000}

    async def on_relay(content: str) -> bool:
        calls.append(content)
        return True

    notes = Notes(tmp_path / "notes")
    tools = LocalTools(
        notes,
        SkillCatalog(FakeModEndpoint(FakeMod())),
        ContextStore(),
        RecallSearch([LocalRecallSource(None)], now_ms=lambda: 1_000_000_000_000),
        MemoryTools(None, get_save_id=lambda: "", now_ms=lambda: 1_000_000_000_000),
        on_relay_to_group=on_relay,
        now_ms=lambda: now["ms"],
    )
    reply = await tools.call(
        "relay_to_group", {"content": "我被墙挡住了，谁来帮我往电解分离器倒桶水？机器在 -356,65,52"}
    )
    assert "已把这句话转达到群里" in reply
    assert calls == ["我被墙挡住了，谁来帮我往电解分离器倒桶水？机器在 -356,65,52"]

    # 冷却期内再调被挡，回调不再触发
    reply = await tools.call("relay_to_group", {"content": "再发一句"})
    assert "先等约" in reply
    assert len(calls) == 1

    # 冷却期过后恢复可用
    now["ms"] += 31 * 60_000
    assert "已把这句话转达到群里" in await tools.call("relay_to_group", {"content": "全自动烧烤机完工了"})
    assert len(calls) == 2


async def test_relay_to_group_failure_and_empty_content(tmp_path: Path) -> None:
    async def on_relay(content: str) -> bool:
        return False

    notes = Notes(tmp_path / "notes")
    tools = LocalTools(
        notes,
        SkillCatalog(FakeModEndpoint(FakeMod())),
        ContextStore(),
        RecallSearch([LocalRecallSource(None)], now_ms=lambda: 1_000_000_000_000),
        MemoryTools(None, get_save_id=lambda: "", now_ms=lambda: 1_000_000_000_000),
        on_relay_to_group=on_relay,
        now_ms=lambda: 1_000_000_000_000,
    )
    # 转达失败给可读提示，让模型改走公屏
    assert "没能转达到群里" in await tools.call("relay_to_group", {"content": "帮我一下"})
    # 空内容直接拒
    assert "content" in await tools.call("relay_to_group", {"content": "  "})


async def test_relay_to_group_without_callback_explains(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    assert "没有接通群聊转达" in await tools.call("relay_to_group", {"content": "在吗"})


async def test_notes_long_term_goal_is_kept_until_replaced(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    await tools.call("notes", {"long_term_goal": "建一座灯塔"})
    result = await tools.call("notes", {"notebook": "随手记", "long_term_goal": None})
    assert "建一座灯塔" in result
    assert "建一座灯塔" not in await tools.call("notes", {"long_term_goal": ""})


async def test_notes_reports_todo_links_it_could_not_follow(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    tree = [{"content": "建灯塔", "status": "pending", "id": "塔"}, {"content": "烧玻璃", "status": "pending"}]
    assert "上下级没接上" not in await tools.call("notes", {"todos": tree})
    tree[1]["parent"] = "灯塔"
    result = await tools.call("notes", {"todos": tree})
    assert "上下级没接上" in result
    assert "「烧玻璃」的上级「灯塔」不在待办里" in result
