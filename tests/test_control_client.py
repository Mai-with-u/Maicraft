"""mod 的 /control 控制接口客户端测试：基址推导与错误码映射，全部走假 HTTP 层，不联网。"""

import json

import pytest

from maicraft.control_client import (
    ControlClient,
    ControlRejected,
    ControlUnavailable,
    control_base_url,
)
from tests.fakes import FakeControlHttp


def make_client(http: FakeControlHttp, *, base_url: str = "http://127.0.0.1:8766", token: str = "") -> ControlClient:
    return ControlClient(base_url, bearer_token=token, sender=http)


# 基址推导


def test_base_url_strips_mcp_path():
    assert control_base_url("http://127.0.0.1:8766/mcp") == "http://127.0.0.1:8766"


def test_base_url_keeps_host_without_path():
    assert control_base_url("http://127.0.0.1:8766") == "http://127.0.0.1:8766"


def test_base_url_keeps_explicit_port_and_longer_path():
    assert control_base_url("https://host.example.com:9000/some/prefix/mcp") == "https://host.example.com:9000"


def test_base_url_drops_query():
    assert control_base_url("http://127.0.0.1:8766/mcp?token=x") == "http://127.0.0.1:8766"


# 请求与鉴权头


async def test_status_sends_get_with_bearer_token_when_set():
    http = FakeControlHttp()
    http.reply("GET", "/control/status", 200, json.dumps({"ok": True, "data": {"server_bot": "idle"}}))
    client = make_client(http, token="secret-token")

    result = await client.status()

    method, url, body, headers = http.requests[0]
    assert method == "GET"
    assert url == "http://127.0.0.1:8766/control/status"
    assert body is None
    assert headers == {"Authorization": "Bearer secret-token"}
    assert result == {"ok": True, "data": {"server_bot": "idle"}}


async def test_empty_token_sends_no_authorization_header():
    http = FakeControlHttp()
    http.reply("GET", "/control/status", 200, "{}")
    client = make_client(http)

    await client.status()

    _, _, _, headers = http.requests[0]
    assert headers == {}


async def test_wake_sends_post_body():
    http = FakeControlHttp()
    http.reply("POST", "/control/wake", 200, json.dumps({"ok": True, "accepted": True}))
    client = make_client(http)

    result = await client.wake(reason="玩家上线", duration_seconds=1800, idle_timeout_seconds=300)

    method, url, body, _ = http.requests[0]
    assert method == "POST"
    assert url == "http://127.0.0.1:8766/control/wake"
    assert body == {"reason": "玩家上线", "duration_seconds": 1800, "idle_timeout_seconds": 300}
    assert result == {"ok": True, "accepted": True}


async def test_wake_omits_duration_fields_when_not_given():
    http = FakeControlHttp()
    http.reply("POST", "/control/wake", 200, "{}")
    client = make_client(http)

    await client.wake(reason="定时唤醒")

    _, _, body, _ = http.requests[0]
    assert body == {"reason": "定时唤醒"}


async def test_sleep_sends_mode_and_reason():
    http = FakeControlHttp()
    http.reply("POST", "/control/sleep", 200, json.dumps({"ok": True}))
    client = make_client(http)

    await client.sleep(mode="force", reason="直播开始了")

    _, _, body, _ = http.requests[0]
    assert body == {"mode": "force", "reason": "直播开始了"}


# 不可达


async def test_connect_error_maps_to_unavailable():
    http = FakeControlHttp()
    http.send_error = ConnectionRefusedError("连接被拒绝")
    client = make_client(http)

    with pytest.raises(ControlUnavailable, match="不可达"):
        await client.status()


async def test_timeout_error_maps_to_unavailable():
    http = FakeControlHttp()
    http.send_error = TimeoutError("超时")
    client = make_client(http)

    with pytest.raises(ControlUnavailable):
        await client.wake(reason="x")


# 状态码映射


async def test_409_with_subcode_is_reported():
    http = FakeControlHttp()
    http.reply(
        "POST",
        "/control/wake",
        409,
        json.dumps({"ok": False, "error": {"code": "client_online", "message": "已有客户端在线"}}),
    )
    client = make_client(http)

    with pytest.raises(ControlRejected) as excinfo:
        await client.wake(reason="x")

    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "client_online"
    assert "已有客户端在线" in str(excinfo.value)


async def test_409_handing_over_subcode_is_reported_verbatim():
    http = FakeControlHttp()
    http.reply(
        "POST",
        "/control/wake",
        409,
        json.dumps({"ok": False, "error": {"code": "handing_over", "message": "正在交接"}}),
    )
    client = make_client(http)

    with pytest.raises(ControlRejected) as excinfo:
        await client.wake(reason="x")

    assert excinfo.value.code == "handing_over"


async def test_403_from_route_error_body_carries_subcode():
    http = FakeControlHttp()
    http.reply(
        "POST",
        "/control/sleep",
        403,
        json.dumps({"ok": False, "error": {"code": "outside_allowed_window", "message": "不在允许时段"}}),
    )
    client = make_client(http)

    with pytest.raises(ControlRejected) as excinfo:
        await client.sleep(mode="graceful", reason="x")

    assert excinfo.value.status_code == 403
    assert excinfo.value.code == "outside_allowed_window"


async def test_403_plain_text_body_still_gets_outside_allowed_window():
    """传输层（路由之外）的 403 回纯文本：按状态码补出子码。"""
    http = FakeControlHttp()
    http.reply("POST", "/control/sleep", 403, "Forbidden")
    client = make_client(http)

    with pytest.raises(ControlRejected) as excinfo:
        await client.sleep(mode="graceful", reason="x")

    assert excinfo.value.code == "outside_allowed_window"


async def test_503_subcode_from_body_is_reported():
    http = FakeControlHttp()
    http.reply(
        "POST",
        "/control/wake",
        503,
        json.dumps({"ok": False, "error": {"code": "low_tps", "message": "TPS 太低"}}),
    )
    client = make_client(http)

    with pytest.raises(ControlRejected) as excinfo:
        await client.wake(reason="x")

    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "low_tps"


async def test_503_disabled_subcode_is_reported_verbatim():
    http = FakeControlHttp()
    http.reply(
        "POST",
        "/control/wake",
        503,
        json.dumps({"ok": False, "error": {"code": "disabled", "message": "控制接口未启用"}}),
    )
    client = make_client(http)

    with pytest.raises(ControlRejected) as excinfo:
        await client.wake(reason="x")

    assert excinfo.value.code == "disabled"


async def test_503_plain_text_body_has_empty_subcode():
    http = FakeControlHttp()
    http.reply("POST", "/control/wake", 503, "Service Unavailable")
    client = make_client(http)

    with pytest.raises(ControlRejected) as excinfo:
        await client.wake(reason="x")

    assert excinfo.value.code == ""
    assert "Service Unavailable" in excinfo.value.message


async def test_200_response_ignores_unknown_fields():
    http = FakeControlHttp()
    http.reply(
        "GET",
        "/control/status",
        200,
        json.dumps({"ok": True, "state": "awake", "extra_unknown": {"a": 1}, "another": 2}),
    )
    client = make_client(http)

    result = await client.status()

    assert result["ok"] is True
    assert result["state"] == "awake"
    assert "extra_unknown" in result, "未知字段宽松处理：原样留在结果里，上层自行取舍"


async def test_200_non_json_body_maps_to_unavailable():
    http = FakeControlHttp()
    http.reply("GET", "/control/status", 200, "<html>oops</html>")
    client = make_client(http)

    with pytest.raises(ControlUnavailable, match="不是 JSON"):
        await client.status()
