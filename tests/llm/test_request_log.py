"""请求正文 JSONL 的落盘时序：每条写完即关闭句柄，不依赖停机时的额外 flush。

``append_llm_request_log`` 用上下文管理器逐条开写关：SIGTERM 收尾路径不需要
专门的 flush 步骤，最后一条写完内容就已完整落在文件里。这里用"写入后立刻
读回并解析"验证这一点（Windows 下句柄未关时同文件可读但仍以内容为准）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from maicraft.llm.request_log import append_llm_request_log


def read_lines(logs_dir: Path) -> list[dict]:
    """读出 llm_requests 下所有 JSONL 行并解析。"""
    files = sorted((logs_dir / "llm_requests").glob("*.jsonl"))
    lines: list[dict] = []
    for file in files:
        lines.extend(json.loads(line) for line in file.read_text(encoding="utf-8").splitlines() if line)
    return lines


def test_written_line_is_complete_and_readable_without_shutdown_flush(tmp_path: Path) -> None:
    """写一条之后不做任何收尾动作，文件内容就完整可读、能解析回原 payload。"""
    payload = {"request_id": "req_1", "messages": [{"role": "user", "content": "你好"}], "success": True}
    append_llm_request_log(tmp_path, payload, timestamp_ms=1700000000000)

    lines = read_lines(tmp_path)
    assert lines == [payload]


def test_same_hour_bucket_appends_not_overwrites(tmp_path: Path) -> None:
    """同一小时桶的多次写入追加在同一文件里，顺序保留。"""
    append_llm_request_log(tmp_path, {"request_id": "req_1"}, timestamp_ms=1700000000000)
    append_llm_request_log(tmp_path, {"request_id": "req_2"}, timestamp_ms=1700000000500)

    assert [line["request_id"] for line in read_lines(tmp_path)] == ["req_1", "req_2"]


def test_different_hour_buckets_use_separate_files(tmp_path: Path) -> None:
    """不同小时的写入按小时分桶成不同文件。"""
    append_llm_request_log(tmp_path, {"request_id": "req_1"}, timestamp_ms=1700000000000)
    append_llm_request_log(tmp_path, {"request_id": "req_2"}, timestamp_ms=1700003600000)

    files = sorted((tmp_path / "llm_requests").glob("*.jsonl"))
    assert len(files) == 2


# === 超期文件的轮转清理（retention_days） ===


def _bucket_file(logs_dir: Path, bucket: str) -> Path:
    return logs_dir / "llm_requests" / f"{bucket}.jsonl"


def test_expired_files_are_deleted_when_new_hour_file_is_created(tmp_path: Path) -> None:
    """落出一个新的小时文件时清理超期旧文件：旧文件被删，当次新文件保留。"""
    old_bucket = datetime.fromtimestamp(1700000000).strftime("%Y%m%d-%H")
    old_file = _bucket_file(tmp_path, old_bucket)
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text('{"request_id": "old"}\n', encoding="utf-8")

    append_llm_request_log(tmp_path, {"request_id": "new"}, timestamp_ms=1800000000000, retention_days=30)

    assert not old_file.exists()
    assert _bucket_file(tmp_path, datetime.fromtimestamp(1800000000).strftime("%Y%m%d-%H")).exists()


def test_files_within_retention_are_kept(tmp_path: Path) -> None:
    """保留期内的文件不删。"""
    recent_bucket = datetime.fromtimestamp(1799999000).strftime("%Y%m%d-%H")
    recent_file = _bucket_file(tmp_path, recent_bucket)
    recent_file.parent.mkdir(parents=True, exist_ok=True)
    recent_file.write_text('{"request_id": "recent"}\n', encoding="utf-8")

    append_llm_request_log(tmp_path, {"request_id": "new"}, timestamp_ms=1800000000000, retention_days=30)

    assert recent_file.exists()


def test_retention_zero_keeps_everything(tmp_path: Path) -> None:
    """retention_days=0 表示永久保留，不删任何文件。"""
    old_bucket = datetime.fromtimestamp(1700000000).strftime("%Y%m%d-%H")
    old_file = _bucket_file(tmp_path, old_bucket)
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text('{"request_id": "old"}\n', encoding="utf-8")

    append_llm_request_log(tmp_path, {"request_id": "new"}, timestamp_ms=1800000000000, retention_days=0)

    assert old_file.exists()


def test_same_hour_rewrite_does_not_retrigger_cleanup(tmp_path: Path) -> None:
    """同一小时桶的后续写入不重复触发清理（清理只在新小时文件落出时做一次）。"""
    append_llm_request_log(tmp_path, {"request_id": "first"}, timestamp_ms=1800000000000, retention_days=30)
    old_bucket = datetime.fromtimestamp(1700000000).strftime("%Y%m%d-%H")
    old_file = _bucket_file(tmp_path, old_bucket)
    old_file.write_text('{"request_id": "old"}\n', encoding="utf-8")

    append_llm_request_log(tmp_path, {"request_id": "second"}, timestamp_ms=1800000000500, retention_days=30)

    assert old_file.exists()


def test_deletion_failure_is_swallowed_with_warning(tmp_path: Path) -> None:
    """超期文件删不掉（如同名目录占住文件名）只跳过并告警，不向写入方抛异常。"""
    blocked = _bucket_file(tmp_path, datetime.fromtimestamp(1700000000).strftime("%Y%m%d-%H"))
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.mkdir()  # 目录占住 .jsonl 文件名，unlink 必然失败

    append_llm_request_log(tmp_path, {"request_id": "new"}, timestamp_ms=1800000000000, retention_days=30)

    assert _bucket_file(tmp_path, datetime.fromtimestamp(1800000000).strftime("%Y%m%d-%H")).exists()
