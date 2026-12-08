"""LLM 调用观测：一次调用的旁路出账与正文出库。

一次 LLM 调用（成功或失败）产出两份观测：

- **活动记录两行**：``activity_usage``（仅成功且带 usage 的调用一行，带
  缓存/思考 token 与费用列）与 ``activity_llm_calls``（每次调用一行，
  成功失败都写）。落库走 :class:`maicraft.storage.LocalStore`，失败只告警
  不阻断调用链。
- **请求正文**：完整 messages/工具调用/响应正文写
  ``logs/llm_requests/`` 按小时 JSONL；库里只留 ``preview_text``。

与调用编排（选模型、重试、故障切换）零共享：引擎在成功/失败出口各调一次
:meth:`LlmCallRecorder.record`，本类自己完成其余一切。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from maicraft.llm.payload import GenerateRequest, Response, ToolCall
from maicraft.llm.request_log import append_llm_request_log
from maicraft.storage import LocalStore
from maicraft.utils.logger import get_logger

__all__ = ["LlmCallRecorder", "calculate_cost", "build_prompt_preview"]

logger = get_logger("LlmObservation")

# 预览摘要长度（字符）：库里一行"一眼认出"的口径，避免摘要列自身膨胀
_PREVIEW_MAX_CHARS = 50


def build_prompt_preview(request: Optional[GenerateRequest]) -> str:
    """从请求取预览摘要：最后一条有正文的消息（与触发语境最接近），截取固定长度。"""
    if request is None:
        return ""
    for message in reversed(request.messages):
        lines: List[str] = []
        for piece in message.parts:
            if isinstance(piece, str):
                lines.append(piece)
            elif piece.type == "text":
                lines.append(piece.text)
            elif piece.type == "image":
                lines.append("[图片内容已省略]")
        text = "\n".join(line for line in lines if line).strip()
        if text:
            return text[:_PREVIEW_MAX_CHARS]
    return ""


def get_model_price(model_prices: Dict[str, Dict[str, Any]], model_identifier: str) -> Optional[Dict[str, Any]]:
    """按模型标识精确匹配价格配置（不做模糊匹配——误匹配会算错费用）。"""
    return model_prices.get(model_identifier)


def calculate_cost(
    model_prices: Dict[str, Dict[str, Any]],
    model_identifier: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    cache_hit_tokens: int = 0,
    cache_miss_tokens: int = 0,
) -> Dict[str, Any]:
    """计算一次调用的 token 费用（费用唯一口径 = 模型注册项的定价字段）。

    分段口径：缓存命中按 ``cache_price_in``、未命中按 ``price_in``、输出按
    ``price_out``（每百万 token）。仅当价格表条目声明分段口径
    （``cache != "none"``）且 ``cache_price_in > 0`` 时启用分段——显式双条件
    防呆，缺一即整单退回全价。分段模式下端点未上报缓存字段时未命中按
    ``prompt − hit`` 反推兜底（上报数据不收缩，只向上补齐）。
    价格查不到时 ``has_price=False`` 记 0，不做模糊匹配。
    """
    price_config = get_model_price(model_prices, model_identifier)
    if not price_config:
        logger.warning(f"模型 {model_identifier} 未找到价格配置，本次调用费用记 0（不做模糊匹配）")
        return {"has_price": False, "cost": 0.0, "message": f"模型 {model_identifier} 未找到价格配置"}

    price_in = float(price_config.get("price_in", 0.0) or 0.0)
    price_out = float(price_config.get("price_out", 0.0) or 0.0)
    cache_price_in = float(price_config.get("cache_price_in", 0.0) or 0.0)
    cache_mode = str(price_config.get("cache", "none") or "none")
    if cache_mode != "none" and cache_price_in > 0:
        miss_tokens = cache_miss_tokens
        if cache_hit_tokens + miss_tokens < prompt_tokens:
            miss_tokens = prompt_tokens - cache_hit_tokens
        cost_in = (cache_hit_tokens / 1000000.0) * cache_price_in + (miss_tokens / 1000000.0) * price_in
    else:
        cost_in = (prompt_tokens / 1000000.0) * price_in
    cost_out = (completion_tokens / 1000000.0) * price_out
    return {"has_price": True, "cost": cost_in + cost_out, "cost_in": cost_in, "cost_out": cost_out}


def _tool_calls_to_protocol(tool_calls: List[ToolCall]) -> List[Dict[str, Any]]:
    """中立 ToolCall → OpenAI 嵌套 dict 形态（正文文件的落盘形状）。"""
    return [
        {
            "id": tc.id,
            "type": "function",
            "function": {"name": tc.name, "arguments": tc.arguments},
            **(
                {"raw_arguments": tc.raw_arguments, "arguments_error": tc.arguments_error}
                if tc.arguments_error is not None
                else {}
            ),
        }
        for tc in tool_calls
    ]


class LlmCallRecorder:
    """一次 LLM 调用的观测出库：两行活动记录 + 请求正文 JSONL。

    依赖全部构造器注入：本地存储（可为 None = 不落库）与日志目录（可为
    None = 不写正文）。价格表按引用注入，引擎重建表时原地更新，引用始终有效。
    """

    def __init__(
        self,
        store: Optional[LocalStore],
        model_prices: Dict[str, Dict[str, Any]],
        logs_dir: Optional[Path],
        request_log_retention_days: int = 30,
    ) -> None:
        self._store = store
        self._model_prices = model_prices
        self._logs_dir = logs_dir
        self._request_log_retention_days = request_log_retention_days

    def record(
        self,
        *,
        request_id: str,
        profile_name: str,
        model_name: str,
        model_identifier: str,
        request: Optional[GenerateRequest],
        result: Response,
        started_at_ms: int,
        duration_ms: int,
    ) -> None:
        """一次调用（成功或失败）的出账单一入口。

        ``activity_llm_calls`` 每次调用一行（成功失败都写）；成功且带 usage
        的调用再写一行 ``activity_usage``。``model_name`` 必须用引擎侧的模型
        注册名——上游/网关会在响应的 model 字段里回自己的别名，响应名一旦
        入库会污染计价查表与费用归因口径。任何落库/出库失败只告警，不阻断调用链。
        """
        try:
            self._record(
                request_id, profile_name, model_name, model_identifier, request, result, started_at_ms, duration_ms
            )
        except Exception as exc:  # noqa: BLE001 - 观测是旁路，失败不影响调用链
            logger.warning(f"LLM 调用观测出库失败（已忽略）: {type(exc).__name__}: {exc}")

    def _record(
        self,
        request_id: str,
        profile_name: str,
        model_name: str,
        model_identifier: str,
        request: Optional[GenerateRequest],
        result: Response,
        started_at_ms: int,
        duration_ms: int,
    ) -> None:
        usage = result.usage
        u = usage.model_dump() if usage is not None else {}
        hit = u.get("cache_hit_tokens")
        miss = u.get("cache_miss_tokens")
        reasoning_tokens = u.get("reasoning_tokens")
        # None = provider 未上报，落库归 0；与上报了 0 不必区分（库列非空默认 0）
        cost_info = calculate_cost(
            self._model_prices,
            model_identifier,
            int(u.get("prompt_tokens", 0)),
            int(u.get("completion_tokens", 0)),
            cache_hit_tokens=int(hit or 0),
            cache_miss_tokens=int(miss or 0),
        )
        cost = float(cost_info.get("cost", 0.0))

        if self._store is not None:
            self._store.record_llm_call(
                request_id=request_id,
                started_at_ms=started_at_ms,
                duration_ms=duration_ms,
                profile_name=profile_name,
                model_name=model_name,
                success=result.success,
                error=result.error or "",
                prompt_tokens=int(u.get("prompt_tokens", 0)),
                completion_tokens=int(u.get("completion_tokens", 0)),
                total_tokens=int(u.get("total_tokens", 0)),
                cache_hit_tokens=int(hit or 0),
                cache_miss_tokens=int(miss or 0),
                reasoning_tokens=int(reasoning_tokens or 0),
                cost=cost,
                preview_text=build_prompt_preview(request),
            )
            if result.success and usage is not None:
                self._store.record_usage(
                    model_name,
                    int(u.get("prompt_tokens", 0)),
                    int(u.get("completion_tokens", 0)),
                    int(u.get("total_tokens", 0)),
                    started_at_ms,
                    cache_hit_tokens=int(hit or 0),
                    cache_miss_tokens=int(miss or 0),
                    reasoning_tokens=int(reasoning_tokens or 0),
                    cost=cost,
                )

        if self._logs_dir is not None:
            payload: Dict[str, Any] = {
                "request_id": request_id,
                "timestamp_ms": started_at_ms,
                "profile_name": profile_name,
                "model_name": model_name,
                "success": result.success,
                "error": result.error,
                "system": request.system if request is not None else None,
                "messages": [m.model_dump() for m in request.messages] if request is not None else None,
                "tools": [t.model_dump() for t in request.tools] if request is not None and request.tools else None,
                "response_content": result.content,
                "reasoning_content": result.reasoning_content,
                "tool_calls": _tool_calls_to_protocol(result.tool_calls),
                "usage_raw_json": result.usage_raw_json,
            }
            append_llm_request_log(
                self._logs_dir,
                payload,
                timestamp_ms=started_at_ms,
                retention_days=self._request_log_retention_days,
            )
