"""记忆写入工具直测：采纳落库、各驳回原因、玩家解析四条路径、审计落库。

时间用固定时刻的假时钟；本地库用 open_local_store 建在临时目录。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from maicraft.agent.local_tools import LOCAL_TOOL_NAMES, local_tool_definitions
from maicraft.agent.memory_tools import (
    COMMITMENT_CONTENT_MAX_CHARS,
    MEMORY_TOOL_NAMES,
    RULE_CONTENT_MAX_CHARS,
    RULES_MAX_PER_SAVE,
    WORLD_FACTS_MAX_PER_SAVE,
    MemoryTools,
    memory_tool_definitions,
)
from maicraft.storage import LocalStore, open_local_store
from tests.fakes import ScriptedLLM, llm_text, llm_tool_call

from .test_agent import Harness, until

# 测试里当作"现在"的固定时刻
NOW_MS = 1_700_000_000_000


def _tools(store: LocalStore | None, save_id: str = "") -> MemoryTools:
    return MemoryTools(store, get_save_id=lambda: save_id, now_ms=lambda: NOW_MS)


def _milestones(store: LocalStore) -> list[Any]:
    return store.query("SELECT * FROM activity_milestones ORDER BY id")


# ----- 工具定义与本地拦截 -----


def test_memory_tools_are_model_visible_local_tools() -> None:
    assert set(MEMORY_TOOL_NAMES) <= set(LOCAL_TOOL_NAMES)
    defined = [item["function"]["name"] for item in local_tool_definitions()]
    for name in MEMORY_TOOL_NAMES:
        assert defined.count(name) == 1
    assert [item["function"]["name"] for item in memory_tool_definitions()] == list(MEMORY_TOOL_NAMES)


# ----- 玩家卡片：解析四条路径 -----


async def test_set_player_card_accepted_by_current_name(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_player_seen("Steve", NOW_MS, uuid="uuid-steve")
    result = await _tools(store).call("set_player_card", {"player": "Steve", "display_name": "斯蒂夫"})
    assert "已采纳" in result
    cards = store.player_cards_for_names(["Steve"])
    assert cards[0].display_name == "斯蒂夫"
    assert cards[0].note == ""
    rows = _milestones(store)
    assert len(rows) == 1
    assert rows[0]["kind"] == "memory_proposal"
    assert "采纳" in str(rows[0]["summary"])


async def test_set_player_card_accepted_by_former_name(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_player_seen("老名", NOW_MS - 2000, uuid="uuid-1")
    store.record_player_seen("新名", NOW_MS - 1000, uuid="uuid-1")
    result = await _tools(store).call("set_player_card", {"player": "老名", "note": "改过名"})
    assert "已采纳" in result
    assert store.player_cards_for_names(["新名"])[0].note == "改过名"


async def test_set_player_card_accepted_by_placeholder_key(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_player_seen("Carl", NOW_MS)  # 只有名字：占位编号 name:Carl
    result = await _tools(store).call("set_player_card", {"player": "name:Carl", "role": "邻居"})
    assert "已采纳" in result
    cards = store.player_cards_for_names(["Carl"])
    assert cards[0].role == "邻居"
    assert cards[0].uuid == "name:Carl"


async def test_set_player_card_accepted_by_recent_chat_sender(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_chat("in", "Dave", "", "你们好", False, NOW_MS - 1000)
    result = await _tools(store).call("set_player_card", {"player": "Dave", "note": "公屏打过招呼"})
    assert "已采纳" in result
    cards = store.player_cards_for_names(["Dave"])
    assert cards[0].uuid == "name:Dave"
    assert cards[0].name == "Dave"
    assert cards[0].note == "公屏打过招呼"


async def test_set_player_card_rejects_unknown_player(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_chat("in", "旧人", "", "很久以前说的话", False, NOW_MS - 8 * 24 * 60 * 60 * 1000)
    result = await _tools(store).call("set_player_card", {"player": "陌生人", "note": "x"})
    assert "驳回" in result and "不认识" in result
    assert store.player_cards_for_names(["陌生人"])[0].uuid == ""
    assert "驳回" in str(_milestones(store)[0]["summary"])


# ----- 约定 -----


async def test_commitment_accepted_with_verbatim_quote(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_player_seen("Steve", NOW_MS, uuid="uuid-steve")
    store.record_chat("in", "Steve", "uuid-steve", "明天帮我修一下桥呗", False, NOW_MS - 500)
    tools = _tools(store)
    result = await tools.call(
        "record_commitment", {"player": "Steve", "content": "明天帮 Steve 修桥", "quote": "帮我修一下桥呗"}
    )
    assert "已采纳" in result
    open_rows = store.open_commitments()
    assert len(open_rows) == 1 and open_rows[0]["player_uuid"] == "uuid-steve"
    assert len(_milestones(store)) == 1


async def test_commitment_for_everyone_allows_empty_player(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    result = await _tools(store).call("record_commitment", {"content": "进家门先脱装备"})
    assert "已采纳" in result
    assert store.open_commitments()[0]["player_uuid"] == ""


async def test_commitment_rejects_fabricated_quote(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_player_seen("Steve", NOW_MS, uuid="uuid-steve")
    store.record_chat("in", "Steve", "uuid-steve", "明天帮我修一下桥呗", False, NOW_MS - 500)
    result = await _tools(store).call(
        "record_commitment", {"player": "Steve", "content": "送钻石", "quote": "请送我一组钻石"}
    )
    assert "驳回" in result and "引用的原话" in result
    assert not store.open_commitments()


async def test_commitment_rejects_duplicate_content(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    store.record_player_seen("Steve", NOW_MS, uuid="uuid-steve")
    tools = _tools(store)
    await tools.call("record_commitment", {"player": "Steve", "content": "明天 修桥"})
    result = await tools.call("record_commitment", {"player": "Steve", "content": "明天 修桥"})
    assert "驳回" in result and "已有同样的开放约定" in result
    assert len(store.open_commitments()) == 1


async def test_commitment_rejects_overlong_content_and_unknown_player(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    tools = _tools(store)
    result = await tools.call("record_commitment", {"content": "长" * (COMMITMENT_CONTENT_MAX_CHARS + 1)})
    assert "驳回" in result and "改短" in result
    result = await tools.call("record_commitment", {"player": "没人", "content": "约定"})
    assert "驳回" in result and "不认识" in result
    assert not store.open_commitments()


async def test_close_commitment_status_and_reason(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    commitment_id = store.add_commitment("uuid-steve", "修桥", NOW_MS - 1000)
    tools = _tools(store)
    result = await tools.call(
        "record_commitment", {"commitment_id": commitment_id, "status": "怪状态", "reason": "完事"}
    )
    assert "驳回" in result and "status" in result
    result = await tools.call("record_commitment", {"commitment_id": commitment_id, "status": "void"})
    assert "驳回" in result and "reason" in result
    result = await tools.call(
        "record_commitment", {"commitment_id": commitment_id, "status": "closed", "reason": "桥修好了"}
    )
    assert "已采纳" in result
    row = store.query("SELECT * FROM commitments WHERE id = ?", (commitment_id,))[0]
    assert row["status"] == "closed" and row["closed_at_ms"] == NOW_MS
    result = await tools.call(
        "record_commitment", {"commitment_id": commitment_id, "status": "closed", "reason": "再关一次"}
    )
    assert "驳回" in result and "开放约定" in result


async def test_close_commitment_falls_back_to_remote_when_missing_locally(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    calls: list[tuple[int, str, str]] = []

    async def fake_resolve(anchor_id: int, status: str, reason: str) -> bool:
        calls.append((anchor_id, status, reason))
        return anchor_id == 88

    tools = MemoryTools(
        store,
        get_save_id=lambda: "save-1",
        now_ms=lambda: NOW_MS,
        resolve_remote_commitment=fake_resolve,
    )
    ok_reply = await tools.call(
        "record_commitment", {"commitment_id": 88, "status": "closed", "reason": "已经在服里兑现"}
    )
    assert "已采纳" in ok_reply and "同步 MaiGO" in ok_reply
    assert calls == [(88, "closed", "已经在服里兑现")]
    assert "88" in str(_milestones(store)[0]["summary"])

    fail_reply = await tools.call("record_commitment", {"commitment_id": 89, "status": "void", "reason": "不存在"})
    assert "驳回" in fail_reply and "没有编号 89" in fail_reply


# ----- 规矩与世界事实 -----


async def test_rule_requires_save_id_and_enforces_limits(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    tools = _tools(store, save_id="")
    result = await tools.call("add_rule", {"content": "进屋换鞋"})
    assert "驳回" in result and "存档" in result
    tools = _tools(store, save_id="save-1")
    result = await tools.call("add_rule", {"content": "长" * (RULE_CONTENT_MAX_CHARS + 1)})
    assert "驳回" in result and "改短" in result
    result = await tools.call("add_rule", {"content": "进屋换鞋"})
    assert "已采纳" in result
    result = await tools.call("add_rule", {"content": "进屋 换鞋"})
    assert "驳回" in result and "已有同样的规矩" in result
    for index in range(RULES_MAX_PER_SAVE - 1):
        assert "已采纳" in await tools.call("add_rule", {"content": f"规矩第 {index + 2} 条"})
    assert store.rules_for("save-1").__len__() == RULES_MAX_PER_SAVE
    result = await tools.call("add_rule", {"content": "再记一条"})
    assert "驳回" in result and "先删" in result
    assert len(store.rules_for("save-2")) == 0  # 上限按存档分账
    assert all("memory_proposal" == str(row["kind"]) for row in _milestones(store))


async def test_world_fact_limit_per_save(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    tools = _tools(store, save_id="save-1")
    for index in range(WORLD_FACTS_MAX_PER_SAVE):
        assert "已采纳" in await tools.call("add_world_fact", {"content": f"事实第 {index + 1} 条"})
    result = await tools.call("add_world_fact", {"content": "再来一条"})
    assert "驳回" in result and "30 条上限" in result
    assert len(store.world_facts_for("save-1")) == WORLD_FACTS_MAX_PER_SAVE


# ----- 降级与主循环接线 -----


async def test_all_writes_rejected_without_store(tmp_path: Path) -> None:
    tools = _tools(None, save_id="save-1")
    for call in (
        lambda: tools.call("set_player_card", {"player": "Steve", "note": "x"}),
        lambda: tools.call("record_commitment", {"content": "x"}),
        lambda: tools.call("add_rule", {"content": "x"}),
        lambda: tools.call("add_world_fact", {"content": "x"}),
    ):
        assert "本地数据库不可用" in await call()


async def test_memory_write_executes_locally_and_never_reaches_mod(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")

    async def run_one_turn() -> None:
        pass

    script: list[Any] = [
        llm_tool_call("record_commitment", {"content": "一起修出生点的桥"}, "call-mem"),
        llm_text("记好了。"),
    ]
    harness = Harness(tmp_path, store=store, llm=ScriptedLLM(script))
    harness.start()
    try:
        await until(lambda: harness.llm.call_count >= 2)
        # 没有转发给 mod：mod 收到的调用里没有这个本地工具
        assert all(name != "record_commitment" for name, _arguments in harness.mod.calls)
        assert len(store.open_commitments()) == 1
        assert "memory_proposal" in {str(row["kind"]) for row in _milestones(store)}
    finally:
        await harness.stop()
