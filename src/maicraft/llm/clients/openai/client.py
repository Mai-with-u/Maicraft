"""OpenAI 兼容 API 客户端，唯一的厂商适配端实现。"""

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    RateLimitError,
)

from maicraft.llm.clients.openai.arguments import decode_tool_call
from maicraft.llm.clients.openai.compat import build_openai_compatible_client_config
from maicraft.llm.errors import FatalError, LLMError, LLMTimeoutError, RetryableError
from maicraft.llm.interrupt import guarded_call
from maicraft.llm.payload import (
    GenerateRequest,
    ImagePart,
    Message,
    Reasoning,
    Response,
    TextPart,
    ToolSpec,
    Usage,
)
from maicraft.llm.reasoning import ReasoningParseMode, split_reasoning
from maicraft.llm.stall import StreamStallGuard
from maicraft.utils.logger import get_logger

# 具体的 SDK 异常集合：客户端翻译处只捕获这些类型并翻译为分类异常
_TRANSLATABLE_SDK_ERRORS = (APITimeoutError, APIConnectionError, RateLimitError, APIStatusError)

# 无参数工具的协议兜底 schema：OpenAI 兼容端点普遍严格要求 function.parameters
# 为 type:object 的 JSON Schema（DeepSeek 对 null/缺失直接 400 拒绝整个请求），
# 中立 ToolSpec 允许 parameters=None（"无参数"），由本适配层负责补齐协议形态
_EMPTY_OBJECT_SCHEMA: Dict[str, Any] = {"type": "object", "properties": {}}

# 流式降级重发的适用范围：只留传输层故障（连接失败 / 读超时）——换个请求形态
# （不发 stream）也许能成。服务端明确拒绝（4xx/5xx）重发同一份请求只是再浪费
# 一次上游请求，那类失败在流式路径内就按语义分类，直接交回上层
_STREAM_FALLBACK_ERRORS = (APIConnectionError, APITimeoutError)

# 错误消息携带的服务端响应体长度上限：足够容纳拒绝原因原文，又不撑爆日志单行
_MAX_ERROR_DETAIL_CHARS = 500
# 表达"关闭思考"的 reasoning_effort 取值集合（大小写无关）
_DISABLE_REASONING_EFFORTS: frozenset[str] = frozenset({"none", "off", "disabled"})


def _server_error_detail(exc: BaseException) -> str:
    """提取服务端错误响应文本（压成单行、超长截断），供错误消息携带定位上下文。

    SDK 的 APIStatusError 把响应体解析进 ``body``（4xx 时是服务端给出的
    拒绝原因原文），缺失时回退异常自身的 message。
    """
    body = getattr(exc, "body", None)
    text = " ".join(str(body).split()) if body else " ".join(str(exc).split())
    if len(text) > _MAX_ERROR_DETAIL_CHARS:
        text = text[:_MAX_ERROR_DETAIL_CHARS] + "…（截断）"
    return text


class OpenAIClient:
    """OpenAI 兼容 API 客户端。

    按 provider 维度共享：构造时只持有连接信息（base_url/api_key/headers/retry），
    model 由每次调用通过 ``model`` 参数传入。
    """

    def __init__(
        self,
        config: Dict[str, Any],
        *,
        stall_guard_factory: Optional[Callable[[], StreamStallGuard]] = None,
    ) -> None:
        """``stall_guard_factory``：构造流式停滞守卫的工厂（测试注入可控时钟的守卫）。"""
        self.config = dict(config)
        self.logger = get_logger(self.__class__.__name__)
        client_config = build_openai_compatible_client_config(config)
        api_key = client_config.api_key or "sk-dummy"
        if not client_config.api_key or client_config.api_key == "your-api-key":
            self.logger.warning(
                f"provider {config.get('name', 'default')!r} 的 API Key 未配置，请在 config.toml 的 [[llm.providers]] 中设置"
            )
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=client_config.base_url,
            default_headers=client_config.default_headers or None,
            default_query=client_config.default_query or None,
            # 长生成持续等待服务端完成，放弃等待与用户取消由外层任务负责。
            timeout=None,
        )
        # provider 级默认（profile 显式给值时覆盖）
        self.temperature = config.get("temperature", 0.2)
        # 流式停滞守卫的构造入口：缺省用真实时钟与真实等待
        self._stall_guard_factory = stall_guard_factory or StreamStallGuard
        self.logger.info(f"OpenAI 客户端初始化完成 (端点: {client_config.base_url})")

    async def cleanup(self) -> None:
        """关掉底层 HTTP 连接；没有可清理的资源时静默返回。"""
        close = getattr(self.client, "close", None)
        if close is None:
            return
        result = close()
        if asyncio.iscoroutine(result):
            await result

    # === 中立 payload 契约（引擎入口）：payload ↔ OpenAI 协议形状的双向翻译 ===

    @staticmethod
    def _translate_sdk_error(exc: Exception) -> LLMError:
        """把 OpenAI SDK 异常翻译为错误分类异常（分类产出只在客户端，引擎只消费）。

        - 超时 → LLMTimeoutError（切下一个模型）
        - 限流 429 / 服务端 5xx / 网络连接失败 → RetryableError（有上限重试）
        - 参数错误 400 / 鉴权失败 401 等其余 HTTP 状态 → FatalError（不重试），
          携带服务端响应体原文（截断）——拒绝原因是定位参数问题的第一手证据
        """
        if isinstance(exc, APITimeoutError):
            return LLMTimeoutError("LLM 请求超时", original=exc)
        if isinstance(exc, RateLimitError):
            return RetryableError("请求过于频繁（429），稍后重试", original=exc)
        if isinstance(exc, APIConnectionError):
            return RetryableError("网络连接失败，请检查网络或端点可达性", original=exc, is_connection_error=True)
        if isinstance(exc, APIStatusError):
            status = exc.status_code
            if status == 429 or status >= 500:
                return RetryableError(f"服务端临时性失败（HTTP {status}）", original=exc)
            return FatalError(
                f"请求被服务端拒绝（HTTP {status}）：{_server_error_detail(exc)}，重试无意义",
                original=exc,
                status_code=status,
            )
        # 防御：调用方应传入 _TRANSLATABLE_SDK_ERRORS 内的类型
        return FatalError(f"未识别的 SDK 异常: {type(exc).__name__}", original=exc)

    @staticmethod
    def _ensure_not_empty(result: Response) -> None:
        """空响应（无内容且无工具调用）视为临时性失败，归入 Retryable 由引擎重试。"""
        if not result.content and not result.tool_calls:
            completion_tokens = result.usage.completion_tokens if result.usage is not None else "unknown"
            raise RetryableError(
                f"响应内容为空（finish_reason={result.finish_reason or 'unknown'}, "
                f"completion_tokens={completion_tokens}, reasoning_chars={len(result.reasoning_content or '')}）"
            )

    @staticmethod
    def _part_to_openai(part: Any) -> Dict[str, Any]:
        """单个中立片段 → OpenAI content 片段（文本直出，图像转 image_url）

        裸字符串是中立契约里文本的简写形式（``Part`` 联合类型），必须与
        ``TextPart`` 等价处理——引擎归一化文本消息时产出的正是这种形态。
        """
        if isinstance(part, str):
            return {"type": "text", "text": part}
        if isinstance(part, TextPart):
            return {"type": "text", "text": part.text}
        if isinstance(part, ImagePart):
            return {"type": "image_url", "image_url": {"url": part.image}}
        raise TypeError(f"未知的消息片段类型: {type(part).__name__}")

    @classmethod
    def _message_to_openai(cls, message: Message) -> Dict[str, Any]:
        """中立 Message → OpenAI 消息 dict。

        assistant 既往发起的调用还原为 ``tool_calls``（arguments 回到协议要求
        的 JSON 字符串形态），tool 观察还原 ``tool_call_id``——喂回多轮工具
        循环时这两项是协议合法性前提，缺则服务端拒绝整个消息序列。
        """
        contents = [cls._part_to_openai(p) for p in message.parts]
        result: Dict[str, Any] = {"role": message.role, "content": contents}
        if message.tool_calls:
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
                for call in message.tool_calls
            ]
        if message.tool_call_id:
            result["tool_call_id"] = message.tool_call_id
        if contents and all(c["type"] == "text" for c in contents):
            content: Any = "".join(c["text"] for c in contents)
            result["content"] = content
        if message.role == "assistant" and message.reasoning is not None:
            cls._attach_reasoning(result, message.reasoning)
        return result

    @staticmethod
    def _attach_reasoning(result: Dict[str, Any], reasoning: Reasoning) -> None:
        """把上一步的思考按收到时的格式写回 assistant 消息。

        独立字段写成 ``reasoning_content``；从正文 ``<think>`` 标签切出来的
        包回正文开头，与模型当初输出的正文一致。引擎已按模型开关和产出模型
        筛过，走到这里的思考都该发出。
        """
        if reasoning.format == "field":
            result["reasoning_content"] = reasoning.text
            return
        tag = f"<think>{reasoning.text}</think>"
        content = result.get("content")
        if isinstance(content, list) and content:
            result["content"] = [{"type": "text", "text": tag}, *content]
        else:
            result["content"] = tag + (content if isinstance(content, str) else "")

    @classmethod
    def _request_to_openai_messages(
        cls,
        request: GenerateRequest,
        *,
        fill_empty_reasoning: bool = False,
    ) -> List[Dict[str, Any]]:
        """GenerateRequest → OpenAI messages 列表（system 置于首条）。

        ``fill_empty_reasoning``：当前调用处于原生字段思考模式且开启回传时，历史里由别的模型
        （故障切换期间）生成的工具调用步已被引擎剥去外源思考，线协议仍要求 ``assistant`` 工具调用
        消息携带 ``reasoning_content`` 键（可为空串），缺失会被服务端 400 拒收。
        """
        messages: List[Dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for message in request.messages:
            wire = cls._message_to_openai(message)
            if fill_empty_reasoning and wire.get("role") == "assistant" and wire.get("tool_calls"):
                wire.setdefault("reasoning_content", "")
            messages.append(wire)
        return messages

    @staticmethod
    def _is_deepseek_target(model: str, base_url: str) -> bool:
        """判断当前请求是否指向 DeepSeek 模型或官方/兼容 DeepSeek 端点。"""
        return "deepseek" in (model or "").lower() or "deepseek" in (base_url or "").lower()

    @staticmethod
    def _is_disable_reasoning_effort(reasoning_effort: Optional[str]) -> bool:
        """判断思考强度档位是否显式要求关闭思考（none / off / disabled）。"""
        return isinstance(reasoning_effort, str) and reasoning_effort.strip().lower() in _DISABLE_REASONING_EFFORTS

    def _needs_empty_reasoning_field(self, request: GenerateRequest, model: str) -> bool:
        """当前请求在跨模型切换后是否需要给缺思考的工具调用步补空 ``reasoning_content``。

        触发条件：模型开启了思考回传，解析模式不是关闭或标签内嵌，也不是严格禁未知字段的官方 OpenAI 端点；
        且满足任一思考态判据——本段历史已有该模型的原生字段思考、解析模式显式设为 ``native``、
        ``extra_body`` 启用了 ``thinking``，或 DeepSeek / Kimi / 智谱类端点处于推理模型或开启了 ``reasoning_effort``。
        """
        if not request.reasoning_echo:
            return False
        mode = ReasoningParseMode(self.config.get("reasoning_parse_mode", "auto"))
        if mode in (ReasoningParseMode.NONE, ReasoningParseMode.THINK_TAG):
            return False
        base_url = str(self.config.get("base_url") or "").lower()
        if "api.openai.com" in base_url:
            return False
        if any(
            msg.role == "assistant" and msg.reasoning is not None and msg.reasoning.format == "field"
            for msg in request.messages
        ):
            return True
        if mode is ReasoningParseMode.NATIVE:
            return True
        # 本次请求显式要求关闭思考时，不因历史/端点启发式再强塞空 reasoning_content
        if self._is_disable_reasoning_effort(request.reasoning_effort):
            return False
        extra_body = self.config.get("extra_body")
        thinking_extra = (
            isinstance(extra_body, dict)
            and isinstance(extra_body.get("thinking"), dict)
            and extra_body["thinking"].get("type") not in ("disabled", False)
        )
        if thinking_extra:
            return True
        has_effort = bool(isinstance(request.reasoning_effort, str) and request.reasoning_effort.strip())
        target = f"{model.lower()} {base_url}"
        if "reasoner" in model.lower():
            return True
        if any(vendor in target for vendor in ("deepseek", "moonshot", "kimi", "bigmodel", "zhipu", "glm")):
            return has_effort or "thinking" in model.lower()
        return False

    @staticmethod
    def _tool_spec_to_openai(spec: ToolSpec) -> Dict[str, Any]:
        """中立 ToolSpec → 项目内扁平工具定义（create 前再做 OpenAI 协议包装）

        ``parameters`` 空值（None/{} = 无参数工具）兜底为空对象 schema——
        严格端点（DeepSeek 等）对非 object schema 直接 400 拒绝整个请求。
        """
        return {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters or _EMPTY_OBJECT_SCHEMA,
        }

    def _apply_reasoning_effort_and_extra_body(
        self,
        request_params: Dict[str, Any],
        reasoning_effort: Optional[str],
        *,
        model: str = "",
    ) -> None:
        """把思考强度档位与 provider 级方言逃生舱按"设了才发"原则合入请求参数。

        ``reasoning_effort`` 非 None 且非空串 → 常规端点写入 ``request_params["reasoning_effort"]``；
        当目标为 DeepSeek 模型/端点且档位显式要求关闭思考（``none`` / ``off`` / ``disabled``）时，
        翻译为 DeepSeek 协议支持的 ``extra_body.thinking = {"type": "disabled"}`` 且不下发顶层
        ``reasoning_effort``，避免原生端点拒收或被 provider 既有 thinking 配置覆盖。
        ``self.config["extra_body"]`` 为非空 dict 时浅拷贝后合入，避免污染配置原文。
        """
        raw_extra = self.config.get("extra_body")
        merged_extra: Dict[str, Any] = dict(raw_extra) if isinstance(raw_extra, dict) and raw_extra else {}
        if isinstance(reasoning_effort, str) and reasoning_effort.strip():
            effort = reasoning_effort.strip()
            base_url = str(self.config.get("base_url") or "")
            if self._is_disable_reasoning_effort(effort) and self._is_deepseek_target(model, base_url):
                # DeepSeek 端点关闭思考需走 thinking.type=disabled，顶层传 reasoning_effort=none 易被 400/422 拒收
                merged_extra["thinking"] = {"type": "disabled"}
            else:
                request_params["reasoning_effort"] = effort
        if merged_extra:
            request_params["extra_body"] = merged_extra

    @staticmethod
    def _extract_usage(vendor_usage: Any) -> Optional[Usage]:
        """厂商响应 usage → 中立 Usage（缓存 / 思考字段归一化在此完成）。

        缓存上报两种风格都收：
        - OpenAI 风格 ``prompt_tokens_details.cached_tokens`` → ``cache_hit_tokens``；
          OpenAI 不上报 miss 时按 ``max(prompt_tokens - hit, 0)`` 反推填充
          ``cache_miss_tokens``，避免分段计价把 hit 也按全价算
        - DeepSeek 风格 ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens`` 同名直取
        双字段路径不走反推（DeepSeek 自报 miss）；响应对象属性缺失一律用
        getattr 兜底，兼容 SDK 模型与测试桩。

        思考 token 两种风格都收（OpenAI 风格 ``completion_tokens_details.reasoning_tokens``
        与 DeepSeek 同名）；未上报则保持 None = 未上报，与 ``cache_*_tokens``
        的"未上报"语义一致。
        """
        if vendor_usage is None:
            return None

        def _get(name: str, default: Any = None) -> Any:
            if isinstance(vendor_usage, dict):
                return vendor_usage.get(name, default)
            return getattr(vendor_usage, name, default)

        usage = Usage(
            prompt_tokens=int(_get("prompt_tokens", 0) or 0),
            completion_tokens=int(_get("completion_tokens", 0) or 0),
            total_tokens=int(_get("total_tokens", 0) or 0),
        )
        details = _get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else getattr(details, "cached_tokens", None)
        ds_hit = _get("prompt_cache_hit_tokens")
        ds_miss = _get("prompt_cache_miss_tokens")
        if ds_hit is not None:
            usage.cache_hit_tokens = int(ds_hit)
        elif cached is not None:
            usage.cache_hit_tokens = int(cached)
        if ds_miss is not None:
            usage.cache_miss_tokens = int(ds_miss)
        elif cached is not None and usage.cache_hit_tokens is not None:
            # OpenAI 单字段：未报 miss 时按 prompt_tokens 减去 hit 反推，保证分段计价有 miss 部分
            usage.cache_miss_tokens = max(usage.prompt_tokens - usage.cache_hit_tokens, 0)
        # 思考 token：OpenAI 风格走 completion_tokens_details；DeepSeek 同名字段。
        # 两条路径任一上报即填入；未上报则保持 None（与缓存字段同语义）。
        completion_details = _get("completion_tokens_details")
        comp_reasoning = (
            completion_details.get("reasoning_tokens")
            if isinstance(completion_details, dict)
            else getattr(completion_details, "reasoning_tokens", None)
        )
        deepseek_reasoning = _get("completion_reasoning_tokens") or _get("reasoning_tokens")
        if deepseek_reasoning is not None:
            usage.reasoning_tokens = int(deepseek_reasoning)
        elif comp_reasoning is not None:
            usage.reasoning_tokens = int(comp_reasoning)
        return usage

    @staticmethod
    def _vendor_usage_to_raw_json(vendor_usage: Any) -> Optional[str]:
        """厂商响应 usage → JSON 字符串（观测追溯用兜底）。

        SDK 模型对象（``CompletionUsage``）经 ``model_dump`` 转 dict 再 JSON 化；
        dict 直接 JSON 化；其他兜底为 None。失败仅记 debug，返回 None 时上层视为无
        raw 可用——不阻断调用链。
        """
        if vendor_usage is None:
            return None
        payload: Any
        if isinstance(vendor_usage, dict):
            payload = vendor_usage
        elif hasattr(vendor_usage, "model_dump"):
            try:
                payload = vendor_usage.model_dump()
            except Exception:
                return None
        elif hasattr(vendor_usage, "__dict__"):
            payload = vars(vendor_usage)
        else:
            return None
        try:
            return json.dumps(payload, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return None

    async def generate(
        self,
        request: GenerateRequest,
        *,
        model: str,
        on_delta: Optional[Callable[[str, str], None]] = None,
        interrupt_flag: Optional[asyncio.Event] = None,
    ) -> Response:
        """中立契约聊天请求：payload → OpenAI 协议翻译后执行。

        生成参数只信请求对象字段——引擎已在单点把显式参数与 profile 档
        默认值定序写进 ``request``，这里不再有自己的兜底分支。
        """
        tools = [self._tool_spec_to_openai(t) for t in request.tools] or None
        fill_empty = self._needs_empty_reasoning_field(request, model)
        return await self._chat_impl(
            self._request_to_openai_messages(request, fill_empty_reasoning=fill_empty),
            model=model,
            temperature=request.temperature,
            reasoning_effort=request.reasoning_effort,
            tools=tools,
            interrupt_flag=interrupt_flag,
            on_delta=on_delta,
            strict_tool_arguments=request.strict_tool_arguments,
        )

    async def _chat_impl(
        self,
        messages: List[Dict[str, Any]],
        *,
        model: str,
        temperature: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        interrupt_flag: Optional[asyncio.Event] = None,
        on_delta: Optional[Callable[[str, str], None]] = None,
        strict_tool_arguments: bool = False,
    ) -> Response:
        """聊天调用实现：直出中立 Response；SDK 异常翻译为错误分类异常后抛出（不自行重试）。

        on_delta 非 None 时走流式传输：SSE 逐帧接收、边收边回调，流结束后
        组装完整 Response 返回（传输层流式、语义层整段）。
        流式请求因传输层故障（连接失败 / 读超时）失败时降级为非流式一次性调用
        （回调不触发）；服务端明确拒绝时按错误分类直接上抛，不重发。
        """
        use_streaming = on_delta is not None and self.config.get("supports_streaming", True)
        if on_delta is not None and use_streaming:
            try:
                return await self._chat_streaming(
                    messages,
                    model=model,
                    temperature=temperature,
                    reasoning_effort=reasoning_effort,
                    tools=tools,
                    interrupt_flag=interrupt_flag,
                    on_delta=on_delta,
                    strict_tool_arguments=strict_tool_arguments,
                )
            except asyncio.CancelledError:
                raise
            except LLMError:
                # 完整收流后的内容校验已完成错误分类，统一交给引擎重试，避免每轮再加一次非流式请求。
                raise
            except _STREAM_FALLBACK_ERRORS as e:
                self.logger.warning(f"流式请求失败，降级为非流式: {e}")
                # 落到下方非流式路径

        try:
            request_params: Dict[str, Any] = {
                "model": model,
                "messages": messages,
                # 显式零温度也是调用方选择，只有 None 才采用客户端默认值。
                "temperature": self.temperature if temperature is None else temperature,
            }
            self._apply_reasoning_effort_and_extra_body(request_params, reasoning_effort, model=model)
            if tools:
                request_params["tools"] = self._normalize_tool_definitions(tools)
                request_params["tool_choice"] = "auto"
            self.logger.debug(f"发送 LLM 请求: {request_params}")
            response = await guarded_call(
                lambda: self.client.chat.completions.create(**request_params),
                interrupt_flag=interrupt_flag,
            )
            message = response.choices[0].message
            raw_content = message.content or ""
            content, reasoning_content, reasoning_format = split_reasoning(
                raw_content,
                getattr(message, "reasoning_content", None),
                ReasoningParseMode(self.config.get("reasoning_parse_mode", "auto")),
            )
            usage = self._extract_usage(response.usage)
            tool_calls = [
                decode_tool_call(
                    tool_call.id,
                    tool_call.function.name,
                    tool_call.function.arguments,
                    strict=strict_tool_arguments,
                )
                for tool_call in (message.tool_calls or [])
            ]
            result = Response(
                success=True,
                content=content,
                tool_calls=tool_calls,
                model=response.model,
                usage=usage,
                reasoning_content=reasoning_content,
                reasoning_format=reasoning_format,
                finish_reason=getattr(response.choices[0], "finish_reason", None),
                usage_raw_json=self._vendor_usage_to_raw_json(response.usage),
            )
            self._ensure_not_empty(result)
            return result
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as e:
            # 服务端或传输层返回超时错误时，保留故障切换所需的原因分类。
            raise LLMTimeoutError("LLM 请求超时", original=e) from e
        except _TRANSLATABLE_SDK_ERRORS as e:
            raise self._translate_sdk_error(e) from e

    async def _chat_streaming(
        self,
        messages: List[Dict[str, Any]],
        *,
        model: str,
        temperature: Optional[float],
        reasoning_effort: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]],
        interrupt_flag: Optional[asyncio.Event],
        on_delta: Callable[[str, str], None],
        strict_tool_arguments: bool = False,
    ) -> Response:
        """流式传输路径：SSE 逐帧接收，reasoning/content 增量实时回调，最终组装完整响应。

        增量三分：reasoning 外发回调；content 外发回调（调用方自行取舍）；
        tool call arguments 碎片只在客户端拼接成完整 JSON，不外发。
        """
        request_params: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            # 流式与普通调用采用同样的优先级，不能把零温度误判成缺省。
            "temperature": self.temperature if temperature is None else temperature,
            "stream": True,
            # usage 随末帧返回；端点不认这个参数时会在 create 阶段被明确拒绝，
            # 那属于不可恢复失败（重发同一份请求仍会被拒），不做非流式降级
            "stream_options": {"include_usage": True},
        }
        self._apply_reasoning_effort_and_extra_body(request_params, reasoning_effort, model=model)
        if tools:
            request_params["tools"] = self._normalize_tool_definitions(tools)
            request_params["tool_choice"] = "auto"

        # 停滞守卫：连续一段时间内没有任何输出块即判定上游挂死，按失败交回上层。
        # 计时从请求发出算起——建连阶段同样不产出任何输出块。
        guard = self._stall_guard_factory()
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        # index -> {"id": str, "name": str, "arguments": list[str]}（arguments 碎片按序拼接）
        tool_states: Dict[int, Dict[str, Any]] = {}
        usage: Optional[Usage] = None
        usage_raw: Optional[str] = None
        model_name: Optional[str] = None
        finish_reason: Optional[str] = None
        stream = None
        try:
            stream = await guard.wait_for(self.client.chat.completions.create(**request_params))
            iterator = stream.__aiter__()
            while True:
                try:
                    chunk = await guard.wait_for(iterator.__anext__())
                except StopAsyncIteration:
                    break
                if interrupt_flag is not None and interrupt_flag.is_set():
                    # 中断不构成完整响应，不能把已经接收的部分参数交给工具执行器。
                    raise asyncio.CancelledError
                if getattr(chunk, "usage", None) is not None:
                    usage = self._extract_usage(chunk.usage)
                    usage_raw = self._vendor_usage_to_raw_json(chunk.usage)
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                if getattr(choices[0], "finish_reason", None) is not None:
                    finish_reason = choices[0].finish_reason
                model_name = getattr(chunk, "model", None) or model_name
                delta = choices[0].delta
                # 原生 reasoning 字段（DeepSeek R1 系）；<think> 内嵌型不走此路径，
                # 其思考随 content 外发、最终由 split_reasoning 统一切分
                reasoning_piece = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if reasoning_piece:
                    reasoning_parts.append(reasoning_piece)
                    on_delta("reasoning", reasoning_piece)
                content_piece = getattr(delta, "content", None)
                if content_piece:
                    content_parts.append(content_piece)
                    on_delta("content", content_piece)
                tool_deltas = getattr(delta, "tool_calls", None) or []
                for tc_delta in tool_deltas:
                    state = tool_states.setdefault(tc_delta.index, {"id": "", "name": "", "arguments": []})
                    if tc_delta.id:
                        state["id"] = tc_delta.id
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None and fn.name:
                        state["name"] = fn.name
                    if fn is not None and fn.arguments:
                        state["arguments"].append(fn.arguments)
                if reasoning_piece or content_piece or tool_deltas:
                    # 有输出：停滞计时归零（工具调用参数碎片同样是模型在产出）
                    guard.note_output()
        except APIStatusError as e:
            # 服务端明确拒绝：按语义分类（4xx → FatalError，重试无意义）后上抛。
            # 重发同一份请求只是再浪费一次上游请求，不做非流式降级。
            raise self._translate_sdk_error(e) from e
        finally:
            if stream is not None:
                try:
                    await stream.aclose()
                except Exception as e:  # noqa: BLE001 - 关流失败不影响已收到的内容
                    self.logger.debug(f"关闭流失败（已忽略）: {e}")

        raw_content = "".join(content_parts)
        native_reasoning = "".join(reasoning_parts) or None
        content, reasoning_content, reasoning_format = split_reasoning(
            raw_content,
            native_reasoning,
            ReasoningParseMode(self.config.get("reasoning_parse_mode", "auto")),
        )
        tool_calls = [
            decode_tool_call(state["id"], state["name"], "".join(state["arguments"]), strict=strict_tool_arguments)
            for index in sorted(tool_states)
            for state in [tool_states[index]]
        ]
        result = Response(
            success=True,
            content=content,
            tool_calls=tool_calls,
            model=model_name or model,
            usage=usage,
            reasoning_content=reasoning_content,
            reasoning_format=reasoning_format,
            finish_reason=finish_reason,
            usage_raw_json=usage_raw,
        )
        self._ensure_not_empty(result)
        return result

    @staticmethod
    def _normalize_tool_definitions(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把内部扁平工具定义规范化为 OpenAI 协议形态。

        项目内工具定义统一用扁平结构 {name, description, parameters}；
        OpenAI 协议要求 {"type": "function", "function": {...}} 包装。
        部分严格端点会拒绝扁平格式（400: missing field `type`），
        已带 type 字段的定义原样保留。
        """
        normalized: List[Dict[str, Any]] = []
        for tool in tools:
            if "type" in tool:
                normalized.append(tool)
            else:
                normalized.append(
                    {
                        "type": "function",
                        "function": {
                            "name": tool.get("name", ""),
                            "description": tool.get("description", ""),
                            # 缺键 / None / 空 dict 都不是合法 JSON Schema，
                            # 统一兜底为空对象 schema（严格端点会 400 拒收）
                            "parameters": tool.get("parameters") or _EMPTY_OBJECT_SCHEMA,
                        },
                    }
                )
        return normalized
