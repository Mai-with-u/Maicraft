"""连接 MaiCraftMod 内嵌的 /control 控制接口。

mod 除 MCP 端点外还提供同源的一组 REST 控制接口：查询状态（GET /control/status）、
请求唤醒（POST /control/wake）、请求休眠（POST /control/sleep）。控制基址从 MCP 端点
地址同源推导：去掉 /mcp 路径，只留 scheme、host 和 port。鉴权与 MCP 共用同一个
Bearer 令牌。

错误按上层要区分的情形分成两类：连接拒绝或超时抛 :class:`ControlUnavailable`
（mod 不可达）；mod 用 HTTP 状态码拒绝时抛 :class:`ControlRejected`，带上状态码和
mod 给出的子码（比如 409 是 client_online 还是 handing_over，503 是 low_tps 还是
disabled，要看响应体里的 error.code）。传输层（路由之外）的错误回纯文本、路由层
的错误才是 ``{"ok": false, "error": {...}}``，这里按响应体形状分别解析，多余的
未知字段一律忽略。
"""

from __future__ import annotations

import json
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx2

from maicraft.utils.logger import get_logger

logger = get_logger("ControlClient")

DEFAULT_TIMEOUT_S = 10.0

SleepMode = Literal["graceful", "force"]


class ControlUnavailable(Exception):
    """连不上控制接口（连接被拒绝、超时、回复不是约定的 JSON）。稍后重试即可。"""


class ControlRejected(Exception):
    """mod 收到了请求但拒绝了它：带 HTTP 状态码与 mod 的错误子码。

    ``code`` 是响应体 ``error.code`` 里的子码（比如 ``client_online``、``handing_over``、
    ``outside_allowed_window``、``low_tps``、``disabled``）；响应体没给子码时是空字符串，
    上层只能按状态码处理。
    """

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(f"控制请求被拒绝（HTTP {status_code} {code}）：{message}")
        self.status_code = status_code
        self.code = code
        self.message = message


def control_base_url(mcp_url: str) -> str:
    """从 MCP 端点地址推导控制接口的同源基址：去掉路径和查询，只留 scheme、host、port。"""
    parts = urlsplit(mcp_url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


class HttpSender(Protocol):
    """ControlClient 依赖的 HTTP 层：发一个请求，回状态码与响应体原文。测试里用假件替换。"""

    async def send(
        self, method: str, url: str, json_body: dict[str, Any] | None, headers: dict[str, str]
    ) -> tuple[int, str]: ...


class Httpx2Sender:
    """用 httpx2 发请求的 HTTP 层。"""

    def __init__(self, timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        self._client = httpx2.AsyncClient(timeout=timeout_s)

    async def send(
        self, method: str, url: str, json_body: dict[str, Any] | None, headers: dict[str, str]
    ) -> tuple[int, str]:
        response = await self._client.request(method, url, json=json_body, headers=headers)
        return response.status_code, response.text

    async def close(self) -> None:
        await self._client.aclose()


class ControlClient:
    """mod 的 /control 控制接口客户端。所有方法都要在事件循环里调用。"""

    def __init__(self, base_url: str, *, bearer_token: str = "", sender: HttpSender | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.bearer_token = bearer_token
        self._sender = sender or Httpx2Sender()

    async def status(self) -> dict[str, Any]:
        """查询控制状态（GET /control/status），回复的 JSON 原样返回（未知字段忽略）。"""
        return await self._request("GET", "/control/status", None)

    async def wake(
        self,
        *,
        reason: str,
        duration_seconds: int | None = None,
        idle_timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """请求唤醒（POST /control/wake）。两个时长参数不给时不下发，由 mod 自己定。"""
        body: dict[str, Any] = {"reason": reason}
        if duration_seconds is not None:
            body["duration_seconds"] = duration_seconds
        if idle_timeout_seconds is not None:
            body["idle_timeout_seconds"] = idle_timeout_seconds
        return await self._request("POST", "/control/wake", body)

    async def sleep(self, *, mode: SleepMode, reason: str) -> dict[str, Any]:
        """请求休眠（POST /control/sleep）：mode 是 graceful（等手头的事收尾）或 force（立刻）。"""
        return await self._request("POST", "/control/sleep", {"mode": mode, "reason": reason})

    async def close(self) -> None:
        close = getattr(self._sender, "close", None)
        if close is not None:
            await close()

    def _headers(self) -> dict[str, str]:
        if not self.bearer_token:
            return {}
        return {"Authorization": f"Bearer {self.bearer_token}"}

    async def _request(self, method: str, path: str, json_body: dict[str, Any] | None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            status_code, text = await self._sender.send(method, url, json_body, self._headers())
        except (httpx2.HTTPError, OSError) as exc:
            raise ControlUnavailable(f"控制接口 {url} 不可达：{type(exc).__name__}: {exc}") from exc
        return self._parse_response(status_code, text)

    def _parse_response(self, status_code: int, text: str) -> dict[str, Any]:
        """按状态码与响应体形状解析：200 是 JSON 回复；其余按路由层的 ok:false 拿子码。"""
        if status_code == 200:
            body = _try_parse_json_object(text)
            if body is None:
                raise ControlUnavailable(f"控制接口回了 200 但响应体不是 JSON 对象：{text[:200]}")
            return body
        # 路由层的错误才是 {"ok": false, "error": {...}}；传输层（路由之外）回纯文本
        body = _try_parse_json_object(text)
        code = ""
        message = text.strip()[:200]
        if body is not None and body.get("ok") is False and isinstance(body.get("error"), dict):
            error = body["error"]
            code = str(error.get("code") or "")
            message = str(error.get("message") or message)
        elif status_code == 403:
            # 403 只有一种业务含义：不在允许的时段内
            code = "outside_allowed_window"
        raise ControlRejected(status_code, code, message)


def _try_parse_json_object(text: str) -> dict[str, Any] | None:
    """把响应体解析成 JSON 对象；不是合法 JSON 或不是对象时返回 None。"""
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None
