"""Amaidesu 历史记忆迁移直测：现场搭一个最小 Amaidesu 形状的源库，跑迁移断言目标内容。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from maicraft.migrate_amaidesu import migrate
from maicraft.storage import open_local_store

# 现场建的最小源库：只建迁移范围里用到的列，列名与 Amaidesu src/modules/storage/schema.py 一致
_SOURCE_SCHEMA = """
CREATE TABLE game_players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game TEXT NOT NULL,
    uuid TEXT NOT NULL,
    name TEXT NOT NULL,
    names TEXT NOT NULL DEFAULT '[]',
    aliases TEXT NOT NULL DEFAULT '[]',
    saves TEXT NOT NULL DEFAULT '[]',
    first_seen_ms INTEGER NOT NULL,
    last_seen_ms INTEGER NOT NULL,
    forget_requested_at_ms INTEGER
);
CREATE TABLE game_chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    live_session_id INTEGER NOT NULL,
    game TEXT NOT NULL,
    direction TEXT NOT NULL,
    player_id INTEGER,
    content TEXT NOT NULL DEFAULT '',
    save_id TEXT NOT NULL DEFAULT '',
    save_name TEXT NOT NULL DEFAULT '',
    at_ms INTEGER NOT NULL,
    message_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE game_player_interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    live_session_id INTEGER NOT NULL,
    save_id TEXT NOT NULL DEFAULT '',
    save_name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    fact TEXT NOT NULL DEFAULT '{}',
    at_ms INTEGER NOT NULL
);
CREATE TABLE commitments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    what TEXT NOT NULL,
    target_player_id INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE TABLE game_work_docs (
    game TEXT NOT NULL,
    save_id TEXT NOT NULL,
    pinned_rules TEXT NOT NULL DEFAULT '[]',
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY (game, save_id)
);
"""


def make_source(tmp_path: Path) -> Path:
    path = tmp_path / "amaidesu.db"
    conn = sqlite3.connect(path)
    conn.executescript(_SOURCE_SCHEMA)
    conn.commit()
    conn.close()
    return path


def source_exec(path: Path, sql: str, params: tuple[object, ...] = ()) -> None:
    conn = sqlite3.connect(path)
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def make_target(tmp_path: Path) -> sqlite3.Connection:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    return store.raw_connection()


def seed_typical_source(path: Path) -> None:
    """搭一套典型数据：同 UUID 两个存档两行、聊天、互动、约定、规矩。"""
    source_exec(
        path,
        "INSERT INTO game_players(game, uuid, name, names, aliases, first_seen_ms, last_seen_ms)"
        " VALUES ('minecraft', 'uuid-1', 'Steve', '[\"Steve\",\"Stevy\"]', '[\"老史\"]', 1000, 5000)",
    )
    source_exec(
        path,
        "INSERT INTO game_players(game, uuid, name, names, aliases, first_seen_ms, last_seen_ms)"
        " VALUES ('minecraft', 'uuid-1', 'Steve', '[\"Steve\"]', '[]', 3000, 9000)",
    )
    source_exec(
        path,
        "INSERT INTO game_players(game, uuid, name, names, aliases, first_seen_ms, last_seen_ms)"
        " VALUES ('minecraft', '', 'OfflineGuy', '[]', '[]', 4000, 4000)",
    )
    source_exec(
        path,
        "INSERT INTO game_chat(live_session_id, game, direction, player_id, content, save_id, at_ms)"
        " VALUES (1, 'minecraft', 'player', 1, '你好呀', 'world-1', 5100)",
    )
    source_exec(
        path,
        "INSERT INTO game_chat(live_session_id, game, direction, player_id, content, save_id, at_ms)"
        " VALUES (1, 'minecraft', 'player', 3, '离线服的招呼', 'world-1', 5200)",
    )
    source_exec(
        path,
        "INSERT INTO game_chat(live_session_id, game, direction, player_id, content, save_id, at_ms)"
        " VALUES (1, 'minecraft', 'streamer', NULL, '你好！', 'world-1', 5300)",
    )
    source_exec(
        path,
        "INSERT INTO game_chat(live_session_id, game, direction, player_id, content, save_id, at_ms)"
        " VALUES (1, 'minecraft', 'other', NULL, '', 'world-1', 5400)",
    )
    source_exec(
        path,
        "INSERT INTO game_player_interactions(player_id, live_session_id, kind, fact, at_ms)"
        " VALUES (1, 1, 'greet', '{\"count\": 3, \"actions\": {}}', 5500)",
    )
    source_exec(
        path,
        "INSERT INTO game_player_interactions(player_id, live_session_id, kind, fact, at_ms)"
        " VALUES (1, 1, 'gift', '{\"said\": \"送你个苹果\"}', 5600)",
    )
    source_exec(
        path,
        "INSERT INTO game_player_interactions(player_id, live_session_id, kind, fact, at_ms)"
        " VALUES (1, 1, 'spar', '{\"result\": \"她赢了\"}', 5700)",
    )
    source_exec(
        path,
        "INSERT INTO commitments(what, target_player_id, status, created_at_ms, updated_at_ms)"
        " VALUES ('明天帮他盖个屋顶', 1, 'closed', 6000, 7000)",
    )
    source_exec(
        path,
        "INSERT INTO commitments(what, target_player_id, status, created_at_ms, updated_at_ms)"
        " VALUES ('一起打末影龙', 1, 'open', 8000, 8000)",
    )
    source_exec(
        path,
        "INSERT INTO game_work_docs(game, save_id, pinned_rules, updated_at_ms)"
        " VALUES ('minecraft', 'world-1', '[\"别动村口的箱子\"]', 9000)",
    )


def test_migrate_maps_all_tables(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    seed_typical_source(source)
    target_conn = make_target(tmp_path)
    report = migrate(source, tmp_path / "maicraft.db", dry_run=False)

    # 玩家：同 UUID 两行并成一人；曾用名收改名史；别名进称呼；时间取首末见
    player = target_conn.execute("SELECT * FROM players WHERE uuid = 'uuid-1'").fetchone()
    assert player["name"] == "Steve"
    assert json.loads(player["former_names"]) == ["Stevy"]
    assert player["display_name"] == "Steve（常叫：老史）"
    assert player["first_seen_ms"] == 1000
    assert player["last_seen_ms"] == 9000
    # 没有 UUID 的玩家按占位规则记
    offline = target_conn.execute("SELECT * FROM players WHERE uuid = 'name:OfflineGuy'").fetchone()
    assert offline["name"] == "OfflineGuy"

    chat = target_conn.execute("SELECT * FROM activity_chat ORDER BY at_ms").fetchall()
    assert [(row["direction"], row["sender_name"], row["sender_id"]) for row in chat] == [
        ("in", "Steve", "uuid-1"),
        ("in", "OfflineGuy", "name:OfflineGuy"),
        ("out", "", ""),
    ]
    assert all(row["private"] == 0 for row in chat)

    milestones = target_conn.execute("SELECT * FROM activity_milestones ORDER BY occurred_at_ms").fetchall()
    assert all(row["kind"] == "interaction" for row in milestones)
    assert [row["summary"] for row in milestones] == [
        "和 Steve 打过招呼（3 次）",
        "Steve 送过东西：「送你个苹果」",
        "和 Steve 切磋过（她赢了）",
    ]

    commitments = target_conn.execute("SELECT * FROM commitments ORDER BY created_at_ms").fetchall()
    assert [(row["player_uuid"], row["status"], row["closed_at_ms"]) for row in commitments] == [
        ("uuid-1", "closed", 7000),
        ("uuid-1", "open", None),
    ]

    rules = target_conn.execute("SELECT * FROM rules").fetchall()
    assert [(row["save_id"], row["content"], row["created_at_ms"]) for row in rules] == [
        ("world-1", "别动村口的箱子", 9000)
    ]

    # 来源追踪把每条源行都记了
    sources = {row["source_row_id"] for row in target_conn.execute("SELECT source_row_id FROM import_sources")}
    assert "game_players:1" in sources and "game_chat:1" in sources
    assert "commitments:1" in sources and "game_work_docs:minecraft:world-1:0" in sources
    assert report.sections["players"]["imported"] == 2


def test_rerun_imports_nothing_new(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    seed_typical_source(source)
    db_path = tmp_path / "maicraft.db"
    migrate(source, db_path, dry_run=False)
    first_conn = make_target(tmp_path)
    before = {
        table: first_conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        for table in ("players", "activity_chat", "activity_milestones", "commitments", "rules", "import_sources")
    }
    first_conn.close()
    report = migrate(source, db_path, dry_run=False)
    second_conn = make_target(tmp_path)
    after = {table: second_conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] for table in before}
    assert after == before
    assert all(section["imported"] == 0 for section in report.sections.values())


def test_missing_source_table_is_skipped(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    source_exec(
        source,
        "DROP TABLE game_chat",
    )
    db_path = tmp_path / "maicraft.db"
    report = migrate(source, db_path, dry_run=False)
    conn = make_target(tmp_path)
    assert conn.execute("SELECT COUNT(*) AS n FROM activity_chat").fetchone()["n"] == 0
    assert "game_chat 表不存在" in "\n".join(report.notes)


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    seed_typical_source(source)
    db_path = tmp_path / "maicraft.db"
    report = migrate(source, db_path, dry_run=True)
    conn = make_target(tmp_path)
    for table in ("players", "activity_chat", "activity_milestones", "commitments", "rules", "import_sources"):
        assert conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 0, table
    assert report.sections["players"]["imported"] == 2


def test_bad_time_and_forget_rows_are_skipped(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    source_exec(
        source,
        "INSERT INTO game_players(game, uuid, name, names, aliases, first_seen_ms, last_seen_ms)"
        " VALUES ('minecraft', 'uuid-bad', 'BadTime', '[]', '[]', 'not-a-number', 100)",
    )
    source_exec(
        source,
        "INSERT INTO game_players(game, uuid, name, names, aliases, first_seen_ms, last_seen_ms,"
        " forget_requested_at_ms) VALUES ('minecraft', 'uuid-gone', 'Forgotten', '[]', '[]', 100, 200, 300)",
    )
    source_exec(
        source,
        "INSERT INTO game_chat(live_session_id, game, direction, player_id, content, save_id, at_ms)"
        " VALUES (1, 'minecraft', 'player', 1, '时间坏行', 'world-1', 'oops')",
    )
    db_path = tmp_path / "maicraft.db"
    report = migrate(source, db_path, dry_run=False)
    conn = make_target(tmp_path)
    # 发过"忘了我"的玩家不迁，时间解析不了的行跳过并计数
    assert conn.execute("SELECT COUNT(*) AS n FROM players").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM activity_chat").fetchone()["n"] == 0
    assert report.sections["players"]["skipped"] == 2
    assert report.sections["chat"]["skipped"] == 1


def test_merge_into_existing_runtime_player(tmp_path: Path) -> None:
    """本库运行期间已经认得这个人时：现名以本库为准，历史名字进曾用名。"""
    source = make_source(tmp_path)
    source_exec(
        source,
        "INSERT INTO game_players(game, uuid, name, names, aliases, first_seen_ms, last_seen_ms)"
        " VALUES ('minecraft', 'uuid-1', 'OldName', '[]', '[]', 1000, 2000)",
    )
    db_path = tmp_path / "maicraft.db"
    conn = make_target(tmp_path)
    conn.execute(
        "INSERT INTO players(uuid, name, first_seen_ms, last_seen_ms) VALUES ('uuid-1', 'NewName', 5000, 6000)"
    )
    conn.commit()
    migrate(source, db_path, dry_run=False)
    conn2 = make_target(tmp_path)
    player = conn2.execute("SELECT * FROM players WHERE uuid = 'uuid-1'").fetchone()
    assert player["name"] == "NewName"
    assert json.loads(player["former_names"]) == ["OldName"]
    assert player["first_seen_ms"] == 1000
    assert player["last_seen_ms"] == 6000
