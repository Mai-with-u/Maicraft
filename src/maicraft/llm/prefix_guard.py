"""前缀稳定性自检：相邻两次请求的稳定前缀被意外改写时记告警。

服务端前缀缓存按 token 前缀命中，稳定前缀（系统提示词 + 开局资料）里任何一个
字节变化，之后所有请求的缓存都作废、整段重算。这里把"稳定前缀保持不变"变成
可测量的：每次模型请求前把稳定前缀交给守卫，与上一次的指纹比对，在前缀中段
被改写时记一条带位置的告警。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from maicraft.utils.logger import get_logger

__all__ = ["PrefixGuard"]

logger = get_logger("LLMPrefixGuard")


def default_message_fingerprint(message: Mapping[str, Any]) -> tuple[Any, ...]:
    """一条消息的指纹：只看模型可见字段，下划线开头的内部标记不参与。

    字符串字段直接取 Python 自带哈希（字符串对象缓存自己的哈希，第二次起是
    常数开销）；其余字段（工具调用、分段正文）按 JSON 序列化哈希。指纹只在
    本进程内相邻两次请求间比较，不落盘。
    """
    parts: list[Any] = []
    for key in sorted(str(key) for key in message if not str(key).startswith("_")):
        value = message[key]
        if isinstance(value, str):
            parts.append((key, hash(value)))
        else:
            parts.append((key, hash(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))))
    return tuple(parts)


class PrefixGuard:
    """记住上一次请求的稳定前缀指纹，判断这一次是否保持不变。"""

    def __init__(
        self,
        name: str,
        fingerprint: Callable[[Mapping[str, Any]], tuple[Any, ...]] | None = None,
    ) -> None:
        """``name`` 进告警文案标明来源；``fingerprint`` 供测试注入替代指纹函数。"""
        self._name = name
        self._fingerprint = fingerprint or default_message_fingerprint
        self._previous: list[tuple[Any, ...]] = []

    def observe(self, stable: Sequence[Mapping[str, Any]]) -> str | None:
        """登记这一次的稳定前缀；相比上一次被改写时记告警并返回说明，否则返回 None。

        第一次调用只建立基线，不告警。前缀尾部追加（上一次是这一次的前缀）不算改写。
        """
        current = [self._fingerprint(message) for message in stable]
        previous, self._previous = self._previous, current
        if not previous:
            return None
        common = 0
        for old, new in zip(previous, current, strict=False):
            if old != new:
                break
            common += 1
        if common == len(previous):
            return None
        detail = (
            f"{self._name} 的稳定前缀在第 {common + 1} 条消息被改写"
            f"（上次 {len(previous)} 条，本次 {len(current)} 条），之后的前缀缓存全部失效"
        )
        logger.warning(detail)
        return detail
