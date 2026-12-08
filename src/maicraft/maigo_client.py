"""连接 MaiGO 服务的 REST 接口客户端。

MaiGO 是联动部署时的服务端：场次签出/心跳/签入、经历事件上报、上下文视图与召回
视图都在这里发请求。鉴权用单共享 Bearer 令牌（配置里的 ``[maigo].token``，留空时
不发 Authorization 头，服务端对空令牌放行）。

错误处理与 :mod:`maicraft.control_client` 同型：连接被拒、超时、响应体不是约定的
JSON 都抛 :class:`MaigoUnavailable`（稍后重试即可）；MaiGO 用 HTTP 状态码表达的
拒绝不算异常，原样把状态码和解析出的响应体交回调用方，由调用方按状态码分类处置。
"""

from __future__ import annotations

import json
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx2

from maicraft.control_client import Httpx2Sender
from maicraft.utils.logger import get_logger

logger = get_logger("MaigoClient")

DEFAULT_TIMEOUT_S = 10.0


class MaigoUnavailable(Exception):
    """连不上 MaiGO（连接被拒绝、超时、回复不是约定的 JSON）。稍后重试即可。"""


class MaigoHttpSender(Protocol):
    """MaigoClient 依赖的 HTTP 层：发一个请求，回状态码与响应体原文。测试里用假件替换。"""

    async def send(
        self, method: str, url: str, json_body: dict[str, Any] | None, headers: dict[str, str]
    ) -> tuple[int, str]: ...


class MaigoClient:
    """MaiGO 的 REST 接口客户端。所有方法都要在事件循环里调用。"""

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: str = "",
        sender: MaigoHttpSender | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.bearer_token = bearer_token
        self._sender: MaigoHttpSender = sender or Httpx2Sender(timeout_s=DEFAULT_TIMEOUT_S)

    async def checkout(self, body: dict[str, Any]) -> tuple[int, Any]:
        """场次签出（POST /api/v1/sessions/checkout），回（状态码, 响应体）。"""
        return await self._request("POST", "/api/v1/sessions/checkout", body)

    async def heartbeat(self, checkout_id: str, body: dict[str, Any]) -> tuple[int, Any]:
        """场中心跳（POST /api/v1/sessions/{checkout_id}/heartbeat）。"""
        return await self._request("POST", f"/api/v1/sessions/{checkout_id}/heartbeat", body)

    async def checkin(self, checkout_id: str, body: dict[str, Any]) -> tuple[int, Any]:
        """场次签入（POST /api/v1/sessions/{checkout_id}/checkin）。"""
        return await self._request("POST", f"/api/v1/sessions/{checkout_id}/checkin", body)

    async def send_event(self, body: dict[str, Any]) -> tuple[int, Any]:
        """上报一条经历事件（POST /api/v1/events，单条信封）。"""
        return await self._request("POST", "/api/v1/events", body)

    async def context_view(self, params: dict[str, str]) -> tuple[int, Any]:
        """拉取上下文视图（GET /api/v1/views/context），参数经查询串下发。"""
        return await self._request("GET", "/api/v1/views/context", None, params)

    async def recall_view(self, params: dict[str, str]) -> tuple[int, Any]:
        """查召回视图（GET /api/v1/views/recall），参数经查询串下发。"""
        return await self._request("GET", "/api/v1/views/recall", None, params)

    async def close(self) -> None:
        close = getattr(self._sender, "close", None)
        if close is not None:
            await close()

    def _headers(self) -> dict[str, str]:
        if not self.bearer_token:
            return {}
        return {"Authorization": f"Bearer {self.bearer_token}"}

    async def _request(
        self, method: str, path: str, json_body: dict[str, Any] | None, params: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params)
        try:
            status_code, text = await self._sender.send(method, url, json_body, self._headers())
        except (httpx2.HTTPError, OSError) as exc:
            raise MaigoUnavailable(f"MaiGO 接口 {url} 不可达：{type(exc).__name__}: {exc}") from exc
        return status_code, _try_parse_json(text)


def _try_parse_json(text: str) -> Any:
    """把响应体解析成 JSON；不是合法 JSON 时原样回文字符串，调用方按需判别。"""
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text
