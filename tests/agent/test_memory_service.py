"""本地记忆服务直测：context 的拼装顺序与上限截断、在服玩家卡优先、report_event 落库。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from maicraft.agent.memory_service import DisabledMemoryService, LocalMemoryService
from maicraft.storage import open_local_store

SAVE_ID = "0123456789abcdef"


def make_service(tmp_path: Path, *, max_chars: int = 1500) -> LocalMemoryService:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    return LocalMemoryService(store, max_chars=max_chars)


def test_empty_store_returns_empty_context_without_online_names(tmp_path: Path) -> None:
    service = make_service(tmp_path)

    async def main() -> None:
        context = await service.context()
        assert context.stable_brief == ""
        assert context.live_context == ""

    asyncio.run(main())


def test_unknown_online_player_gets_name_only_card(tmp_path: Path) -> None:
    service = make_service(tmp_path)

    async def main() -> None:
        context = await service.context(presence_names=("Steve",), save_id=SAVE_ID)
        assert context.live_context == "现在在服的玩家：\n- Steve"
        assert context.stable_brief == ""

    asyncio.run(main())


def test_context_sections_in_order_with_online_cards_first(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    store.record_player_seen("Steve", 1700000000000, uuid="uuid-1")
    store.set_player_card("uuid-1", display_name="斯蒂夫", note="常一起建房子")
    commitment = store.add_commitment("uuid-1", "帮我留一组铁锭", 1700000000000)
    store.close_commitment(commitment, "closed", 1700000010000)
    store.add_commitment("uuid-2", "下次一起打龙", 1700000020000)
    store.add_rule(SAVE_ID, "别动上锁的箱子", 1700000030000)
    store.add_rule("另一个存档", "不相关规矩", 1700000030000)
    store.record_milestone("milestone", "盖好了房子", 1700000040000)
    store.record_chat("in", "Steve", "uuid-1", "晚上见", False, 1700000050000)
    service = LocalMemoryService(store, max_chars=1500)

    async def main() -> None:
        context = await service.context(presence_names=("Steve", "Newcomer"), save_id=SAVE_ID)
        assert "现在在服的玩家" in context.live_context
        assert "斯蒂夫" in context.live_context
        assert "常一起建房子" in context.live_context
        assert "Newcomer" in context.live_context  # 名册里没有的在线玩家也有只有名字的一行
        assert context.stable_brief.index("还开放的约定") < context.stable_brief.index("这服交代的规矩")
        assert context.stable_brief.index("这服交代的规矩") < context.stable_brief.index("最近发生的事")
        assert "下次一起打龙" in context.stable_brief
        assert "不相关规矩" not in context.stable_brief  # 规矩按存档区分
        assert "盖好了房子" in context.stable_brief
        assert "晚上见" in context.stable_brief
        # 已关闭的约定不出现
        assert "帮我留一组铁锭" not in context.stable_brief

    asyncio.run(main())
    store.close()


def test_context_truncated_to_max_chars(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    store.record_player_seen("Steve", 1700000000000, uuid="uuid-1")
    store.set_player_card("uuid-1", note="备注" * 40)
    store.add_commitment("uuid-2", "约定" * 40, 1700000000000)
    store.add_rule(SAVE_ID, "规矩" * 40, 1700000000000)
    store.record_milestone("milestone", "要事" * 40, 1700000000000)
    service = LocalMemoryService(store, max_chars=200)

    async def main() -> None:
        context = await service.context(presence_names=("Steve",), save_id=SAVE_ID)
        total = len(context.live_context) + len(context.stable_brief)
        assert total <= 200
        assert total > 0
        # 玩家卡在最前，优先保留
        assert context.live_context.startswith("现在在服的玩家")
        # 后面的段落被截断
        assert "要事" not in context.stable_brief

    asyncio.run(main())
    store.close()


def test_context_without_save_id_skips_rules(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    store.add_rule(SAVE_ID, "别动上锁的箱子", 1700000000000)
    service = LocalMemoryService(store)

    async def main() -> None:
        context = await service.context()
        assert context.stable_brief == ""

    asyncio.run(main())
    store.close()


def test_report_event_writes_milestone_and_touches_player(tmp_path: Path) -> None:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    store.record_player_seen("Steve", 1000, uuid="uuid-1")
    service = LocalMemoryService(store, wall_now_ms=lambda: 9000)

    async def main() -> None:
        await service.report_event("milestone", "第一次挖到钻石", occurred_at_ms=5000)
        await service.report_event("speech", "打过招呼", player_uuid="uuid-1")

    asyncio.run(main())
    milestones = store.query("SELECT * FROM activity_milestones")
    assert len(milestones) == 2
    assert milestones[1]["occurred_at_ms"] == 9000  # 没给时刻的用墙钟
    row = store.query("SELECT * FROM players")[0]
    assert row["last_seen_ms"] == 9000
    store.close()


def test_disabled_service_still_works() -> None:
    service = DisabledMemoryService()

    async def main() -> None:
        context = await service.context(presence_names=("Steve",), save_id="abc")
        assert context.stable_brief == ""
        assert context.live_context == ""
        assert await service.report_event("speech", "说了一句话") is None

    asyncio.run(main())
