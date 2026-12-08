"""请求正文出库：一次调用的完整请求与响应写成 JSONL，按小时一个文件。

完整 messages/工具调用/响应正文不进数据库（正文大），落
``logs/llm_requests/YYYYMMDD-HH.jsonl``，库里只留预览摘要；库行经
``request_id`` 与这里的一行 JSON 关联。

正文文件是唯一按年增长到 GB 量级的数据，按保留天数删旧文件轮转：
写入新的小时文件时检查一次，超过 ``retention_days`` 的整文件删除；
``retention_days = 0`` 表示永久保留。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from maicraft.utils.logger import get_logger


def append_llm_request_log(
    logs_dir: Path,
    payload: Dict[str, Any],
    *,
    timestamp_ms: int,
    retention_days: int = 30,
) -> None:
    """把一次调用的正文追加上到按小时命名的 JSONL 文件。

    文件名用本地时刻的小时桶（``YYYYMMDD-HH.jsonl``）；目录不存在就建。
    写失败向调用方抛出——正文出库是旁路观测，由调用方吸收异常只告警。
    落出一个新的小时文件时顺带清理一次超期旧文件（每小时至多触发一次，
    不在每次写入时都扫目录）。
    """
    bucket = datetime.fromtimestamp(timestamp_ms / 1000).strftime("%Y%m%d-%H")
    target_dir = logs_dir / "llm_requests"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / f"{bucket}.jsonl"
    is_new_bucket_file = not target_file.exists()
    line = json.dumps(payload, ensure_ascii=False, default=str)
    with target_file.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    if is_new_bucket_file and retention_days > 0:
        cleanup_expired_llm_request_logs(logs_dir, retention_days, now_ms=timestamp_ms)


def cleanup_expired_llm_request_logs(logs_dir: Path, retention_days: int, *, now_ms: int) -> None:
    """删除超过保留期的正文 JSONL 文件（文件名的小时桶早于 now - retention_days 即删）。

    清理是旁路动作：单个文件删除失败只告警，不影响其余文件，也不向调用方抛出。
    """
    log = get_logger("LlmRequestLog")
    cutoff = datetime.fromtimestamp((now_ms - retention_days * 86_400_000) / 1000)
    for file in (logs_dir / "llm_requests").glob("*.jsonl"):
        try:
            file_bucket = datetime.strptime(file.stem, "%Y%m%d-%H")
        except ValueError:
            # 不符合小时桶命名的文件不归这里管，跳过
            continue
        if file_bucket >= cutoff:
            continue
        try:
            file.unlink()
            log.info(f"已删除超期的请求正文文件（保留 {retention_days} 天）: {file.name}")
        except OSError as exc:
            log.warning(f"删除请求正文文件失败（已跳过）: {file.name}: {exc}")
