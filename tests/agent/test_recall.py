"""recall 查记忆的直测：关键词、玩家、时间窗、上限、去重、空结果与库不可用降级。"""

from __future__ import annotations

from pathlib import Path

from maicraft.agent.recall import LocalRecallSource, RecallSearch, recall_tool_definition
from maicraft.storage import open_local_store

# 测试里的"现在"：2023-11-14 22:13 附近的一个毫秒时刻
NOW_MS = 1_700_000_000_000
_DAY_MS = 24 * 60 * 60 * 1000


async def _search(store_path: Path, arguments: dict, *, now_ms: int = NOW_MS) -> str:
    source = LocalRecallSource(open_local_store(store_path))
    search = RecallSearch([source], now_ms=lambda: now_ms)
    return await search.run(arguments)


def test_tool_definition_requires_query_and_lists_optional_parameters() -> None:
    definition = recall_tool_definition()
    assert definition["function"]["name"] == "recall"
    properties = definition["function"]["parameters"]["properties"]
    assert definition["function"]["parameters"]["required"] == ["query"]
    assert set(properties) == {"query", "player", "days", "limit"}


async def test_keyword_searches_across_tables_sorted_newest_first(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_chat("in", "Steve", "uuid-steve", "我在找钻石", False, NOW_MS - 1000)
    store.record_milestone("milestone", "帮 Steve 找到了钻石", NOW_MS - 500)
    store.record_goal_start(7, "maicraft:gather", "挖点钻石备用", NOW_MS - 2000)
    store.record_goal_end(7, NOW_MS - 1500, "done", "挖到了 3 颗钻石")
    store.add_commitment("uuid-alex", "答应 Alex 送他一颗钻石", NOW_MS - 300)
    store.add_rule("save-1", "钻石矿归 Steve 先挑", NOW_MS - 100)
    store.add_world_fact("save-1", "村口铁匠铺箱子里有钻石", NOW_MS - 200)
    store.close()

    text = await _search(tmp_path / "maicraft.db", {"query": "钻石"})
    assert "查到 6 条" in text
    # 每条带来源与时间，且整体时间新到旧
    assert "[要事]" in text and "[聊天]" in text and "[目标]" in text
    assert "[约定]" in text and "[规矩]" in text and "[世界事实]" in text
    positions = [text.index(f"[{source}]") for source in ("规矩", "世界事实", "约定", "要事")]
    assert positions == sorted(positions)


async def test_keyword_requires_every_word(tmp_path: Path) -> None:
    path = tmp_path / "maicraft.db"
    store = open_local_store(path)
    store.record_chat("in", "Steve", "uuid-steve", "我去挖钻石", False, NOW_MS)
    store.record_chat("in", "Alex", "uuid-alex", "我去挖铁矿", False, NOW_MS)
    store.close()

    text = await _search(path, {"query": "挖 钻石"})
    assert "查到 1 条" in text and "钻石" in text
    assert "铁矿" not in text


async def test_player_filter_by_former_name_includes_card_chats_and_commitments(tmp_path: Path) -> None:
    path = tmp_path / "maicraft.db"
    store = open_local_store(path)
    # Steve 曾用名 OldSteve：先用旧名进服，改名后再说一句话
    store.record_player_seen("OldSteve", NOW_MS - 3 * _DAY_MS, uuid="uuid-steve")
    store.record_player_seen("Steve", NOW_MS - _DAY_MS, uuid="uuid-steve")
    store.record_chat("in", "Steve", "uuid-steve", "家在哪", False, NOW_MS - 500)
    store.record_chat("in", "Alex", "uuid-alex", "别理他", False, NOW_MS - 400)
    store.add_commitment("uuid-steve", "帮他修屋顶", NOW_MS - 300)
    store.close()

    text = await _search(path, {"query": "家", "player": "OldSteve"})
    assert "[聊天]" in text and "家在哪" in text
    assert "[玩家名册]" in text and "曾用名 OldSteve" in text
    assert "别理他" not in text and "Alex" not in text
    commitment = await _search(path, {"query": "修屋顶", "player": "OldSteve"})
    assert "[约定]" in commitment and "帮他修屋顶" in commitment


async def test_player_filter_by_uuid_and_unknown_player(tmp_path: Path) -> None:
    path = tmp_path / "maicraft.db"
    store = open_local_store(path)
    store.record_player_seen("Steve", NOW_MS, uuid="uuid-steve")
    store.record_chat("in", "Steve", "uuid-steve", "你好", False, NOW_MS - 100)
    store.close()

    by_uuid = await _search(path, {"query": "你好", "player": "uuid-steve"})
    assert "[聊天]" in by_uuid
    unknown = await _search(path, {"query": "你好", "player": "没有这人"})
    assert "没查到" in unknown


async def test_days_window_and_limit(tmp_path: Path) -> None:
    path = tmp_path / "maicraft.db"
    store = open_local_store(path)
    for index in range(5):
        store.record_milestone("milestone", f"第 {index} 次送钻石", NOW_MS - index * _DAY_MS - 1000)
    # 十天前的一条，三天窗口里不该出现
    store.record_milestone("milestone", "更早的钻石交易", NOW_MS - 10 * _DAY_MS)
    store.close()

    windowed = await _search(path, {"query": "钻石", "days": 3})
    assert "查到 3 条" in windowed
    assert "更早的钻石交易" not in windowed

    limited = await _search(path, {"query": "钻石", "limit": 2})
    assert "查到 2 条" in limited


async def test_empty_query_argument_and_empty_result_messages(tmp_path: Path) -> None:
    path = tmp_path / "maicraft.db"
    assert "需要参数 query" in await _search(path, {})
    assert "没查到相关记忆" in await _search(path, {"query": "完全不存在的词"})


async def test_store_unavailable_degrades_to_notice(tmp_path: Path) -> None:
    search = RecallSearch([LocalRecallSource(None)], now_ms=lambda: NOW_MS)
    assert "记忆查询暂不可用" in await search.run({"query": "钻石"})


async def test_query_error_degrades_to_notice_and_does_not_raise(tmp_path: Path) -> None:
    path = tmp_path / "maicraft.db"
    store = open_local_store(path)
    store.close()  # 关掉的连接一查就抛 sqlite3.Error

    source = LocalRecallSource(store)
    search = RecallSearch([source], now_ms=lambda: NOW_MS)
    assert "记忆查询暂不可用" in await search.run({"query": "钻石"})


async def test_extra_source_hits_merge_with_local_and_sort_by_time(tmp_path: Path) -> None:
    from maicraft.agent.recall import RecallHit
    from tests.fakes import FakeRecallSource

    path = tmp_path / "maicraft.db"
    store = open_local_store(path)
    store.record_milestone("goal", "本地挖到钻石", 1_699_000_000_000)
    store.close()
    extra = FakeRecallSource(
        [RecallHit(source="MaiGO", at_ms=1_698_000_000_000, text="MaiGO 的钻石旧事", identity=("maigo", 7))]
    )
    search = RecallSearch([LocalRecallSource(open_local_store(path)), extra], now_ms=lambda: NOW_MS)

    text = await search.run({"query": "钻石"})

    assert "[本地]" not in text
    assert "[要事]" in text and "本地挖到钻石" in text
    assert "[MaiGO]" in text and "MaiGO 的钻石旧事" in text
    # 按时间新到旧：本地的在前
    assert text.index("本地挖到钻石") < text.index("MaiGO 的钻石旧事")
    # 参数透传给每一路来源
    assert extra.queries == [("钻石", "", None, 20)]


async def test_broken_extra_source_skipped_local_results_still_come_back(tmp_path: Path) -> None:
    from tests.fakes import FakeRecallSource

    path = tmp_path / "maicraft.db"
    store = open_local_store(path)
    store.record_milestone("goal", "本地挖到钻石", 1_699_000_000_000)
    store.close()
    extra = FakeRecallSource(error=RuntimeError("MaiGO 炸了"))
    search = RecallSearch([LocalRecallSource(open_local_store(path)), extra], now_ms=lambda: NOW_MS)

    text = await search.run({"query": "钻石"})

    assert "本地挖到钻石" in text
    assert "记忆查询暂不可用" not in text
