"""MaiGO 待发队列：运行目录 ``data/maigo_pending.jsonl`` 一个文件。

MaiGO 不可用时的经历事件与签入请求先进这个文件（每行带幂等键与原始请求体），
恢复后由适配层按写入次序重放。重放时的处置：401/403 停下保留（令牌问题人工处理），
其他 4xx 丢弃并记日志，5xx 与网络错误保留、稍后整批重试。发送成功或丢弃的行会从
文件里去掉；进程在重放中途退出时整批会重发一遍，MaiGO 按（分支，幂等键）去重，
不会重复入库。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from maicraft.utils.logger import get_logger

logger = get_logger("MaigoPending")

# 待发条目的 kind 取值：经历事件与场次签入
ITEM_EVENT = "event"
ITEM_CHECKIN = "checkin"


@dataclass(frozen=True, slots=True)
class PendingItem:
    """待发队列里的一条：要发什么、发到哪个场次、幂等键与原始请求体。"""

    kind: str
    idempotency_key: str
    payload: dict[str, Any]
    checkout_id: str = ""


class MaigoPendingQueue:
    """基于 JSONL 文件的待发队列。文件损坏的行跳过并记日志，不挡住其余行。"""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> list[PendingItem]:
        """读出全部待发条目，按文件次序（也就是当初入队的次序）返回。"""
        if not self._path.exists():
            return []
        items: list[PendingItem] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            item = _parse_line(stripped)
            if item is not None:
                items.append(item)
            else:
                logger.warning(f"待发队列里有一行读不出来，已跳过：{stripped[:120]}")
        return items

    def append(self, item: PendingItem) -> None:
        """追加一条到文件末尾。"""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_item_to_dict(item), ensure_ascii=False) + "\n")

    def replace(self, items: list[PendingItem]) -> None:
        """用给定的条目列表整体重写文件（发送成功或已丢弃的行由此去掉）。"""
        if not items:
            if self._path.exists():
                self._path.unlink()
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for item in items:
                f.write(json.dumps(_item_to_dict(item), ensure_ascii=False) + "\n")
        tmp.replace(self._path)


def _item_to_dict(item: PendingItem) -> dict[str, Any]:
    data: dict[str, Any] = {
        "kind": item.kind,
        "idempotency_key": item.idempotency_key,
        "payload": item.payload,
    }
    if item.checkout_id:
        data["checkout_id"] = item.checkout_id
    return data


def _parse_line(line: str) -> PendingItem | None:
    """把一行还原成条目；缺关键字段或类型不对时返回 None。"""
    try:
        data = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    kind = str(data.get("kind") or "")
    key = str(data.get("idempotency_key") or "")
    payload = data.get("payload")
    if kind not in (ITEM_EVENT, ITEM_CHECKIN) or not key or not isinstance(payload, dict):
        return None
    return PendingItem(
        kind=kind,
        idempotency_key=key,
        payload=payload,
        checkout_id=str(data.get("checkout_id") or ""),
    )
