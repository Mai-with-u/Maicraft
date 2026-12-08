"""请求正文出库：一次调用的完整请求与响应写成 JSONL，按小时一个文件。

完整 messages/工具调用/响应正文不进数据库（正文大），落
``logs/llm_requests/YYYYMMDD-HH.jsonl``，库里只留预览摘要；库行经
``request_id`` 与这里的一行 JSON 关联。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict


def append_llm_request_log(logs_dir: Path, payload: Dict[str, Any], *, timestamp_ms: int) -> None:
    """把一次调用的正文追加上到按小时命名的 JSONL 文件。

    文件名用本地时刻的小时桶（``YYYYMMDD-HH.jsonl``）；目录不存在就建。
    写失败向调用方抛出——正文出库是旁路观测，由调用方吸收异常只告警。
    """
    bucket = datetime.fromtimestamp(timestamp_ms / 1000).strftime("%Y%m%d-%H")
    target_dir = logs_dir / "llm_requests"
    target_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False, default=str)
    with (target_dir / f"{bucket}.jsonl").open("a", encoding="utf-8") as f:
        f.write(line + "\n")
