"""MaiGO 联动适配层测试：签出/心跳/签入的请求体形状、上报映射、幂等键、待发队列
的失败分类与重放、背景叠加与召回降级。全部走假 HTTP 层，不联网。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from maigo_client import HttpMaiGOClient, PendingKind, PendingQueue

from maicraft.config import MaigoConfig
from maicraft.maigo_adapter import (
    MaigoAdapter,
    MaigoContextSource,
    MaigoMemoryService,
    MaigoRecallSource,
    idempotency_key,
)
from tests.fakes import FakeMaigoHttp


def make_client(http: FakeMaigoHttp) -> HttpMaiGOClient:
    """真实客户端配假 HTTP 层：请求交给假件应答，假件抛的 OSError 当成连接失败。"""

    async def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        try:
            status, text = await http.send(request.method, str(request.url), body, dict(request.headers))
        except OSError as exc:
            raise httpx.ConnectError(str(exc)) from exc
        return httpx.Response(status, text=text)

    return HttpMaiGOClient("http://127.0.0.1:8768", transport=httpx.MockTransport(handle))


def make_adapter(
    tmp_path: Path,
    *,
    visibility: str = "group",
) -> tuple[MaigoAdapter, list[int], FakeMaigoHttp]:
    """组装被测适配层：假 HTTP 层、假墙钟（可推进）与固定场次编号。"""
    http = FakeMaigoHttp()
    wall = [1_000_000_000_000]
    config = MaigoConfig(
        enabled=True, url="http://127.0.0.1:8768", branch_id="maicraft", visibility=visibility, heartbeat_seconds=60
    )
    adapter = MaigoAdapter(
        config,
        client=make_client(http),
        pending_path=tmp_path / "maigo_pending.jsonl",
        wall_now_ms=lambda: wall[0],
        session_id_gen=lambda: "sess-1",
    )
    return adapter, wall, http


def checkout_reply(checkout_id: str = "co-1") -> str:
    return json.dumps({"checkout_id": checkout_id})


def request_bodies(http: FakeMaigoHttp, method: str, path: str) -> list[dict[str, Any]]:
    return [body for m, url, body, _headers in http.requests if m == method and url.endswith(path)]


async def checkin_body_of(adapter: MaigoAdapter, http: FakeMaigoHttp, wall: list[int]) -> dict[str, Any]:
    """结束一场次并取回发出的签入请求体（签入先入队、当场重放发出）。"""
    http.reply("POST", "/api/v1/events", 200, "{}")  # 场内攒下的经历事件先放行
    http.reply("POST", "/api/v1/sessions/co-1/checkin", 200, "{}")
    await adapter.session_end()
    bodies = request_bodies(http, "POST", "/checkin")
    assert len(bodies) == 1
    return bodies[0]


# ----- 幂等键与事件拼装 -----


def test_idempotency_key_is_stable_and_content_sensitive() -> None:
    first = idempotency_key("speech", "speech|in|Steve|你好|123")
    assert first == idempotency_key("speech", "speech|in|Steve|你好|123")
    assert first.startswith("speech:")
    assert first != idempotency_key("speech", "speech|in|Steve|你好|456")
    assert first != idempotency_key("milestone", "speech|in|Steve|你好|123")


async def test_speech_event_from_peer_has_verbatim_and_group_visibility(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    adapter.report_speech("in", "Steve", "uuid-steve", "帮我挖点钻石吧", private=False)
    http.reply("POST", "/api/v1/events", 200, "{}")
    await adapter._drain_once()

    body = request_bodies(http, "POST", "/api/v1/events")[0]
    assert body["branch_id"] == "maicraft"
    assert body["kind"] == "speech"
    assert body["actor_role"] == "peer"
    assert body["visibility"] == "group"
    assert body["verbatim"] == "帮我挖点钻石吧"
    assert body["summary"] == "Steve在公屏说：帮我挖点钻石吧"
    assert body["actors"] == [{"platform": "minecraft", "external_id": "uuid-steve", "display_name": "Steve"}]
    assert body["occurred_at_ms"] == 1_000_000_000_000
    assert body["idempotency_key"].startswith("speech:")


async def test_self_speech_and_private_visibility(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path, visibility="group")
    adapter.report_speech("out", "", "", "我来了", private=False)
    adapter.report_speech("in", "Steve", "", "悄悄话", private=True)
    http.reply("POST", "/api/v1/events", 200, "{}")
    await adapter._drain_once()

    bodies = request_bodies(http, "POST", "/api/v1/events")
    assert bodies[0]["actor_role"] == "self"
    assert bodies[0]["visibility"] == "group"
    assert bodies[0]["actors"] == []
    assert bodies[0]["summary"] == "角色在公屏说：我来了"
    assert bodies[1]["visibility"] == "private"
    assert bodies[1]["actors"] == []
    assert bodies[1]["summary"] == "Steve在私聊说：悄悄话"


async def test_interaction_carries_minecraft_actor_when_uuid_known(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    adapter.report_player_joined("Steve", "uuid-steve")
    adapter.report_player_left("Alex", "")
    http.reply("POST", "/api/v1/events", 200, "{}")
    await adapter._drain_once()

    bodies = request_bodies(http, "POST", "/api/v1/events")
    assert bodies[0]["kind"] == "interaction"
    assert bodies[0]["actors"] == [{"platform": "minecraft", "external_id": "uuid-steve", "display_name": "Steve"}]
    assert bodies[0]["summary"] == "Steve进入了服务器"
    assert bodies[1]["summary"] == "Alex离开了服务器"
    assert bodies[1]["actors"] == []


async def test_milestone_carries_save_id(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    adapter.report_milestone("挖矿：挖了 5 块原木", save_id="world-1")
    http.reply("POST", "/api/v1/events", 200, "{}")
    await adapter._drain_once()

    body = request_bodies(http, "POST", "/api/v1/events")[0]
    assert body["kind"] == "milestone"
    assert body["actor_role"] == "self"
    assert body["save_id"] == "world-1"
    assert body["summary"] == "挖矿：挖了 5 块原木"


# ----- 场次：签出、心跳、签入 -----


async def test_checkout_body_matches_contract(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 200, checkout_reply("co-1"))

    await adapter.session_begin()

    body = request_bodies(http, "POST", "/api/v1/sessions/checkout")[0]
    assert body == {
        "branch_id": "maicraft",
        "external_session_id": "sess-1",
        "kind": "rehearsal",
        "visibility": "group",
        "title": "Minecraft 服务端游玩",
        "platform": "minecraft",
        "save_id": None,
    }


async def test_checkout_failure_continues_without_maigo(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 500, "boom")

    await adapter.session_begin()

    # 没有场次编号：后续心跳不发、结束时也没有签入
    await adapter.heartbeat_once()
    await adapter.session_end()
    assert request_bodies(http, "POST", "/heartbeat") == []
    assert request_bodies(http, "POST", "/checkin") == []


async def test_heartbeat_carries_latest_save_id(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 200, checkout_reply())
    await adapter.session_begin()
    adapter.session_note_save_id("world-9")
    http.reply("POST", "/api/v1/sessions/co-1/heartbeat", 200, "{}")

    await adapter.heartbeat_once()

    body = request_bodies(http, "POST", "/heartbeat")[0]
    assert body == {"save_id": "world-9"}


async def test_heartbeat_failure_is_silent(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 200, checkout_reply())
    await adapter.session_begin()
    http.reply("POST", "/api/v1/sessions/co-1/heartbeat", 500, "boom")

    await adapter.heartbeat_once()  # 不抛异常即通过


async def test_checkin_body_matches_contract_with_overview_counts(tmp_path: Path) -> None:
    adapter, wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 200, checkout_reply())
    await adapter.session_begin()
    adapter.session_note_save_id("world-9")
    adapter.report_speech("in", "Steve", "", "你好", private=False)
    adapter.report_speech("out", "", "", "嗨", private=False)
    adapter.report_milestone("挖矿：完成", save_id="world-9")
    wall[0] = 1_000_000_000_500

    body = await checkin_body_of(adapter, http, wall)

    assert body["ended_at_ms"] == 1_000_000_000_500
    assert body["save_id"] == "world-9"
    assert body["discarded"] is False
    assert body["overview"] == "本次上线收到公屏聊天 1 条、发言 1 条，完成目标 1 个"


# ----- 待发队列：失败分类与重放 -----


def seed_pending(adapter: MaigoAdapter, keys: list[str]) -> None:
    for key in keys:
        adapter._enqueue_event(
            {
                "idempotency_key": key,
                "branch_id": "maicraft",
                "occurred_at_ms": 1,
                "kind": "speech",
                "actor_role": "peer",
                "summary": "s",
            }
        )


async def test_recovery_replays_pending_in_order(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    seed_pending(adapter, ["k1", "k2"])
    # MaiGO 一直不可用：整批保留
    http.send_error = OSError("连接被拒绝")
    await adapter._drain_once()
    assert [item.idempotency_key for item in PendingQueue(tmp_path / "maigo_pending.jsonl").load()] == ["k1", "k2"]

    # 恢复后按序重放并清空
    http.send_error = None
    http.reply("POST", "/api/v1/events", 200, "{}")
    await adapter._drain_once()
    sent_keys = [body["idempotency_key"] for body in request_bodies(http, "POST", "/api/v1/events")][-2:]
    assert sent_keys == ["k1", "k2"]
    assert PendingQueue(tmp_path / "maigo_pending.jsonl").load() == []


async def test_server_error_keeps_queue_for_retry(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    seed_pending(adapter, ["k1"])
    http.reply("POST", "/api/v1/events", 503, "unavailable")

    await adapter._drain_once()

    assert [item.idempotency_key for item in PendingQueue(tmp_path / "maigo_pending.jsonl").load()] == ["k1"]


async def test_other_4xx_is_discarded(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    seed_pending(adapter, ["k1", "k2"])
    http.reply("POST", "/api/v1/events", 422, "bad request")

    await adapter._drain_once()

    assert PendingQueue(tmp_path / "maigo_pending.jsonl").load() == []


async def test_401_stops_and_keeps_until_restart(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    seed_pending(adapter, ["k1", "k2"])
    http.reply("POST", "/api/v1/events", 401, "unauthorized")

    await adapter._drain_once()

    # 停下保留：两条都在，且后续 drain 不再发任何请求
    assert [item.idempotency_key for item in PendingQueue(tmp_path / "maigo_pending.jsonl").load()] == [
        "k1",
        "k2",
    ]
    requests_before = len(http.requests)
    await adapter._drain_once()
    assert len(http.requests) == requests_before


async def test_checkin_failure_kept_for_retry_but_4xx_discarded(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 200, checkout_reply())
    await adapter.session_begin()
    http.reply("POST", "/api/v1/sessions/co-1/checkin", 503, "unavailable")
    await adapter.session_end()
    assert [item.idempotency_key for item in PendingQueue(tmp_path / "maigo_pending.jsonl").load()] == ["checkin:co-1"]

    # 签入被 4xx 拒绝：丢弃（场次已不存在，重放没有意义）
    http.reply("POST", "/api/v1/sessions/co-1/checkin", 404, "no session")
    await adapter._drain_once()
    assert PendingQueue(tmp_path / "maigo_pending.jsonl").load() == []


async def test_mixed_batch_stops_at_first_failure_keeping_order(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    seed_pending(adapter, ["ok-1", "drop-4xx", "keep-5xx", "after"])
    http.script("POST", "/api/v1/events", 200, "{}")
    http.script("POST", "/api/v1/events", 422, "bad")
    http.script("POST", "/api/v1/events", 500, "boom")

    await adapter._drain_once()

    assert [item.idempotency_key for item in PendingQueue(tmp_path / "maigo_pending.jsonl").load()] == [
        "keep-5xx",
        "after",
    ]


# ----- 背景（context）叠加 -----


async def test_context_text_combines_stable_and_live(tmp_path: Path) -> None:
    _adapter, _wall, http = make_adapter(tmp_path)
    http.reply(
        "GET",
        "/api/v1/views/context",
        200,
        json.dumps({"brief_etag": "e1", "stable_brief": "稳定背景", "live_context": "实时动态"}),
    )
    source = MaigoContextSource(make_client(http), "maicraft", "group")

    text = await source.context_text(save_id="world-1")

    assert text == "稳定背景\n\n实时动态"
    method, url, _body, _headers = http.requests[0]
    assert method == "GET"
    assert "branch_id=maicraft" in url
    assert "save_id=world-1" in url
    assert "target_visibility=group" in url


async def test_context_uses_etag_and_reuses_unchanged_stable(tmp_path: Path) -> None:
    _adapter, _wall, http = make_adapter(tmp_path)
    http.reply(
        "GET",
        "/api/v1/views/context",
        200,
        json.dumps({"brief_etag": "e1", "stable_brief": "稳定背景", "live_context": "实时动态"}),
    )
    source = MaigoContextSource(make_client(http), "maicraft", "group")
    await source.context_text()

    http.reply(
        "GET",
        "/api/v1/views/context",
        200,
        json.dumps({"brief_etag": "e1", "stable_unchanged": True, "stable_brief": None, "live_context": "新的动态"}),
    )
    text = await source.context_text()

    assert text == "稳定背景\n\n新的动态"
    assert "if_brief_etag=e1" in http.requests[1][1]


async def test_context_failure_degrades_to_empty(tmp_path: Path) -> None:
    _adapter, _wall, http = make_adapter(tmp_path)
    http.send_error = OSError("连接被拒绝")
    source = MaigoContextSource(make_client(http), "maicraft", "group")

    assert await source.context_text() == ""


async def test_memory_service_appends_maigo_section_after_local(tmp_path: Path) -> None:
    from maicraft.agent.memory_service import DisabledMemoryService, MemoryContext

    _adapter, _wall, http = make_adapter(tmp_path)
    http.reply(
        "GET",
        "/api/v1/views/context",
        200,
        json.dumps({"brief_etag": "e1", "stable_brief": "MaiGO 的稳定背景", "live_context": ""}),
    )
    combined = MaigoMemoryService(
        DisabledMemoryService(),
        MaigoContextSource(make_client(http), "maicraft", "group"),
    )

    context = await combined.context()

    assert context.stable_brief.startswith("MaiGO 背景（其他端的记忆与动态")
    assert "MaiGO 的稳定背景" in context.stable_brief
    assert context == MemoryContext(stable_brief=context.stable_brief, live_context="")
    # 上报照旧走本地实现（Disabled 的 report_event 不做事、不抛）
    await combined.report_event("milestone", "测试")


async def test_memory_service_failure_keeps_local_only(tmp_path: Path) -> None:
    from maicraft.agent.memory_service import DisabledMemoryService

    _adapter, _wall, http = make_adapter(tmp_path)
    http.send_error = OSError("连接被拒绝")
    combined = MaigoMemoryService(
        DisabledMemoryService(),
        MaigoContextSource(make_client(http), "maicraft", "group"),
    )

    context = await combined.context()

    assert context.stable_brief == ""


# ----- 召回（recall）一路 -----


async def test_recall_source_maps_structured_hits(tmp_path: Path) -> None:
    _adapter, wall, http = make_adapter(tmp_path)
    wall[0] = 1_700_000_000_000
    http.reply(
        "GET",
        "/api/v1/views/recall",
        200,
        json.dumps(
            {
                "ok": True,
                "text": "汇总",
                "hits": [
                    {
                        "item_type": "experience",
                        "item_id": 7,
                        "text": "关于钻石的事",
                        "occurred_at_ms": 1_699_000_000_000,
                    }
                ],
            }
        ),
    )
    source = MaigoRecallSource(make_client(http), "maicraft", "group", now_ms=lambda: wall[0])

    hits = await source.search("钻石", "", None, 20)

    assert len(hits) == 1
    assert hits[0].source == "MaiGO"
    assert hits[0].text == "关于钻石的事"
    assert hits[0].at_ms == 1_699_000_000_000
    method, url, _body, _headers = http.requests[0]
    assert method == "GET"
    assert "query=" in url
    assert "days=365" in url
    assert "limit=20" in url
    assert "target_visibility=group" in url
    assert "branch_id=maicraft" in url
    assert "include_structured=true" in url


async def test_recall_days_window_from_since_ms(tmp_path: Path) -> None:
    _adapter, wall, http = make_adapter(tmp_path)
    wall[0] = 1_700_000_000_000
    http.reply("GET", "/api/v1/views/recall", 200, json.dumps({"ok": True, "text": "", "hits": []}))
    source = MaigoRecallSource(make_client(http), "maicraft", "group", now_ms=lambda: wall[0])
    three_days_ms = 3 * 24 * 60 * 60 * 1000

    await source.search("钻石", "", wall[0] - three_days_ms, 5)

    assert "days=3" in http.requests[0][1]
    assert "limit=5" in http.requests[0][1]


async def test_recall_failure_returns_empty_silently(tmp_path: Path) -> None:
    _adapter, _wall, http = make_adapter(tmp_path)
    http.send_error = OSError("连接被拒绝")
    source = MaigoRecallSource(make_client(http), "maicraft", "group", now_ms=lambda: 0)

    assert await source.search("钻石", "", None, 20) == []


def test_pending_event_items_carry_idempotency_key_and_payload(tmp_path: Path) -> None:
    adapter, _wall, _http = make_adapter(tmp_path)
    adapter.report_speech("in", "Steve", "", "你好", private=False)

    items = PendingQueue(tmp_path / "maigo_pending.jsonl").load()
    assert len(items) == 1
    assert items[0].kind == PendingKind.EVENT
    assert items[0].idempotency_key == items[0].payload["idempotency_key"]
    assert items[0].payload["verbatim"] == "你好"


# ----- 跨端控制指令通道（SSE 推送、补拉去重与回执） -----


async def test_poll_pending_commands_deduplicates_and_acks(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply(
        "GET",
        "/api/v1/branches/maicraft/commands/pending",
        200,
        json.dumps(
            {
                "branch_id": "maicraft",
                "commands": [
                    {
                        "command_id": "cmd-1",
                        "target_branch": "maicraft",
                        "source_branch": "maibot",
                        "action": "wake",
                        "reason": "群里喊 111 上号玩 MC",
                        "requester": "群友",
                        "payload": {"source": "qq"},
                    },
                    {
                        "command_id": "cmd-other",
                        "target_branch": "amaidesu",
                        "source_branch": "maibot",
                        "action": "wake",
                    },
                ],
            }
        ),
    )
    http.reply("POST", "/api/v1/branches/maicraft/commands/cmd-1/ack", 200, json.dumps({"ok": True}))

    added_first = await adapter.poll_pending_commands_once()
    added_second = await adapter.poll_pending_commands_once()
    assert added_first == 1
    assert added_second == 0  # 同 command_id 去重，不重复入队

    cmd = await adapter.next_command()
    assert cmd.command_id == "cmd-1"
    assert cmd.action == "wake"
    assert cmd.reason == "群里喊 111 上号玩 MC"
    assert cmd.requester == "群友"

    await adapter.ack_command("cmd-1", status="completed", outcome="woken", message="已上线")
    ack_bodies = request_bodies(http, "POST", "/api/v1/branches/maicraft/commands/cmd-1/ack")
    assert ack_bodies == [{"status": "completed", "outcome": "woken", "message": "已上线"}]


async def test_sse_branch_command_enqueues_without_polling(tmp_path: Path) -> None:
    http = FakeMaigoHttp()
    http.reply(
        "GET", "/api/v1/branches/maicraft/commands/pending", 200, json.dumps({"branch_id": "maicraft", "commands": []})
    )

    command = {
        "command_id": "cmd-sse-1",
        "target_branch": "maicraft",
        "source_branch": "maibot",
        "action": "wake",
        "reason": "SSE 推送上号",
        "requester": "测试玩家",
    }
    http.reply(
        "GET",
        "/api/v1/stream/notifications",
        200,
        'event: connected\ndata: {"ok": true}\n\n'
        f"event: branch_command\ndata: {json.dumps(command, ensure_ascii=False)}\n\n",
    )

    config = MaigoConfig(enabled=True, url="http://127.0.0.1:8768", branch_id="maicraft", visibility="group")
    adapter = MaigoAdapter(config, client=make_client(http), pending_path=tmp_path / "maigo_pending.jsonl")
    adapter.start_command_listener()
    try:
        cmd = await adapter.next_command()
        assert cmd.command_id == "cmd-sse-1"
        assert cmd.reason == "SSE 推送上号"
        assert cmd.requester == "测试玩家"
    finally:
        await adapter.close()


async def test_resolve_promise_returns_bool_on_http_and_error(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/promises/42/resolve", 200, json.dumps({"ok": True, "anchor_id": 42, "updated": True}))
    assert await adapter.resolve_promise(42, status="closed", note="完成啦") is True
    assert request_bodies(http, "POST", "/api/v1/promises/42/resolve") == [
        {"status": "closed", "note": "完成啦", "branch_id": "maicraft"}
    ]

    http.reply("POST", "/api/v1/promises/99/resolve", 404, json.dumps({"detail": "missing"}))
    assert await adapter.resolve_promise(99, status="void", note="找不到") is False

    http.send_error = OSError("连接超时")
    assert await adapter.resolve_promise(100, status="closed", note="网络断了") is False


async def test_relay_to_group_posts_note_signal_when_checked_in(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 200, checkout_reply("co-9"))
    await adapter.session_begin()
    http.reply("POST", "/api/v1/sessions/co-9/signals", 200, json.dumps({"ok": True}))

    content = "我被墙挡住了，谁来帮我往电解分离器倒桶水？机器在 -356,65,52"
    assert await adapter.relay_to_group(content) is True
    body = request_bodies(http, "POST", "/api/v1/sessions/co-9/signals")[0]
    assert body["direction"] == "from_live"
    assert body["kind"] == "note"
    assert body["source_branch"] == "maicraft"
    assert body["visibility"] == "group"
    assert body["reply_back"] is False
    assert body["fallback_to_promise"] is False
    assert "电解分离器" in body["content"]
    assert body["idempotency_key"] == idempotency_key("relay", content)


async def test_relay_to_group_requires_active_session(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    # 未签出时不发任何请求，直接返回 False
    assert await adapter.relay_to_group("还没上线呢") is False
    assert request_bodies(http, "POST", "/api/v1/sessions/checkout") == []


async def test_relay_to_group_failure_paths(tmp_path: Path) -> None:
    adapter, _wall, http = make_adapter(tmp_path)
    http.reply("POST", "/api/v1/sessions/checkout", 200, checkout_reply("co-1"))
    await adapter.session_begin()

    http.reply("POST", "/api/v1/sessions/co-1/signals", 500, "boom")
    assert await adapter.relay_to_group("帮我一下") is False

    http.send_error = OSError("连接超时")
    assert await adapter.relay_to_group("再试一次") is False
