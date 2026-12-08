"""本地 SQLite 存储：运行目录 ``data/maicraft.db`` 一个文件装两层——活动记录与记忆。

活动记录（表前缀 ``activity_``）是流水账，只追加：会话起止、聊天原话、目标起止、
上报的要事、模型用量。记忆是喂模型的长期知识：玩家名册（按 UUID）、约定、规矩、
世界事实。世界相关的规矩与事实按存档编号（mod 的 ``world.id``）区分；玩家按 UUID
全服唯一，mod 只报得出名字时先按占位编号记，等拿到 UUID 再并成一行。

表结构用代码里的迁移函数版本化：``schema_migrations`` 注册表只记最新版本号，升级
严格加一（只允许"当前最新版 → 最新版+1"，库比程序新时拒绝打开），每版一个迁移函数。

sqlite3 是同步库；写库都是单行小写入，在 asyncio 事件路径里直接同步写。
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from maicraft.utils.logger import get_logger

__all__ = [
    "LocalStore",
    "MemoryFact",
    "PlayerCard",
    "open_local_store",
]

logger = get_logger("Storage")

# 约定状态的合法取值
COMMITMENT_OPEN = "open"
COMMITMENT_CLOSED = "closed"
COMMITMENT_VOID = "void"

# 只报得出名字、还不知道 UUID 时用的占位编号前缀；拿到真 UUID 后原行升级成真编号
_NAME_KEY_PREFIX = "name:"

# 版本 1 的建表语句；此后每版追加一个迁移函数，不改旧函数
_V1_SCHEMA = """
CREATE TABLE activity_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_ms INTEGER NOT NULL,
    ended_at_ms INTEGER,
    end_reason TEXT
);
CREATE TABLE activity_chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT NOT NULL,
    sender_name TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    private INTEGER NOT NULL DEFAULT 0,
    at_ms INTEGER NOT NULL
);
CREATE INDEX idx_activity_chat_at ON activity_chat(at_ms);
CREATE INDEX idx_activity_chat_sender ON activity_chat(sender_id);
CREATE TABLE activity_goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id INTEGER NOT NULL,
    ability TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '',
    started_at_ms INTEGER NOT NULL,
    ended_at_ms INTEGER,
    result_status TEXT,
    result_summary TEXT
);
CREATE INDEX idx_activity_goals_goal ON activity_goals(goal_id);
CREATE TABLE activity_milestones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    occurred_at_ms INTEGER NOT NULL
);
CREATE INDEX idx_activity_milestones_at ON activity_milestones(occurred_at_ms);
CREATE TABLE activity_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    at_ms INTEGER NOT NULL
);
CREATE INDEX idx_activity_usage_at ON activity_usage(at_ms);
CREATE TABLE players (
    uuid TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    former_names TEXT NOT NULL DEFAULT '[]',
    display_name TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    first_seen_ms INTEGER,
    last_seen_ms INTEGER
);
CREATE INDEX idx_players_name ON players(name);
CREATE TABLE commitments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_uuid TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    closed_at_ms INTEGER
);
CREATE INDEX idx_commitments_status ON commitments(status);
CREATE INDEX idx_commitments_player ON commitments(player_uuid);
CREATE TABLE rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    save_id TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX idx_rules_save ON rules(save_id);
CREATE TABLE world_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    save_id TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX idx_world_facts_save ON world_facts(save_id);
"""


def _migrate_v1(conn: sqlite3.Connection) -> None:
    """版本 1：建活动记录与记忆的全部表和索引。"""
    conn.executescript(_V1_SCHEMA)


# 版本 2 的建表语句：外来数据的一次性迁移（如 Amaidesu 历史记忆）用来源表名加源行号
# 记下哪些源行已经进来过，重复运行同一迁移时不重复导入。
_V2_SCHEMA = """
CREATE TABLE import_sources (
    source TEXT NOT NULL,
    source_row_id TEXT NOT NULL,
    imported_at_ms INTEGER NOT NULL,
    PRIMARY KEY (source, source_row_id)
);
"""


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """版本 2：建外来迁移的来源追踪表。"""
    conn.executescript(_V2_SCHEMA)


# 版本 3 的迁移语句：activity_usage 补缓存/思考 token 与费用列（旧列默认值兜底
# 历史行），并新建 activity_llm_calls——每次模型调用一行的明细表（成功失败都写）。
_V3_STATEMENTS = """
ALTER TABLE activity_usage ADD COLUMN cache_hit_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE activity_usage ADD COLUMN cache_miss_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE activity_usage ADD COLUMN reasoning_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE activity_usage ADD COLUMN cost REAL NOT NULL DEFAULT 0;
CREATE TABLE activity_llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL DEFAULT '',
    started_at_ms INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    profile_name TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    success INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
    cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    preview_text TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_activity_llm_calls_at ON activity_llm_calls(started_at_ms);
CREATE INDEX idx_activity_llm_calls_profile ON activity_llm_calls(profile_name);
CREATE INDEX idx_activity_llm_calls_model ON activity_llm_calls(model_name);
"""


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """版本 3：模型用量账补缓存/思考/费用列，新建调用明细表。"""
    for statement in _V3_STATEMENTS.strip().split(";"):
        statement = statement.strip()
        if statement:
            conn.execute(statement)


# 迁移注册表：下标 0 是版本 1；升级只允许从最后一版走到最后一版+1
_MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [_migrate_v1, _migrate_v2, _migrate_v3]

# 迁移前备份保留份数：超出按备份名里的时间戳删最旧的
_BACKUP_KEEP_COUNT = 5


def _schema_version(conn: sqlite3.Connection) -> int:
    """读注册表里的最新版本号；注册表还不存在（全新库）按版本 0 处理。"""
    try:
        row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row["v"]) if row is not None and row["v"] is not None else 0


def _backup_before_migration(conn: sqlite3.Connection, db_path: Path, target_version: int, now_ms: int) -> None:
    """迁移前用 SQLite 在线备份 API 把当前库快照到库同目录的 ``backups/``。

    备份失败只告警不阻塞迁移（启动可用性优先于备份完备性）；快照完成后按保留份数删旧。
    """
    try:
        backup_dir = db_path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"{db_path.stem}-pre-v{target_version}-{now_ms}.db"
        destination = sqlite3.connect(target)
        try:
            conn.backup(destination)
        finally:
            destination.close()
        _prune_old_backups(backup_dir, db_stem=db_path.stem)
        logger.info(f"迁移前备份完成（升到 v{target_version}）：{target}")
    except (sqlite3.Error, OSError) as exc:
        logger.warning(f"迁移前备份失败，继续迁移：{type(exc).__name__}: {exc}")


def _prune_old_backups(backup_dir: Path, *, db_stem: str) -> None:
    """只留最近 ``_BACKUP_KEEP_COUNT`` 份迁移前备份；备份名带毫秒时间戳，按名字排序即按时间排序。"""
    backups = sorted(backup_dir.glob(f"{db_stem}-pre-v*.db"))
    for old in backups[:-_BACKUP_KEEP_COUNT]:
        with suppress(OSError):
            old.unlink()
            logger.info(f"删除超期的迁移前备份：{old}")


@dataclass(frozen=True, slots=True)
class PlayerCard:
    """玩家名册里给模型看的一行。"""

    uuid: str
    name: str
    display_name: str
    note: str
    role: str
    last_seen_ms: int | None


@dataclass(frozen=True, slots=True)
class MemoryFact:
    """一条按存档记的长期知识（规矩或世界事实）。"""

    id: int
    content: str
    created_at_ms: int


class LocalStore:
    """本地 SQLite 存储的读写接口。用 :func:`open_local_store` 创建，失败时它返回 None。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def close(self) -> None:
        """关掉数据库连接。"""
        self._conn.close()

    def query(self, sql: str, params: Sequence[object] = ()) -> list[sqlite3.Row]:
        """执行一条只读查询，返回行列表；核对表内容与表结构用。"""
        return self._conn.execute(sql, params).fetchall()

    def raw_connection(self) -> sqlite3.Connection:
        """底层连接：迁移工具这类成批写入的场景直接用 SQL 操作时取用。"""
        return self._conn

    # ----- 活动记录：会话 -----

    def record_session_start(self, started_at_ms: int) -> int:
        """记一行会话开始，返回会话行号；结束时用它补结束列。"""
        cur = self._conn.execute("INSERT INTO activity_sessions(started_at_ms) VALUES (?)", (started_at_ms,))
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def record_session_end(self, session_id: int, ended_at_ms: int, reason: str) -> None:
        """给一次会话补上结束时刻与下线原因。"""
        self._conn.execute(
            "UPDATE activity_sessions SET ended_at_ms = ?, end_reason = ? WHERE id = ? AND ended_at_ms IS NULL",
            (ended_at_ms, reason, session_id),
        )
        self._conn.commit()

    # ----- 活动记录：聊天 -----

    def record_chat(
        self, direction: str, sender_name: str, sender_id: str, text: str, private: bool, at_ms: int
    ) -> None:
        """记一条聊天原话；``direction`` 是 in（别人说的）或 out（角色说的）。"""
        self._conn.execute(
            "INSERT INTO activity_chat(direction, sender_name, sender_id, text, private, at_ms) VALUES (?,?,?,?,?,?)",
            (direction, sender_name, sender_id, text, 1 if private else 0, at_ms),
        )
        self._conn.commit()

    def recent_chat(
        self, limit: int, *, direction: str | None = None, before_ms: int | None = None
    ) -> list[sqlite3.Row]:
        """最近的聊天记录，新的在前；可按方向与时刻过滤。"""
        sql = "SELECT * FROM activity_chat"
        conditions: list[str] = []
        params: list[object] = []
        if direction is not None:
            conditions.append("direction = ?")
            params.append(direction)
        if before_ms is not None:
            conditions.append("at_ms < ?")
            params.append(before_ms)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY at_ms DESC, id DESC LIMIT ?"
        params.append(limit)
        return self._conn.execute(sql, params).fetchall()

    # ----- 活动记录：目标 -----

    def record_goal_start(self, goal_id: int, ability: str, purpose: str, started_at_ms: int) -> None:
        """记一行目标开始；同一 mod 目标只记第一行，重复下达不重复记。"""
        open_row = self._conn.execute(
            "SELECT id FROM activity_goals WHERE goal_id = ? AND ended_at_ms IS NULL", (goal_id,)
        ).fetchone()
        if open_row is not None:
            return
        self._conn.execute(
            "INSERT INTO activity_goals(goal_id, ability, purpose, started_at_ms) VALUES (?,?,?,?)",
            (goal_id, ability, purpose, started_at_ms),
        )
        self._conn.commit()

    def record_goal_end(self, goal_id: int, ended_at_ms: int, result_status: str, result_summary: str) -> None:
        """给目标的最近一个未结束行补上结束时刻与结果；没有在跑的行就不动。"""
        self._conn.execute(
            """
            UPDATE activity_goals
            SET ended_at_ms = ?, result_status = ?, result_summary = ?
            WHERE id = (
                SELECT id FROM activity_goals WHERE goal_id = ? AND ended_at_ms IS NULL ORDER BY id DESC LIMIT 1
            )
            """,
            (ended_at_ms, result_status, result_summary, goal_id),
        )
        self._conn.commit()

    # ----- 活动记录：要事与用量 -----

    def record_milestone(self, kind: str, summary: str, occurred_at_ms: int) -> None:
        """记一条上报的要事。"""
        self._conn.execute(
            "INSERT INTO activity_milestones(kind, summary, occurred_at_ms) VALUES (?,?,?)",
            (kind, summary, occurred_at_ms),
        )
        self._conn.commit()

    def recent_milestones(self, limit: int, *, before_ms: int | None = None) -> list[sqlite3.Row]:
        """最近的上报要事，新的在前。"""
        if before_ms is None:
            return self._conn.execute(
                "SELECT * FROM activity_milestones ORDER BY occurred_at_ms DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        return self._conn.execute(
            "SELECT * FROM activity_milestones WHERE occurred_at_ms < ? ORDER BY occurred_at_ms DESC, id DESC LIMIT ?",
            (before_ms, limit),
        ).fetchall()

    def record_usage(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        at_ms: int,
        *,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
        reasoning_tokens: int = 0,
        cost: float = 0.0,
    ) -> None:
        """记一次模型调用的用量（仅成功且带 usage 的调用写一行）。"""
        self._conn.execute(
            """
            INSERT INTO activity_usage(
                model, prompt_tokens, completion_tokens, total_tokens, at_ms,
                cache_hit_tokens, cache_miss_tokens, reasoning_tokens, cost
            ) VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                model,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                at_ms,
                cache_hit_tokens,
                cache_miss_tokens,
                reasoning_tokens,
                cost,
            ),
        )
        self._conn.commit()

    def record_llm_call(
        self,
        *,
        request_id: str,
        started_at_ms: int,
        duration_ms: int,
        profile_name: str,
        model_name: str,
        success: bool,
        error: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cache_hit_tokens: int,
        cache_miss_tokens: int,
        reasoning_tokens: int,
        cost: float,
        preview_text: str,
    ) -> None:
        """记一次模型调用明细（activity_llm_calls，成功失败都写一行）。"""
        self._conn.execute(
            """
            INSERT INTO activity_llm_calls(
                request_id, started_at_ms, duration_ms, profile_name, model_name,
                success, error, prompt_tokens, completion_tokens, total_tokens,
                cache_hit_tokens, cache_miss_tokens, reasoning_tokens, cost, preview_text
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                request_id,
                started_at_ms,
                duration_ms,
                profile_name,
                model_name,
                1 if success else 0,
                error,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                cache_hit_tokens,
                cache_miss_tokens,
                reasoning_tokens,
                cost,
                preview_text,
            ),
        )
        self._conn.commit()

    # ----- 记忆：玩家名册 -----

    def record_player_seen(self, name: str, at_ms: int, *, uuid: str | None = None) -> None:
        """记一次见到玩家：维护现名、曾用名、首见与末见。

        有 UUID 按 UUID 认人；只有名字时先按现名找，再按占位编号找，最后按曾用名找
        （改名场景）。找现有行时名字对不上就说明改名了：旧名字进曾用名，现名换成新的。
        """
        clean = name.strip()
        if not clean:
            return
        row: sqlite3.Row | None = None
        if uuid:
            row = self._conn.execute("SELECT rowid AS rid, * FROM players WHERE uuid = ?", (uuid,)).fetchone()
            if row is None:
                row = self._conn.execute(
                    "SELECT rowid AS rid, * FROM players WHERE uuid = ?", (_NAME_KEY_PREFIX + clean,)
                ).fetchone()
        if row is None:
            row = self._conn.execute("SELECT rowid AS rid, * FROM players WHERE name = ?", (clean,)).fetchone()
        if row is None:
            for candidate in self._conn.execute(
                "SELECT rowid AS rid, * FROM players WHERE former_names != '[]'"
            ).fetchall():
                if clean in json.loads(str(candidate["former_names"])):
                    row = candidate
                    break
        if row is None:
            key = uuid if uuid else _NAME_KEY_PREFIX + clean
            self._conn.execute(
                "INSERT INTO players(uuid, name, first_seen_ms, last_seen_ms) VALUES (?,?,?,?)",
                (key, clean, at_ms, at_ms),
            )
            self._conn.commit()
            return
        updates: dict[str, object] = {"last_seen_ms": at_ms}
        if row["first_seen_ms"] is None or int(row["first_seen_ms"]) > at_ms:
            updates["first_seen_ms"] = at_ms
        if uuid and row["uuid"] != uuid:
            # 占位编号升级成真 UUID；同一 UUID 的行不该同时存在，若有就并掉
            existing = self._conn.execute(
                "SELECT rowid AS rid FROM players WHERE uuid = ? AND rowid != ?", (uuid, row["rid"])
            ).fetchone()
            if existing is None:
                updates["uuid"] = uuid
        if row["name"] != clean:
            former = json.loads(str(row["former_names"]))
            if str(row["name"]) and str(row["name"]) not in former:
                former.append(str(row["name"]))
            updates["former_names"] = json.dumps(former, ensure_ascii=False)
            updates["name"] = clean
        assignments = ", ".join(f"{column} = ?" for column in updates)
        self._conn.execute(
            f"UPDATE players SET {assignments} WHERE rowid = ?",
            (*updates.values(), row["rid"]),
        )
        self._conn.commit()

    def touch_player(self, uuid: str, at_ms: int) -> None:
        """只更新名册里某玩家的末见时刻；没有这行就不动（名册项由见到玩家时建立）。"""
        self._conn.execute("UPDATE players SET last_seen_ms = ? WHERE uuid = ?", (at_ms, uuid))
        self._conn.commit()

    def set_player_card(
        self,
        uuid: str,
        *,
        name: str | None = None,
        display_name: str | None = None,
        note: str | None = None,
        role: str | None = None,
    ) -> None:
        """整理轮写入称呼、备注、角色等卡片字段；只覆盖给了的字段，没有这行就先建一行。"""
        row = self._conn.execute("SELECT uuid FROM players WHERE uuid = ?", (uuid,)).fetchone()
        if row is None:
            self._conn.execute("INSERT INTO players(uuid) VALUES (?)", (uuid,))
        assignments: list[str] = []
        params: list[object] = []
        for column, value in (
            ("name", name),
            ("display_name", display_name),
            ("note", note),
            ("role", role),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                params.append(value)
        if assignments:
            params.append(uuid)
            self._conn.execute(f"UPDATE players SET {', '.join(assignments)} WHERE uuid = ?", params)
        self._conn.commit()

    def player_cards_for_names(self, names: Sequence[str]) -> list[PlayerCard]:
        """按现在的名字查玩家卡；名字对不上名册的给一行只有名字的卡。"""
        cards: list[PlayerCard] = []
        for name in names:
            clean = name.strip()
            row = self._conn.execute("SELECT rowid AS rid, * FROM players WHERE name = ?", (clean,)).fetchone()
            if row is None:
                for candidate in self._conn.execute(
                    "SELECT rowid AS rid, * FROM players WHERE former_names != '[]'"
                ).fetchall():
                    if clean in json.loads(str(candidate["former_names"])):
                        row = candidate
                        break
            if row is None:
                cards.append(PlayerCard(uuid="", name=clean, display_name="", note="", role="", last_seen_ms=None))
                continue
            cards.append(
                PlayerCard(
                    uuid=str(row["uuid"]),
                    name=str(row["name"]),
                    display_name=str(row["display_name"]),
                    note=str(row["note"]),
                    role=str(row["role"]),
                    last_seen_ms=None if row["last_seen_ms"] is None else int(row["last_seen_ms"]),
                )
            )
        return cards

    # ----- 记忆：约定、规矩、世界事实 -----

    def add_commitment(self, player_uuid: str, content: str, created_at_ms: int) -> int:
        """记一条开放约定，返回行号。"""
        cur = self._conn.execute(
            "INSERT INTO commitments(player_uuid, content, status, created_at_ms) VALUES (?,?,?,?)",
            (player_uuid, content, COMMITMENT_OPEN, created_at_ms),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def close_commitment(self, commitment_id: int, status: str, closed_at_ms: int) -> None:
        """关掉一条约定：``status`` 是 closed（履行完）或 void（作废）。"""
        self._conn.execute(
            "UPDATE commitments SET status = ?, closed_at_ms = ? WHERE id = ?",
            (status, closed_at_ms, commitment_id),
        )
        self._conn.commit()

    def open_commitments(self) -> list[sqlite3.Row]:
        """所有还开放的约定，新的在前。"""
        return self._conn.execute(
            "SELECT * FROM commitments WHERE status = ? ORDER BY created_at_ms DESC, id DESC",
            (COMMITMENT_OPEN,),
        ).fetchall()

    def add_rule(self, save_id: str, content: str, created_at_ms: int) -> int:
        """记一条某个存档的交代规矩，返回行号。"""
        cur = self._conn.execute(
            "INSERT INTO rules(save_id, content, created_at_ms) VALUES (?,?,?)",
            (save_id, content, created_at_ms),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def remove_rule(self, rule_id: int) -> None:
        """删掉一条规矩。"""
        self._conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
        self._conn.commit()

    def rules_for(self, save_id: str) -> list[MemoryFact]:
        """某个存档的规矩，新的在前。"""
        rows = self._conn.execute(
            "SELECT * FROM rules WHERE save_id = ? ORDER BY created_at_ms DESC, id DESC", (save_id,)
        ).fetchall()
        return [
            MemoryFact(id=int(r["id"]), content=str(r["content"]), created_at_ms=int(r["created_at_ms"])) for r in rows
        ]

    def add_world_fact(self, save_id: str, content: str, created_at_ms: int) -> int:
        """记一条某个存档的世界事实，返回行号。"""
        cur = self._conn.execute(
            "INSERT INTO world_facts(save_id, content, created_at_ms) VALUES (?,?,?)",
            (save_id, content, created_at_ms),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def remove_world_fact(self, fact_id: int) -> None:
        """删掉一条世界事实。"""
        self._conn.execute("DELETE FROM world_facts WHERE id = ?", (fact_id,))
        self._conn.commit()

    def world_facts_for(self, save_id: str) -> list[MemoryFact]:
        """某个存档的世界事实，新的在前。"""
        rows = self._conn.execute(
            "SELECT * FROM world_facts WHERE save_id = ? ORDER BY created_at_ms DESC, id DESC", (save_id,)
        ).fetchall()
        return [
            MemoryFact(id=int(r["id"]), content=str(r["content"]), created_at_ms=int(r["created_at_ms"])) for r in rows
        ]


def open_local_store(
    path: Path, *, on_error: Callable[[str], None] | None = None, wall_now_ms: Callable[[], int] | None = None
) -> LocalStore | None:
    """打开本地库并把表结构升到最新版；失败时记日志并返回 None（调用方按无库降级）。

    ``wall_now_ms`` 回当前毫秒时刻（备份文件名用），测试里注入假时钟；缺省取系统时刻。
    """
    logger = get_logger("Storage")
    now_ms = wall_now_ms if wall_now_ms is not None else (lambda: int(time.time() * 1000))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        # 只有老库要升级（版本 0 < 当前 < 目标）才先备份；全新库没有旧数据可保，直接建表
        version = _schema_version(conn)
        if 0 < version < len(_MIGRATIONS):
            _backup_before_migration(conn, path, len(_MIGRATIONS), now_ms())
        _apply_migrations(conn)
        return LocalStore(conn)
    except (sqlite3.Error, OSError) as exc:
        message = f"本地数据库打不开，记忆与活动记录这次不落库：{type(exc).__name__}: {exc}"
        logger.error(message)
        if on_error is not None:
            on_error(message)
        return None


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """把表结构升到最新版；严格加一：从注册表里的最新版走到最新版+1，逐版应用。

    库比程序新（注册表版本超过代码里的迁移数）时拒绝打开——用旧库文件跑新程序会把
    新表结构当缺失处理，宁可明确失败让人换程序版本。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at_ms INTEGER NOT NULL)"
    )
    row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    current = int(row["v"]) if row is not None and row["v"] is not None else 0
    target = len(_MIGRATIONS)
    if current > target:
        raise sqlite3.DatabaseError(f"数据库表结构版本（{current}）比程序支持的新（{target}），请升级程序后再用这份库")
    while current < target:
        next_version = current + 1
        migration = _MIGRATIONS[next_version - 1]
        conn.execute("BEGIN")
        try:
            migration(conn)
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at_ms) VALUES (?, strftime('%s','now') * 1000)",
                (next_version,),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        current = next_version
    conn.commit()
