"""LLM 厂商适配端调度层

引擎经由本包取得厂商客户端实现与能力方法，不直接 import 任何
``clients/<vendor>/`` 具体模块。新增厂商 = 新增 ``clients/<vendor>/`` 目录 +
在下方调度表追加一行。

注意：Ollama、LM Studio、vLLM 等本地模型都提供 OpenAI 兼容 API，
只需配置 base_url 即可复用 openai 适配端。
"""

from __future__ import annotations

from typing import Any, Callable, Dict

from maicraft.llm.clients.openai.client import OpenAIClient

__all__ = [
    "OpenAIClient",
    "get_client_impl",
    "resolve_client_method",
]

# 调度表：client_type → 客户端实现类（显式映射，新厂商在此追加一行）。
# 测试注入 fake 实现时注入 client_factory 即可，不 patch 本字典。
_CLIENT_DISPATCH: Dict[str, type] = {
    "openai": OpenAIClient,
}


def get_client_impl(client_type: str) -> type:
    """按类型从调度表获取客户端实现类（未知类型 fail-fast）。"""
    if client_type not in _CLIENT_DISPATCH:
        raise ValueError(f"未注册的客户端类型: {client_type}（调度表：{sorted(_CLIENT_DISPATCH)}）")
    return _CLIENT_DISPATCH[client_type]


# 能力调度表：方法名 → 取该能力的访问器（替代引擎层的 getattr 动态分派）。
# generate 是中立 payload 契约，也是引擎唯一的调用入口。
_CLIENT_METHODS: Dict[str, Callable[[Any], Callable[..., Any]]] = {
    "generate": lambda client: client.generate,
}


def resolve_client_method(client: Any, method: str) -> Callable[..., Any]:
    """按能力名从客户端取绑定的可调用方法（调度表显式映射，未知能力 fail-fast）。"""
    resolver = _CLIENT_METHODS.get(method)
    if resolver is None:
        raise ValueError(f"未知的客户端能力: {method}（客户端类型: {type(client).__name__}）")
    return resolver(client)
