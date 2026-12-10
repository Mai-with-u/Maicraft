"""MaiGO REST 客户端测试：路径、鉴权头与错误分类，全部走假 HTTP 层，不联网。"""

from __future__ import annotations

import json

import pytest

from maicraft.maigo_client import MaigoClient, MaigoUnavailable
from tests.fakes import FakeControlHttp, FakeMaigoHttp


def make_client(http: FakeControlHttp, *, token: str = "") -> MaigoClient:
    return MaigoClient("http://127.0.0.1:8768", bearer_token=token, sender=http)


async def test_checkout_sends_post_with_token_header():
    http = FakeControlHttp()
    http.reply("POST", "/api/v1/sessions/checkout", 200, json.dumps({"checkout_id": "co-1"}))
    client = make_client(http, token="secret")

    status, reply = await client.checkout({"branch_id": "maicraft"})

    method, url, body, headers = http.requests[0]
    assert method == "POST"
    assert url == "http://127.0.0.1:8768/api/v1/sessions/checkout"
    assert body == {"branch_id": "maicraft"}
    assert headers == {"Authorization": "Bearer secret"}
    assert status == 200
    assert reply == {"checkout_id": "co-1"}


async def test_empty_token_sends_no_header():
    http = FakeControlHttp()
    http.reply("POST", "/api/v1/sessions/checkout", 200, "{}")
    client = make_client(http)

    await client.checkout({})

    _method, _url, _body, headers = http.requests[0]
    assert headers == {}


async def test_heartbeat_and_checkin_urls_carry_checkout_id():
    http = FakeControlHttp()
    http.reply("POST", "/api/v1/sessions/co-9/heartbeat", 200, "{}")
    http.reply("POST", "/api/v1/sessions/co-9/checkin", 200, "{}")
    client = make_client(http)

    await client.heartbeat("co-9", {"save_id": "w1"})
    await client.checkin("co-9", {"ended_at_ms": 1})

    assert http.requests[0][1].endswith("/api/v1/sessions/co-9/heartbeat")
    assert http.requests[1][1].endswith("/api/v1/sessions/co-9/checkin")


async def test_events_post_is_single_envelope():
    http = FakeControlHttp()
    http.reply("POST", "/api/v1/events", 200, "{}")
    client = make_client(http)

    await client.send_event({"kind": "speech"})

    _method, url, body, _headers = http.requests[0]
    assert url == "http://127.0.0.1:8768/api/v1/events"
    assert body == {"kind": "speech"}


async def test_view_requests_send_query_string():
    http = FakeMaigoHttp()
    http.reply("GET", "/api/v1/views/context", 200, "{}")
    http.reply("GET", "/api/v1/views/recall", 200, "{}")
    client = make_client(http)

    await client.context_view({"branch_id": "maicraft", "save_id": "w1"})
    await client.recall_view({"query": "钻石", "days": "7"})

    assert http.requests[0][1] == "http://127.0.0.1:8768/api/v1/views/context?branch_id=maicraft&save_id=w1"
    assert http.requests[1][1] == "http://127.0.0.1:8768/api/v1/views/recall?query=%E9%92%BB%E7%9F%B3&days=7"


async def test_connection_error_raises_unavailable():
    http = FakeControlHttp()
    http.reply("POST", "/api/v1/events", 200, "{}")
    http.send_error = OSError("连接被拒绝")
    client = make_client(http)

    with pytest.raises(MaigoUnavailable):
        await client.send_event({"kind": "speech"})


async def test_non_json_body_is_returned_as_text():
    http = FakeControlHttp()
    http.reply("POST", "/api/v1/events", 502, "bad gateway")
    client = make_client(http)

    status, body = await client.send_event({})

    assert status == 502
    assert body == "bad gateway"


async def test_resolve_promise_posts_exact_schema_and_url():
    http = FakeControlHttp()
    http.reply("POST", "/api/v1/promises/15/resolve", 200, json.dumps({"ok": True, "anchor_id": 15, "updated": True}))
    client = make_client(http, token="secret")

    status, reply = await client.resolve_promise(15, status="closed", note="桥修好了", branch_id="maicraft")

    method, url, body, headers = http.requests[0]
    assert method == "POST"
    assert url == "http://127.0.0.1:8768/api/v1/promises/15/resolve"
    assert body == {"status": "closed", "note": "桥修好了", "branch_id": "maicraft"}
    assert headers == {"Authorization": "Bearer secret"}
    assert status == 200
    assert reply["updated"] is True
