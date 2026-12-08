"""停机日志的测试：收尾时写一行字段齐全的 JSON、追加不覆盖、写失败不影响退出。

测试里用固定假时刻，不依赖真实时间。
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from maicraft.main import write_shutdown_log

WALL_NOW = dt.datetime(2026, 12, 8, 12, 30, 45, tzinfo=dt.timezone(dt.timedelta(hours=8)))


def test_shutdown_log_writes_one_json_line_with_all_fields(tmp_path: Path) -> None:
    shutdown_dir = tmp_path / "shutdown"
    write_shutdown_log(shutdown_dir, reason="SIGTERM", state="quiet", duration_ms=1234, wall_now=WALL_NOW)
    lines = (shutdown_dir / "20261208.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record == {
        "timestamp_ms": int(WALL_NOW.timestamp() * 1000),
        "reason": "SIGTERM",
        "state": "quiet",
        "duration_ms": 1234,
    }


def test_shutdown_log_appends_without_overwriting(tmp_path: Path) -> None:
    shutdown_dir = tmp_path / "shutdown"
    write_shutdown_log(shutdown_dir, reason="SIGTERM", state="present", duration_ms=100, wall_now=WALL_NOW)
    write_shutdown_log(shutdown_dir, reason="SIGINT", state="standby", duration_ms=200, wall_now=WALL_NOW)
    lines = (shutdown_dir / "20261208.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["reason"] == "SIGINT"


def test_shutdown_log_write_failure_does_not_raise(tmp_path: Path) -> None:
    # shutdown 被同名文件占着，目录建不出来，写入必然失败；不应抛异常
    (tmp_path / "shutdown").write_text("")
    write_shutdown_log(tmp_path / "shutdown", reason="SIGTERM", state="standby", duration_ms=0, wall_now=WALL_NOW)
