"""MaiGO 待发队列测试：入队/读取/重写的次序与坏行跳过，不联网。"""

from __future__ import annotations

from pathlib import Path

from maicraft.maigo_pending import ITEM_CHECKIN, ITEM_EVENT, MaigoPendingQueue, PendingItem


def make_item(kind: str = ITEM_EVENT, key: str = "speech:1", checkout_id: str = "") -> PendingItem:
    return PendingItem(kind=kind, idempotency_key=key, payload={"kind": "speech"}, checkout_id=checkout_id)


def test_append_then_load_keeps_order(tmp_path: Path) -> None:
    queue = MaigoPendingQueue(tmp_path / "maigo_pending.jsonl")
    queue.append(make_item(key="a"))
    queue.append(make_item(kind=ITEM_CHECKIN, key="b", checkout_id="co-1"))

    items = queue.load()

    assert [item.idempotency_key for item in items] == ["a", "b"]
    assert items[0].kind == ITEM_EVENT
    assert items[1].kind == ITEM_CHECKIN
    assert items[1].checkout_id == "co-1"
    assert items[1].payload == {"kind": "speech"}


def test_load_missing_file_returns_empty(tmp_path: Path) -> None:
    assert MaigoPendingQueue(tmp_path / "none.jsonl").load() == []


def test_load_skips_corrupt_lines(tmp_path: Path) -> None:
    path = tmp_path / "maigo_pending.jsonl"
    good = '{"kind": "event", "idempotency_key": "a", "payload": {}}'
    path.write_text(good + "\n不是 JSON 的一行\n" + '{"kind": "event", "payload": {}}\n', encoding="utf-8")

    items = MaigoPendingQueue(path).load()

    assert len(items) == 1
    assert items[0].idempotency_key == "a"


def test_replace_empty_deletes_file(tmp_path: Path) -> None:
    path = tmp_path / "maigo_pending.jsonl"
    queue = MaigoPendingQueue(path)
    queue.append(make_item())

    queue.replace([])

    assert not path.exists()


def test_replace_rewrites_remaining_in_order(tmp_path: Path) -> None:
    queue = MaigoPendingQueue(tmp_path / "maigo_pending.jsonl")
    queue.append(make_item(key="a"))
    queue.append(make_item(key="b"))
    queue.append(make_item(key="c"))

    items = queue.load()
    queue.replace([items[2], items[0]])

    assert [item.idempotency_key for item in queue.load()] == ["c", "a"]
