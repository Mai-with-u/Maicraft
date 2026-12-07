"""Supervisor 的会话起止落库：上线记一行开始，被顶、mod 下线、进程退出各补下线原因。

复用生命周期测试的组装，本地库用真实 SQLite（临时目录），时间走假时钟与墙钟假件。
"""

from __future__ import annotations

import json
from pathlib import Path

from maicraft.storage import LocalStore, open_local_store
from maicraft.supervisor import LOGOUT_REASON, SESSION_END_KICKED, SESSION_END_MOD_OFFLINE
from tests.test_supervisor import Harness, until


def make_store(tmp_path: Path) -> LocalStore:
    store = open_local_store(tmp_path / "maicraft.db")
    assert store is not None
    return store


def session_rows(store: LocalStore) -> list:
    return store.query("SELECT * FROM activity_sessions")


async def test_session_start_recorded_on_wake(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    harness = Harness(store)
    harness.statuses("OFFLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    try:
        await until(lambda: len(session_rows(store)) == 1)
        row = session_rows(store)[0]
        assert row["started_at_ms"] is not None
        assert row["ended_at_ms"] is None
    finally:
        await harness.stop()


async def test_session_kicked_records_reason(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    harness = Harness(store)
    harness.statuses("SERVER_BOT_ONLINE", "CLIENT_ONLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    try:
        await until(lambda: harness.agent.stops == 1)
        await until(lambda: session_rows(store) and session_rows(store)[0]["ended_at_ms"] is not None)
        assert session_rows(store)[0]["end_reason"] == SESSION_END_KICKED
    finally:
        await harness.stop()


async def test_session_mod_offline_records_reason(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    harness = Harness(store)
    harness.statuses("SERVER_BOT_ONLINE", "OFFLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    try:
        await until(lambda: harness.agent.stops == 1)
        await until(lambda: session_rows(store) and session_rows(store)[0]["ended_at_ms"] is not None)
        assert session_rows(store)[0]["end_reason"] == SESSION_END_MOD_OFFLINE
    finally:
        await harness.stop()


async def test_cancel_while_online_records_logout_reason(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    harness = Harness(store)
    harness.statuses("SERVER_BOT_ONLINE")
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True, "data": {"summary": "已下线"}}))
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())
    await harness.stop()  # 模拟退出信号取消
    rows = session_rows(store)
    assert len(rows) == 1
    assert rows[0]["end_reason"] == LOGOUT_REASON
