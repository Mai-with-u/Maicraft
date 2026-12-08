"""请求正文 JSONL 的落盘时序：每条写完即关闭句柄，不依赖停机时的额外 flush。

``append_llm_request_log`` 用上下文管理器逐条开写关：SIGTERM 收尾路径不需要
专门的 flush 步骤，最后一条写完内容就已完整落在文件里。这里用"写入后立刻
读回并解析"验证这一点（Windows 下句柄未关时同文件可读但仍以内容为准）。
"""

from __future__ import annotations

import json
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
