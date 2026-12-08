"""本地 SQLite 存储直测：迁移 v1 建表、严格加一、各表写入查询、玩家改名合并。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from maicraft.storage import LocalStore, open_local_store


def make_store(tmp_path: Path) -> LocalStore:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    return store


def test_open_creates_all_tables_and_indexes(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    names = {row["name"] for row in store.query("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}
    for expected in (
        "schema_migrations",
        "activity_sessions",
        "activity_chat",
        "activity_goals",
        "activity_milestones",
        "activity_usage",
        "activity_llm_calls",
        "players",
        "commitments",
        "rules",
        "world_facts",
        "idx_activity_chat_at",
        "idx_activity_goals_goal",
        "idx_activity_milestones_at",
        "idx_activity_usage_at",
        "idx_activity_llm_calls_at",
        "idx_activity_llm_calls_profile",
        "idx_activity_llm_calls_model",
        "idx_players_name",
        "idx_commitments_status",
        "idx_rules_save",
        "idx_world_facts_save",
        "import_sources",
    ):
        assert expected in names
    versions = [row["version"] for row in store.query("SELECT version FROM schema_migrations ORDER BY version")]
    assert versions == [1, 2, 3]
    store.close()


def test_open_twice_is_idempotent(tmp_path: Path) -> None:
    first = make_store(tmp_path)
    first.record_session_start(1000)
    first.close()
    second = make_store(tmp_path)
    rows = second.query("SELECT * FROM activity_sessions")
    assert len(rows) == 1
    second.close()


def test_reopen_rejects_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "maicraft.db"
    store = make_store(tmp_path)
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO schema_migrations(version, applied_at_ms) VALUES (?, ?)", (99, 0))
    conn.commit()
    conn.close()
    assert open_local_store(path) is None


def test_session_start_end_roundtrip(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    session_id = store.record_session_start(1000)
    store.record_session_end(session_id, 2000, "mod 让角色下线（时段结束或达到单趟上限）")
    row = store.query("SELECT * FROM activity_sessions")[0]
    assert row["started_at_ms"] == 1000
    assert row["ended_at_ms"] == 2000
    assert row["end_reason"] == "mod 让角色下线（时段结束或达到单趟上限）"
    # 再补一次结束不改已结束的行
    store.record_session_end(session_id, 3000, "又记一次")
    row = store.query("SELECT * FROM activity_sessions")[0]
    assert row["ended_at_ms"] == 2000
    store.close()


def test_chat_write_and_recent_query(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.record_chat("in", "Steve", "uuid-1", "你好", False, 1000)
    store.record_chat("out", "", "", "你好呀", False, 2000)
    store.record_chat("in", "Alex", "uuid-2", "悄悄话", True, 3000)
    recent = store.recent_chat(10)
    assert [str(row["text"]) for row in recent] == ["悄悄话", "你好呀", "你好"]
    inbound = store.recent_chat(10, direction="in")
    assert [str(row["sender_name"]) for row in inbound] == ["Alex", "Steve"]
    assert [int(row["private"]) for row in inbound] == [1, 0]
    before = store.recent_chat(10, before_ms=3000)
    assert [str(row["text"]) for row in before] == ["你好呀", "你好"]
    store.close()


def test_goal_start_end_roundtrip(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.record_goal_start(7, "maicraft:gather", "砍木头", 1000)
    # 同一目标重复记开始不重复建行
    store.record_goal_start(7, "maicraft:gather", "砍木头", 1100)
    store.record_goal_end(7, 2000, "done", "砍了 5 块原木")
    rows = store.query("SELECT * FROM activity_goals")
    assert len(rows) == 1
    assert rows[0]["started_at_ms"] == 1000
    assert rows[0]["ended_at_ms"] == 2000
    assert rows[0]["result_status"] == "done"
    # 没有在跑的行时结束不动任何行
    store.record_goal_end(99, 3000, "done", "没有这目标")
    assert len(store.query("SELECT * FROM activity_goals")) == 1
    store.close()


def test_milestones_and_usage(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.record_milestone("milestone", "第一次挖到钻石", 3000)
    store.record_milestone("milestone", "盖好了房子", 1000)
    store.record_usage("gpt-4o-mini", 100, 20, 120, 4000)
    recent = store.recent_milestones(1)
    assert [str(row["summary"]) for row in recent] == ["第一次挖到钻石"]
    older = store.recent_milestones(10, before_ms=3000)
    assert [str(row["summary"]) for row in older] == ["盖好了房子"]
    usage = store.query("SELECT * FROM activity_usage")
    assert usage[0]["model"] == "gpt-4o-mini"
    assert usage[0]["total_tokens"] == 120
    store.close()


def test_player_seen_creates_and_updates(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.record_player_seen("Steve", 1000, uuid="uuid-1")
    store.record_player_seen("Steve", 2000, uuid="uuid-1")
    cards = store.player_cards_for_names(["Steve"])
    assert len(cards) == 1
    assert cards[0].uuid == "uuid-1"
    assert cards[0].last_seen_ms == 2000
    row = store.query("SELECT * FROM players")[0]
    assert row["first_seen_ms"] == 1000
    store.close()


def test_player_rename_moves_old_name_to_former_names(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.record_player_seen("Steve", 1000, uuid="uuid-1")
    store.record_player_seen("Stevy", 2000, uuid="uuid-1")
    row = store.query("SELECT * FROM players")[0]
    assert row["name"] == "Stevy"
    assert json.loads(str(row["former_names"])) == ["Steve"]
    assert row["first_seen_ms"] == 1000
    # 曾用名也能查到这个人
    assert store.player_cards_for_names(["Steve"])[0].uuid == "uuid-1"
    store.close()


def test_player_placeholder_upgrades_to_uuid(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    # 事件只报名字时先按占位编号记
    store.record_player_seen("Alex", 1000)
    store.record_player_seen("Alex", 1500)
    rows = store.query("SELECT * FROM players")
    assert len(rows) == 1
    assert rows[0]["uuid"].startswith("name:")
    # 聊天带来了 UUID：同一行升级成真编号，不另建行
    store.record_player_seen("Alex", 2000, uuid="uuid-9")
    rows = store.query("SELECT * FROM players")
    assert len(rows) == 1
    assert rows[0]["uuid"] == "uuid-9"
    assert rows[0]["first_seen_ms"] == 1000
    store.close()


def test_player_seen_by_former_name_after_rename(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.record_player_seen("Steve", 1000, uuid="uuid-1")
    store.record_player_seen("Stevy", 2000, uuid="uuid-1")
    # 只报名字、报的是曾用名：还是认得同一个人
    store.record_player_seen("Steve", 3000)
    rows = store.query("SELECT * FROM players")
    assert len(rows) == 1
    assert rows[0]["last_seen_ms"] == 3000
    store.close()


def test_player_card_fields_and_empty_name(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.record_player_seen("Steve", 1000, uuid="uuid-1")
    store.set_player_card("uuid-1", display_name="斯蒂夫", note="常一起建房子", role="朋友")
    store.set_player_card("uuid-2", note="只有编号的人")
    cards = store.player_cards_for_names(["Steve", "陌生人"])
    assert cards[0].display_name == "斯蒂夫"
    assert cards[0].note == "常一起建房子"
    assert cards[1].uuid == ""
    assert cards[1].last_seen_ms is None
    store.close()


def test_commitments_rules_world_facts(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    commitment_id = store.add_commitment("uuid-1", "帮我留一组铁锭", 1000)
    assert [row["content"] for row in store.open_commitments()] == ["帮我留一组铁锭"]
    store.close_commitment(commitment_id, "closed", 2000)
    assert store.open_commitments() == []

    store.add_rule("save-1", "别动上锁的箱子", 1000)
    store.add_rule("save-2", "出生点周围不砍树", 1000)
    rules = store.rules_for("save-1")
    assert [rule.content for rule in rules] == ["别动上锁的箱子"]
    store.remove_rule(rules[0].id)
    assert store.rules_for("save-1") == []

    store.add_world_fact("save-1", "主城在出生点东边", 1000)
    facts = store.world_facts_for("save-1")
    assert [fact.content for fact in facts] == ["主城在出生点东边"]
    store.remove_world_fact(facts[0].id)
    assert store.world_facts_for("save-1") == []
    store.close()


def test_open_failure_returns_none(tmp_path: Path) -> None:
    # 目录路径当数据库文件，打开必然失败
    assert open_local_store(tmp_path) is None


# ----- 迁移前备份 -----


def make_v2_db(path: Path) -> None:
    """造一个停在版本 2、带一行旧结构数据的库：activity_usage 只有 v3 之前的旧列。"""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at_ms INTEGER NOT NULL
            );
            INSERT INTO schema_migrations(version, applied_at_ms) VALUES (1, 0), (2, 0);
            CREATE TABLE activity_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model TEXT NOT NULL DEFAULT '',
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                at_ms INTEGER NOT NULL
            );
            INSERT INTO activity_usage(model, prompt_tokens, at_ms) VALUES ('test-model', 11, 1234);
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_upgrade_backs_up_old_schema_before_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "maicraft.db"
    make_v2_db(db_path)
    store = open_local_store(db_path, wall_now_ms=lambda: 1700000000000)
    assert store is not None
    backup = tmp_path / "backups" / "maicraft-pre-v3-1700000000000.db"
    assert backup.exists()
    # 备份里是旧结构：activity_usage 没有 v3 新增的列，且数据行还在
    snapshot = sqlite3.connect(backup)
    try:
        columns = {row[1] for row in snapshot.execute("PRAGMA table_info(activity_usage)")}
        assert "cache_hit_tokens" not in columns
        rows = snapshot.execute("SELECT model, prompt_tokens FROM activity_usage").fetchall()
        assert rows == [("test-model", 11)]
    finally:
        snapshot.close()
    # 库本体已升到 v3
    versions = [row["version"] for row in store.query("SELECT version FROM schema_migrations ORDER BY version")]
    assert versions == [1, 2, 3]
    store.close()


def test_unwritable_backup_dir_warns_and_migration_proceeds(tmp_path: Path) -> None:
    db_path = tmp_path / "maicraft.db"
    make_v2_db(db_path)
    # backups 被一个同名文件占着，目录建不出来，备份必然失败
    (tmp_path / "backups").write_text("")
    store = open_local_store(db_path)
    assert store is not None
    versions = [row["version"] for row in store.query("SELECT version FROM schema_migrations ORDER BY version")]
    assert versions == [1, 2, 3]
    store.close()


def test_backup_retention_keeps_only_recent_five(tmp_path: Path) -> None:
    db_path = tmp_path / "maicraft.db"
    make_v2_db(db_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    for stamp in range(1000000000001, 1000000000006):
        (backup_dir / f"maicraft-pre-v3-{stamp}.db").write_text("")
    open_local_store(db_path, wall_now_ms=lambda: 1700000000000).close()
    names = sorted(path.name for path in backup_dir.glob("*.db"))
    # 6 份里留最新的 5 份，时间戳最小的一份被删
    assert len(names) == 5
    assert "maicraft-pre-v3-1000000000001.db" not in names
    assert "maicraft-pre-v3-1700000000000.db" in names


def test_fresh_database_creates_no_backup(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.close()
    assert not (tmp_path / "backups").exists()
