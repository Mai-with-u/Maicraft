"""Amaidesu 历史记忆一次性迁移：把旧库里的玩家、聊天、互动、约定与规矩搬进本地库。

Amaidesu（旧实现）的库按 ``--source`` 给出，本地库按 ``--target`` 给出（默认
``data/maicraft.db``）。迁移按来源表名加源行号记进 ``import_sources``，重复运行
同一命令时已导入的源行直接跳过，因此可以安全地反复执行。``--dry-run`` 只统计
要迁什么、不写目标库。

Amaidesu 各表的时间列本来就是毫秒整数，这里只做类型核对：不是整数（或整数的
十进制字符串）的行跳过并计数。源库缺哪张表就跳过那一段并提示——旧库不一定
五类数据都齐。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from maicraft.storage import COMMITMENT_CLOSED, COMMITMENT_OPEN, COMMITMENT_VOID, open_local_store

# import_sources.source 的取值：当前只有 Amaidesu 一种来源
SOURCE_NAME = "amaidesu"

# 互动种类到人话短语的对应；fact 里的原文引用（他说过的话、切磋结果）拼在短语后面
_INTERACTION_PHRASES = {
    "greet": "打过招呼",
    "spar": "切磋过",
    "together": "一起做过事",
    "helped": "帮过他",
}

# 引用原文时截到这个长度，避免一条 summary 过长
_QUOTE_MAX_CHARS = 80


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m maicraft.migrate_amaidesu",
        description="把 Amaidesu 历史库的玩家、聊天、互动、约定与规矩迁进 maicraft 本地库",
    )
    parser.add_argument("--source", required=True, help="Amaidesu 的 SQLite 库文件路径")
    parser.add_argument("--target", default="data/maicraft.db", help="maicraft 本地库路径，默认 data/maicraft.db")
    parser.add_argument("--dry-run", action="store_true", help="只统计要迁什么，不写目标库")
    return parser.parse_args(argv)


def _as_ms(value: object) -> int | None:
    """把 Amaidesu 的时间值核对成毫秒整数；不是整数（或整数的十进制字符串）就返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _parse_json_list(raw: object) -> list[str]:
    """把 JSON 字符串列解析成字符串列表；坏数据按空列表处理。"""
    if not isinstance(raw, str) or not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, str) and item.strip()]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    return row is not None


def _already_imported(conn: sqlite3.Connection, source_row_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM import_sources WHERE source = ? AND source_row_id = ?", (SOURCE_NAME, source_row_id)
    ).fetchone()
    return row is not None


def _mark_imported(conn: sqlite3.Connection, source_row_id: str, imported_at_ms: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO import_sources(source, source_row_id, imported_at_ms) VALUES (?,?,?)",
        (SOURCE_NAME, source_row_id, imported_at_ms),
    )


def _quote_excerpt(text: str) -> str:
    text = text.strip()
    if len(text) > _QUOTE_MAX_CHARS:
        return text[:_QUOTE_MAX_CHARS] + "…"
    return text


class MigrationReport:
    """按数据段累计的导入与跳过条数，跑完打印。"""

    def __init__(self) -> None:
        self.sections: dict[str, dict[str, int]] = {}
        self.notes: list[str] = []

    def section(self, name: str) -> dict[str, int]:
        return self.sections.setdefault(name, {"imported": 0, "skipped": 0})

    def note(self, message: str) -> None:
        self.notes.append(message)

    def render(self) -> str:
        lines = []
        for name, counts in self.sections.items():
            lines.append(f"{name}：导入 {counts['imported']} 条，跳过 {counts['skipped']} 条")
        lines.extend(self.notes)
        return "\n".join(lines)


# ----- 玩家名册：game_players → players -----
# Amaidesu 按 (game, uuid) 记人，同一个 UUID 换过存档是多行；这里按 UUID 合并成一个
# 人：现名取末见最晚的那行，其余见过的名字进曾用名，aliases 是运营者维护的常用
# 称呼、并进 display_name（不是曾用名）。发过"忘了我"的玩家整段跳过，不迁。


def _merge_player_group(rows: list[sqlite3.Row]) -> dict[str, object] | None:
    """把同一个玩家的多行源记录合并成一个目标行；发过"忘了我"时返回 None。"""
    for row in rows:
        if row["forget_requested_at_ms"] is not None:
            return None
    final = max(rows, key=lambda r: (_as_ms(r["last_seen_ms"]), r["id"]))
    name = str(final["name"]).strip()
    names: list[str] = []
    for row in sorted(rows, key=lambda r: r["id"]):
        for candidate in [str(row["name"])] + _parse_json_list(row["names"]):
            clean = candidate.strip()
            if clean and clean not in names:
                names.append(clean)
    aliases: list[str] = []
    for row in rows:
        for candidate in _parse_json_list(row["aliases"]):
            clean = candidate.strip()
            if clean and clean not in aliases:
                aliases.append(clean)
    former_names = [item for item in names if item != name]
    return {
        "name": name,
        "former_names": former_names,
        "display_name": f"{name}（常叫：{'、'.join(aliases)}）" if aliases else name,
        "first_seen_ms": min(_as_ms(row["first_seen_ms"]) for row in rows),
        "last_seen_ms": max(_as_ms(row["last_seen_ms"]) for row in rows),
    }


def migrate_players(src: sqlite3.Connection, tgt: sqlite3.Connection, report: MigrationReport, now_ms: int) -> None:
    """迁玩家名册；返回每行贡献的源行号列表供来源追踪登记。"""
    counts = report.section("players")
    if not _table_exists(src, "game_players"):
        report.note("game_players 表不存在，跳过玩家名册")
        return
    groups: dict[str, list[sqlite3.Row]] = {}
    for row in src.execute("SELECT * FROM game_players ORDER BY id"):
        uuid = str(row["uuid"] or "").strip()
        name = str(row["name"] or "").strip()
        first_seen_ms = _as_ms(row["first_seen_ms"])
        last_seen_ms = _as_ms(row["last_seen_ms"])
        if not name or first_seen_ms is None or last_seen_ms is None:
            counts["skipped"] += 1
            continue
        # 没有 UUID 的行（离线服只有名字）按本库的占位规则记：name:<名字>
        key = uuid if uuid else "name:" + name
        groups.setdefault(key, []).append(row)
    for key, rows in groups.items():
        fresh = [row for row in rows if not _already_imported(tgt, f"game_players:{row['id']}")]
        if not fresh:
            counts["skipped"] += len(rows)
            continue
        merged = _merge_player_group(fresh)
        if merged is None:
            counts["skipped"] += len(fresh)
            report.note(f"玩家 {key} 发过'忘了我'，整段不迁")
            continue
        existing = tgt.execute("SELECT * FROM players WHERE uuid = ?", (key,)).fetchone()
        if existing is None:
            tgt.execute(
                "INSERT INTO players(uuid, name, former_names, display_name, first_seen_ms, last_seen_ms)"
                " VALUES (?,?,?,?,?,?)",
                (
                    key,
                    merged["name"],
                    json.dumps(merged["former_names"], ensure_ascii=False),
                    merged["display_name"],
                    merged["first_seen_ms"],
                    merged["last_seen_ms"],
                ),
            )
        else:
            # 本库已有这个人（运行期间见过）：现名以本库为准，历史名字并进曾用名
            former = json.loads(str(existing["former_names"]))
            for candidate in [str(merged["name"])] + list(merged["former_names"]):
                if candidate != existing["name"] and candidate not in former:
                    former.append(candidate)
            first_seen = existing["first_seen_ms"]
            if first_seen is None or int(first_seen) > int(merged["first_seen_ms"]):
                first_seen = merged["first_seen_ms"]
            last_seen = max(int(existing["last_seen_ms"] or 0), int(merged["last_seen_ms"]))
            display_name = str(existing["display_name"]) or str(merged["display_name"])
            tgt.execute(
                "UPDATE players SET former_names = ?, display_name = ?, first_seen_ms = ?, last_seen_ms = ?"
                " WHERE uuid = ?",
                (json.dumps(former, ensure_ascii=False), display_name, first_seen, last_seen, key),
            )
        for row in fresh:
            _mark_imported(tgt, f"game_players:{row['id']}", now_ms)
        counts["imported"] += 1


# ----- 聊天：game_chat → activity_chat -----
# Amaidesu 只存游戏公屏（没有私聊），所以本库一律 private=0。direction：player 进来
# 是 in、streamer 是她自己说的（out）；other 是认不出是谁、不存原话的行，跳过。
# 发送者按 player_id 连 game_players 拿名字与 UUID；UUID 为空时按占位规则记 name:<名字>。


def _migrate_chat(src: sqlite3.Connection, tgt: sqlite3.Connection, report: MigrationReport, now_ms: int) -> None:
    counts = report.section("chat")
    if not _table_exists(src, "game_chat"):
        report.note("game_chat 表不存在，跳过游戏聊天")
        return
    players_by_id = {
        int(row["id"]): (str(row["uuid"] or "").strip(), str(row["name"] or "").strip())
        for row in src.execute("SELECT id, uuid, name FROM game_players")
    }
    for row in src.execute("SELECT * FROM game_chat ORDER BY at_ms, id"):
        source_row_id = f"game_chat:{row['id']}"
        direction = str(row["direction"])
        if direction == "other":
            counts["skipped"] += 1
            continue
        if _already_imported(tgt, source_row_id):
            counts["skipped"] += 1
            continue
        at_ms = _as_ms(row["at_ms"])
        if at_ms is None:
            counts["skipped"] += 1
            continue
        content = str(row["content"] or "")
        if direction == "player":
            player_id = row["player_id"]
            info = players_by_id.get(int(player_id)) if player_id is not None else None
            if info is None or not info[1]:
                counts["skipped"] += 1
                continue
            uuid, name = info
            sender_id = uuid if uuid else "name:" + name
            tgt.execute(
                "INSERT INTO activity_chat(direction, sender_name, sender_id, text, private, at_ms)"
                " VALUES (?,?,?,?,?,?)",
                ("in", name, sender_id, content, 0, at_ms),
            )
        else:
            # 她自己在游戏公屏说的话：本库没有她的固定代号，发送者留空，方向是 out
            tgt.execute(
                "INSERT INTO activity_chat(direction, sender_name, sender_id, text, private, at_ms)"
                " VALUES (?,?,?,?,?,?)",
                ("out", "", "", content, 0, at_ms),
            )
        _mark_imported(tgt, source_row_id, now_ms)
        counts["imported"] += 1


# ----- 互动：game_player_interactions → activity_milestones -----
# kind 是 greet / gift / spar / together / helped；summary 用人话陈述，fact 里的
# 原文引用（他说过的话、切磋结果、一起做的事）拼进 summary。


def _interaction_summary(kind: str, name: str, fact: dict[str, object]) -> str:
    phrase = _INTERACTION_PHRASES.get(kind, f"有过互动（{kind}）")
    if kind == "gift":
        summary = f"{name} 送过东西"
    else:
        summary = f"和 {name} {phrase}"
    detail = ""
    if kind == "greet":
        count = fact.get("count")
        if isinstance(count, int) and not isinstance(count, bool) and count > 1:
            detail = f"（{count} 次）"
    elif isinstance(fact.get("result"), str) and fact["result"]:
        detail = f"（{fact['result']}）"
    else:
        for key in ("said", "title", "what"):
            value = fact.get(key)
            if isinstance(value, str) and value.strip():
                detail = f"：「{_quote_excerpt(value)}」"
                break
    return summary + detail


def migrate_interactions(
    src: sqlite3.Connection, tgt: sqlite3.Connection, report: MigrationReport, now_ms: int
) -> None:
    counts = report.section("interactions")
    if not _table_exists(src, "game_player_interactions"):
        report.note("game_player_interactions 表不存在，跳过互动记录")
        return
    players_by_id = {
        int(row["id"]): str(row["name"] or "").strip() for row in src.execute("SELECT id, name FROM game_players")
    }
    for row in src.execute("SELECT * FROM game_player_interactions ORDER BY at_ms, id"):
        source_row_id = f"game_player_interactions:{row['id']}"
        if _already_imported(tgt, source_row_id):
            counts["skipped"] += 1
            continue
        at_ms = _as_ms(row["at_ms"])
        if at_ms is None:
            counts["skipped"] += 1
            continue
        player_id = row["player_id"]
        name = players_by_id.get(int(player_id), "") if player_id is not None else ""
        if not name:
            counts["skipped"] += 1
            continue
        try:
            fact = json.loads(str(row["fact"] or "{}"))
            if not isinstance(fact, dict):
                fact = {}
        except ValueError:
            fact = {}
        summary = _interaction_summary(str(row["kind"]), name, fact)
        tgt.execute(
            "INSERT INTO activity_milestones(kind, summary, occurred_at_ms) VALUES (?,?,?)",
            ("interaction", summary, at_ms),
        )
        _mark_imported(tgt, source_row_id, now_ms)
        counts["imported"] += 1


# ----- 约定：commitments → commitments -----
# Amaidesu 的约定挂 target_player_id（game_players 主键），这里换算成本库按 UUID 认的
# player_uuid；对全体或对不上人的记空串。closed / void 的结案时刻用 updated_at_ms 兜底
# （Amaidesu 没有单独的结案时刻列）。


def migrate_commitments(src: sqlite3.Connection, tgt: sqlite3.Connection, report: MigrationReport, now_ms: int) -> None:
    counts = report.section("commitments")
    if not _table_exists(src, "commitments"):
        report.note("commitments 表不存在，跳过约定")
        return
    uuid_by_player_id = {
        int(row["id"]): str(row["uuid"] or "").strip() for row in src.execute("SELECT id, uuid FROM game_players")
    }
    for row in src.execute("SELECT * FROM commitments ORDER BY created_at_ms, id"):
        source_row_id = f"commitments:{row['id']}"
        if _already_imported(tgt, source_row_id):
            counts["skipped"] += 1
            continue
        status = str(row["status"])
        if status not in (COMMITMENT_OPEN, COMMITMENT_CLOSED, COMMITMENT_VOID):
            counts["skipped"] += 1
            continue
        created_at_ms = _as_ms(row["created_at_ms"])
        if created_at_ms is None:
            counts["skipped"] += 1
            continue
        player_uuid = (
            uuid_by_player_id.get(int(row["target_player_id"]), "") if row["target_player_id"] is not None else ""
        )
        closed_at_ms = _as_ms(row["updated_at_ms"]) if status != COMMITMENT_OPEN else None
        tgt.execute(
            "INSERT INTO commitments(player_uuid, content, status, created_at_ms, closed_at_ms) VALUES (?,?,?,?,?)",
            (player_uuid, str(row["what"]), status, created_at_ms, closed_at_ms),
        )
        _mark_imported(tgt, source_row_id, now_ms)
        counts["imported"] += 1


# ----- 规矩：game_work_docs.pinned_rules → rules -----
# Amaidesu 没有独立的规矩表，跨场次持久化的钉住规矩存在 game_work_docs.pinned_rules
# （JSON 字符串数组，按 game + save_id 一行）；save_id 就是本库的存档编号，原样对上。
# 每条规矩的建立时刻没有单独记录，用该行的 updated_at_ms。


def migrate_rules(src: sqlite3.Connection, tgt: sqlite3.Connection, report: MigrationReport, now_ms: int) -> None:
    counts = report.section("rules")
    if not _table_exists(src, "game_work_docs"):
        report.note("game_work_docs 表不存在，跳过规矩")
        return
    columns = {row["name"] for row in src.execute("PRAGMA table_info(game_work_docs)")}
    if "pinned_rules" not in columns:
        report.note("game_work_docs 没有 pinned_rules 列（旧版 Amaidesu），跳过规矩")
        return
    for row in src.execute("SELECT * FROM game_work_docs ORDER BY game, save_id"):
        game = str(row["game"])
        save_id = str(row["save_id"])
        updated_at_ms = _as_ms(row["updated_at_ms"])
        rules = _parse_json_list(row["pinned_rules"])
        for index, content in enumerate(rules):
            source_row_id = f"game_work_docs:{game}:{save_id}:{index}"
            if _already_imported(tgt, source_row_id):
                counts["skipped"] += 1
                continue
            if updated_at_ms is None:
                counts["skipped"] += 1
                continue
            tgt.execute(
                "INSERT INTO rules(save_id, content, created_at_ms) VALUES (?,?,?)",
                (save_id, content, updated_at_ms),
            )
            _mark_imported(tgt, source_row_id, now_ms)
            counts["imported"] += 1


def migrate(source_path: Path, target_path: Path, *, dry_run: bool) -> MigrationReport:
    """执行迁移，返回统计；目标库在 dry_run 时完全不被写入。"""
    if not source_path.exists():
        raise FileNotFoundError(f"源库文件不存在：{source_path}")
    uri = source_path.resolve().as_uri() + "?mode=ro"
    src = sqlite3.connect(uri, uri=True)
    src.row_factory = sqlite3.Row
    store = open_local_store(target_path)
    if store is None:
        src.close()
        raise RuntimeError(f"目标库打不开：{target_path}")
    tgt = store.raw_connection()
    report = MigrationReport()
    now_ms = int(time.time() * 1000)
    try:
        tgt.execute("BEGIN")
        migrate_players(src, tgt, report, now_ms)
        _migrate_chat(src, tgt, report, now_ms)
        migrate_interactions(src, tgt, report, now_ms)
        migrate_commitments(src, tgt, report, now_ms)
        migrate_rules(src, tgt, report, now_ms)
        if dry_run:
            tgt.execute("ROLLBACK")
        else:
            tgt.execute("COMMIT")
    except BaseException:
        tgt.execute("ROLLBACK")
        raise
    finally:
        src.close()
        store.close()
    return report


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = migrate(Path(args.source), Path(args.target), dry_run=args.dry_run)
    except (FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    print(("（dry-run，未写入目标库）" if args.dry_run else "迁移完成") + "\n" + report.render())
    return 0


if __name__ == "__main__":
    sys.exit(main())
