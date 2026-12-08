"""Supervisor 与 MaiGO 场次钩子的接缝：上线会话开始签出、被顶/mod 下线/退出签入。

单独部署（不注入钩子）时生命周期照旧，没有任何 MaiGO 动作。
"""

from __future__ import annotations

import json

from tests.fakes import FakeMaigoSessionHooks
from tests.test_supervisor import Harness, until


async def test_session_begin_and_end_called_on_kick() -> None:
    maigo = FakeMaigoSessionHooks()
    harness = Harness(maigo=maigo)
    harness.statuses("SERVER_BOT_ONLINE", "CLIENT_ONLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    try:
        await until(lambda: harness.agent.stops == 1)
        await until(lambda: maigo.calls[:2] == ["begin", "end"])
    finally:
        await harness.stop()


async def test_session_end_called_on_mod_offline() -> None:
    maigo = FakeMaigoSessionHooks()
    harness = Harness(maigo=maigo)
    harness.statuses("SERVER_BOT_ONLINE", "OFFLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    try:
        await until(lambda: harness.agent.stops == 1)
        await until(lambda: maigo.calls[:2] == ["begin", "end"])
    finally:
        await harness.stop()


async def test_session_end_called_on_cancel_while_online() -> None:
    maigo = FakeMaigoSessionHooks()
    harness = Harness(maigo=maigo)
    harness.statuses("SERVER_BOT_ONLINE")
    harness.http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True, "data": {"summary": "已下线"}}))
    harness.start()
    await until(lambda: harness.agent.entered_run.is_set())
    await harness.stop()  # 模拟退出信号取消
    assert maigo.calls[:2] == ["begin", "end"]


async def test_without_maigo_lifecycle_unchanged() -> None:
    harness = Harness()
    harness.statuses("SERVER_BOT_ONLINE", "OFFLINE")
    harness.wake_replies((200, "{}"))
    harness.start()
    try:
        await until(lambda: harness.agent.stops == 1)
        # 单独部署：会话照常开始与结束，只是没有 MaiGO 这一路
        assert harness.agent.begins == 1
    finally:
        await harness.stop()
