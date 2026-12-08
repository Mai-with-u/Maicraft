"""LLM 引擎包：所有大模型调用的统一通道。

一次模型调用怎么走：调用方给消息列表与工具，引擎按用途 profile 的选型策略
定尝试顺序调用（首选模型失败按这个顺序切下一个），返回归一化的响应字典。失败处理
（重试、切换、放弃等待）与观测（用量落库、请求正文出库）都由引擎收走，
调用方只声明自己用哪个用途档（``agent`` 主档 / ``digest`` 提炼档）。

对外入口是 :class:`LLMClient`（薄接缝，输入输出沿用 OpenAI 线协议 dict
形状）；引擎本体是 :class:`LLMEngine`（中立 payload 契约）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from maicraft.llm.engine import ClientFactory, LLMEngine
from maicraft.llm.observation import LlmCallRecorder
from maicraft.utils.logger import get_logger

__all__ = ["LLMClient", "LLMEngine", "ClientFactory"]


class LLMClient:
    """模型调用的薄接缝：OpenAI 线协议 dict 进出，引擎做选型与故障切换。

    调用点只需构造一个实例并传 profile 名；`chat_messages` 的入参与返回
    沿用旧的整段对话形状（消息列表 → success/content/tool_calls/usage 字典），
    agent 主循环与后续的提炼类调用共用同一通道，只换 profile 名。
    """

    def __init__(
        self,
        llm_config: Any,
        *,
        store: Any = None,
        logs_dir: Optional[Path] = None,
        client_factory: Optional[ClientFactory] = None,
        clock: Any = None,
    ) -> None:
        """按三层配置装配引擎。

        ``llm_config`` 是配置里 ``[llm]`` 段的 pydantic 对象（providers/models/
        profiles）；``store`` 是本地存储（观测落库用，可为 None = 不落库）；
        ``logs_dir`` 是请求正文 JSONL 的根目录（None = 不写正文）；
        ``client_factory`` 与 ``clock`` 供测试注入。
        """
        self.logger = get_logger("LLMClient")
        self.engine = LLMEngine(
            llm_config.model_dump(),
            client_factory=client_factory,
            clock=clock,
        )
        # 观测出库：按引用持有引擎的价格表，费用口径与引擎一致；
        # 正文 JSONL 的保留天数取自 [llm] 配置（0 = 永久保留）
        self.engine.set_recorder(
            LlmCallRecorder(
                store,
                self.engine.model_prices,
                logs_dir,
                request_log_retention_days=int(getattr(llm_config, "request_log_retention_days", 30) or 0),
            )
        )

    async def chat_messages(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        profile: str = "agent",
        temperature: Optional[float] = None,
    ) -> Dict[str, Any]:
        """发送整段对话，返回 OpenAI 线协议形状的结果字典。

        成功时带 success、content、model（模型注册名，非响应自报名）、usage、
        finish_reason，有工具调用时还有 tool_calls；失败时 success 为 False，
        带 error、content 和 error_kind（fatal = 需要运营介入的致命故障，
        transient = 其余失败，主循环按它决定重试策略）。
        """
        response = await self.engine.generate(
            messages,
            profile=profile,
            tools=tools,
            temperature=temperature,
        )
        return self._response_to_dict(response)

    @staticmethod
    def _response_to_dict(response: Any) -> Dict[str, Any]:
        """中立 Response → 调用方用的结果字典。"""
        if not response.success:
            return {
                "success": False,
                "error": response.error,
                "content": None,
                # fault_kind 非空 = 余额/鉴权/连不上这类需要运营介入的致命故障
                "error_kind": "fatal" if response.fault_kind else "transient",
            }
        result: Dict[str, Any] = {
            "success": True,
            "content": response.content,
            "model": response.model,
            "usage": response.usage.model_dump() if response.usage is not None else None,
            "finish_reason": response.finish_reason,
            "reasoning_content": response.reasoning_content,
        }
        if response.tool_calls:
            result["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": call.raw_arguments
                        if call.raw_arguments is not None
                        else json.dumps(call.arguments, ensure_ascii=False, default=str),
                    },
                }
                for call in response.tool_calls
            ]
        return {k: v for k, v in result.items() if v is not None}

    def is_profile_visual(self, profile: str = "agent") -> bool:
        """该用途档当前主模型是否声明视觉能力。"""
        return self.engine.is_profile_visual(profile)

    def get_profile_context_window(self, profile: str = "agent") -> int:
        """该用途档可用的上下文窗口：名单内已配置窗口的最小值（0 = 都未配置）。"""
        return self.engine.get_profile_context_window(profile)

    async def cleanup(self) -> None:
        """清理引擎持有的 provider 连接。"""
        await self.engine.cleanup()
