"""LLM 调用引擎 - 编排层

一次 LLM 调用的编排：按用途 profile 的选型策略从 ``model_list`` 定出本次
尝试顺序、单模型内重试、慢调用告警与故障切换。

设计要点：

- **选型**：按 profile 的 ``selection_strategy`` 定起始顺序——sequential 按
  model_list 原序（首个是主模型，其余是回退链）；balance 优先选累计调用
  次数最少的模型（并列按原序）；random 每次调用随机打乱（可固定种子复现）。
  策略只决定起始顺序，失败仍按这个顺序依次切下一个。
- **故障切换**：当前模型失败（不可恢复 / 超时 / 放弃等待）切下一个；
  超 ``slow_threshold_ms`` 仅告警（不切）——慢不是失败。成功后立即返回。
- **放弃等待**：默认一直等模型返回（长回复不被宿主时限掐断）；profile 设了
  ``give_up_ms`` 时，一个模型（连同它的重试）这么久没返回就收回请求、按失败切下一个。
- **告警节流**：全部模型失败与账户级错误切换两类告警各自有 5 分钟节流窗口，
  只经日志告警（一期无面板、无事件总线）。
- **厂商无关**：本模块不 import 任何厂商适配端（``clients/<vendor>/``），
  provider 客户端构造与能力解析一律经 ``clients`` 包的调度表完成。

profile 解析与 provider 池/模型索引的装配在 :mod:`maicraft.llm.bootstrap`。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

from pydantic import BaseModel

from maicraft.llm.bootstrap import (
    KNOWN_PROFILE_NAMES,
    ProfileNames,
    ResolvedModel,
    ResolvedProfile,
    build_resolved_profile,
    index_models,
    register_providers,
)
from maicraft.llm.clients import resolve_client_method
from maicraft.llm.errors import (
    FatalError,
    LLMError,
    LLMInterruptedError,
    LLMTimeoutError,
    RetryableError,
    UnsendableRequestError,
)
from maicraft.llm.interrupt import guarded_call
from maicraft.llm.payload import (
    GenerateRequest,
    ImagePart,
    Message,
    Reasoning,
    Response,
    TextPart,
    ToolCall,
    ToolSpec,
)
from maicraft.utils.logger import get_logger

__all__ = ["ClientFactory", "LLMEngine", "RetryConfig"]

# 同类运行故障告警的最小重发间隔（毫秒）：5 分钟窗口内只记第一条，
# 持续故障不把日志刷屏；窗口判定用注入时钟，测试可控
ERROR_ALERT_THROTTLE_MS = 5 * 60 * 1000

# 账户级状态码 → 给运营的行动提示文案：这类错误（欠费/未认证/无权限）故障切换
# 成功后请求照常跑，"全部模型失败"告警永远不会响，需单独提醒主档要充值/换序。
# 只收 401/402/403：400 参数错误切换也救不了，最终必然走到全部模型失败由既有告警覆盖
ACCOUNT_ERROR_STATUS_MESSAGES: Dict[int, str] = {
    401: "未认证",
    402: "余额不足",
    403: "检查权限/封禁",
}

# provider 客户端构造工厂：接收 provider 配置 dict，返回客户端实例。
# 缺省路径走 clients 调度表按 client_type 构造；测试注入替身客户端用。
ClientFactory = Callable[[Dict[str, Any]], Any]


class RetryConfig(BaseModel):
    """LLM 调用重试配置（provider 维度全局默认；profile 不覆盖）"""

    max_retries: int = 3
    base_delay: float = 1.0
    max_delay: float = 10.0


# 错误分类 → 单模型内重试决策（分类异常由 Client 产出，Engine 只消费分类，
# 不解析异常内容做二次判定）
_RETRY_DECISION_RETRY = "retry"
_RETRY_DECISION_FAILOVER = "failover"
_RETRY_DECISION_ABORT = "abort"

_RETRY_POLICY: Dict[type, str] = {
    RetryableError: _RETRY_DECISION_RETRY,
    FatalError: _RETRY_DECISION_FAILOVER,
    LLMTimeoutError: _RETRY_DECISION_FAILOVER,
    LLMInterruptedError: _RETRY_DECISION_ABORT,
}


def _classify_all_failed_fault(llm_errors: List[Optional[LLMError]]) -> Optional[str]:
    """当某用途档全部候选模型均失败时，判定是否属于需运营介入的致命不可用。

    判定顺序：402 余额不足 > 401/403 鉴权失败 > 所有候选模型均在重试后仍连不上端点。
    429、5xx、超时、空响应、400 参数错误及未分类异常均返回 None（可重试瞬时错误不误报）。
    """
    if not llm_errors:
        return None
    if any(isinstance(err, FatalError) and err.status_code == 402 for err in llm_errors):
        return "balance"
    if any(isinstance(err, FatalError) and err.status_code in (401, 403) for err in llm_errors):
        return "auth"
    if all(isinstance(err, RetryableError) and err.is_connection_error for err in llm_errors):
        return "unreachable"
    return None


# === 契约归一化（Engine 的固定职责：消费方输入 → payload → Client）===


def _content_to_parts(content: Any) -> List[Any]:
    """OpenAI 风格 content（str / 分段列表）→ 中立 parts 列表

    图像以 ``image_url`` 分段（URL 或 data URL）进对话，转成内联
    :class:`ImagePart`——maicraft 的图来自 mod 回复，直接随消息发送。
    """
    if content is None:
        # 协议允许 assistant 发起 tool_calls 时 content 为 null（无伴随文本）
        return []
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        raise TypeError(f"不支持的消息 content 类型: {type(content).__name__}")
    parts: List[Any] = []
    for piece in content:
        if isinstance(piece, str):
            parts.append(piece)
        elif isinstance(piece, dict) and piece.get("type") == "text":
            parts.append(TextPart(text=str(piece.get("text", ""))))
        elif isinstance(piece, dict) and piece.get("type") == "image_url":
            image_url = piece.get("image_url")
            url = image_url.get("url") if isinstance(image_url, dict) else image_url
            if not url:
                raise TypeError("image_url 分段缺少图像地址（url 为空）")
            parts.append(ImagePart(image=str(url)))
        else:
            raise TypeError(f"不支持的消息 content 片段: {type(piece).__name__}")
    return parts


def _tool_calls_from_protocol(raw: Any) -> List[ToolCall]:
    """厂商协议形态的 assistant ``tool_calls`` → 中立 ToolCall 列表。

    调用方喂回多轮工具上下文时按 OpenAI 嵌套形态给值
    （``{"id", "type", "function": {"name", "arguments"}}``，arguments 为
    JSON 字符串）；中立契约要求 arguments 已是对象，转换在此完成，
    非列表输入与解析失败的 arguments 一律退化为空结果（失败调用的原始
    参数需要原样喂回，不能用空对象掩盖模型上一次输出的问题——解析失败
    时原文保留进 ``raw_arguments``）。
    """
    calls: List[ToolCall] = []
    if not isinstance(raw, list):
        return calls
    for item in raw:
        if not isinstance(item, dict):
            continue
        function = item.get("function")
        if not isinstance(function, dict):
            continue
        arguments = function.get("arguments", {})
        raw_arguments = None
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments else {}
            except (json.JSONDecodeError, TypeError) as exc:
                get_logger("LlmProtocol").debug(f"历史工具参数保留原文供模型自纠：{exc}")
                raw_arguments = arguments
                arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        calls.append(
            ToolCall(
                id=str(item.get("id", "") or ""),
                name=str(function.get("name", "") or ""),
                arguments=arguments,
                raw_arguments=raw_arguments,
            )
        )
    return calls


def _reasoning_from_protocol(raw: Any) -> Optional[Reasoning]:
    """assistant dict 消息的 ``reasoning`` 键 → 中立 Reasoning。

    调用方把上一步响应的 ``reasoning_echo`` 原样放回历史（对象或其 dict 形态）；
    缺失或形状不对按没有思考处理——回传只影响效果，不值得为它让整个请求失败。
    """
    if raw is None:
        return None
    if isinstance(raw, Reasoning):
        return raw
    try:
        return Reasoning.model_validate(raw)
    except ValueError as exc:
        get_logger("LlmProtocol").warning(f"历史思考形状不对，本条不回传：{exc}")
        return None


def _request_for_model(request: GenerateRequest, model: ResolvedModel) -> GenerateRequest:
    """按这次要调用的模型筛掉不该发的思考，并写入该模型的思考回传开关。

    模型关着回传开关时全部不发；开着时只发它自己产出的思考，换到备用模型时
    别的模型的思考不发——对方认不出这段思考，可能报错也可能被带偏。不改调用方
    的请求对象：故障切换时下一个模型拿到的仍是完整历史，重新按自己筛一遍。
    """
    has_reasoning = any(message.reasoning is not None for message in request.messages)
    if not has_reasoning and request.reasoning_echo == model.reasoning_echo:
        return request
    if not has_reasoning:
        return request.model_copy(update={"reasoning_echo": model.reasoning_echo})
    messages = [
        message
        if message.reasoning is None or (model.reasoning_echo and message.reasoning.model == model.model_name)
        else message.model_copy(update={"reasoning": None})
        for message in request.messages
    ]
    return request.model_copy(update={"messages": messages, "reasoning_echo": model.reasoning_echo})


def _echo_reasoning(response: Response, model: ResolvedModel) -> Optional[Reasoning]:
    """开着回传开关的模型产出思考时，打包成可回传的思考交给调用方。

    开关关闭时不附带，调用方的历史里就不会出现思考；格式未知同样不附带。
    """
    if not model.reasoning_echo or not response.reasoning_content or response.reasoning_format is None:
        return None
    return Reasoning(text=response.reasoning_content, format=response.reasoning_format, model=model.model_name)


def _optional_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _tool_spec_from_protocol(tool: Union[ToolSpec, Dict[str, Any]]) -> ToolSpec:
    """调用方给的工具声明 → 中立 ToolSpec；兼容扁平 {name,description,parameters}
    与 OpenAI 线协议 ``{"type": "function", "function": {...}}`` 两种形态。"""
    if isinstance(tool, ToolSpec):
        return tool
    function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    return ToolSpec(
        name=str(function.get("name", "")),
        description=str(function.get("description", "")),
        parameters=function.get("parameters") or {},
    )


def _normalize_generate_input(
    input: Any,
    *,
    system: Optional[str],
    tools: Optional[List[Any]],
    temperature: Optional[float],
) -> GenerateRequest:
    """消费方输入（str 或 OpenAI 风格 dict 列表）→ 中立请求。

    dict 列表里的 system 消息折叠进请求的独立 system 参数（各厂商对
    system 的承载位置不同，由适配端翻译）。
    """
    messages: List[Message] = []
    system_texts: List[str] = []
    if isinstance(input, str):
        messages.append(Message(role="user", parts=[input]))
    elif isinstance(input, list):
        for item in input:
            if isinstance(item, Message):
                messages.append(item)
            elif isinstance(item, dict):
                role = str(item.get("role", "user"))
                content = item.get("content", "")
                if role == "system":
                    parts = _content_to_parts(content)
                    system_texts.append("".join(p if isinstance(p, str) else (p.text or "") for p in parts))
                    continue
                if role not in ("user", "assistant", "tool"):
                    raise ValueError(f"不支持的消息 role: {role!r}")
                tool_call_id = item.get("tool_call_id")
                messages.append(
                    Message(
                        role=role,
                        parts=_content_to_parts(content),
                        tool_calls=_tool_calls_from_protocol(item.get("tool_calls")),
                        tool_call_id=str(tool_call_id) if tool_call_id else None,
                        reasoning=_reasoning_from_protocol(item.get("reasoning")) if role == "assistant" else None,
                    )
                )
            else:
                raise TypeError(f"不支持的消息类型: {type(item).__name__}")
    else:
        raise TypeError(f"不支持的输入类型: {type(input).__name__}")

    merged_system = "\n\n".join(([system] if system else []) + system_texts) or None
    tool_specs = [_tool_spec_from_protocol(tool) for tool in (tools or [])]

    return GenerateRequest(
        messages=messages,
        system=merged_system,
        tools=tool_specs,
        temperature=temperature,
    )


# 装配守卫阈值：请求文本字段超过该长度时检查里面是否夹带二进制。内联图像走
# ImagePart 专用通道不在此列；文本字段里混进 base64 = 内联大载荷泄漏，
# 宁可拒发也不静默烧 token
_MAX_INLINE_TEXT_CHARS = 200_000
# 超长字段里出现这么长一串连续的 base64 字符才算泄漏。正常的长文本（游戏回执 JSON、
# 资料原文）到处是引号、逗号、空格和中文，连不成这么长；一张截图的 base64 是
# 几十万个连续字符。只按长度判会误伤正常长文本。
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/]{10000,}")


def inline_payload_spans(text: str) -> List[Tuple[int, int]]:
    """装配守卫会因这段文本拒发时，返回其中每串连续 base64 的起止位置；发得出去就返回空列表。

    调用方据此把请求里的二进制换成说明再发，判定规则与守卫同一份。
    """
    if len(text) <= _MAX_INLINE_TEXT_CHARS:
        return []
    return [match.span() for match in _BASE64_RUN.finditer(text)]


def _guard_inline_payload(request: GenerateRequest) -> None:
    """装配守卫：请求文本字段超长且夹带长串 base64 即硬错（宁拒发不静默烧）。

    只扫文本承载字段（system / 文本 part）——ImagePart.image 是内联图像的
    合法形态且走专用通道；文本里出现长串 base64 说明某个工具回执把二进制
    当文本带进了对话。正常文本再长也放行：它是调用方真要的内容，多长由各自
    的上下文预算管，拒发只会让同一条回执每步都失败。
    拒发抛 :class:`UnsendableRequestError`，调用方据此区分"内容发不出去"和暂时性失败。
    """
    candidates: List[str] = []
    if request.system:
        candidates.append(request.system)
    for msg in request.messages:
        for part in msg.parts:
            if isinstance(part, str):
                candidates.append(part)
            elif isinstance(part, TextPart):
                candidates.append(part.text)
    for text in candidates:
        spans = inline_payload_spans(text)
        if spans:
            start, end = spans[0]
            raise UnsendableRequestError(
                f"装配守卫：请求文本含 {len(text)} 字符超长字段（上限 {_MAX_INLINE_TEXT_CHARS}），"
                f"其中有 {end - start} 字符连续 base64，疑似内联大载荷泄漏，拒绝发送；"
                "请检查工具回执是否把 base64 当文本进了对话"
            )


async def _sleep_ms(ms: int) -> None:
    await asyncio.sleep(ms / 1000)


class LLMEngine:
    """LLM 调用引擎 - profile 驱动的多模型故障切换

    职责：
    - 按 profile 的选型策略调度模型（sequential 原序 / balance 均衡 / random 随机）
    - 故障切换（当前模型失败切下一个）与慢调用告警
    - 内置重试（仅在同一模型上重试，不跨模型）
    - 观测出库（两行活动记录 / 请求正文 JSONL）委托注入的观测入口，
      成功/失败出口各调一次

    使用示例：
        ```python
        engine = LLMEngine.from_config(config.llm, store=store, logs_dir=Path("logs"))
        response = await engine.generate("你好", profile="agent")
        ```
    """

    def __init__(
        self,
        llm_config: Dict[str, Any],
        *,
        recorder: Optional[Any] = None,
        client_factory: Optional[ClientFactory] = None,
        give_up_timer: Optional[Callable[[int], Awaitable[None]]] = None,
        clock: Optional[Callable[[], int]] = None,
    ) -> None:
        """``give_up_timer``：按毫秒等一段时间的协程函数（放弃等待计时用；测试注入可控的计时）。

        ``clock``：当前时刻（Unix 毫秒），告警节流与观测时刻用，测试可注入。
        ``client_factory``：测试注入替身 provider 客户端用。
        ``recorder``：观测出库器（有 ``record(**字段)`` 方法；成功/失败出口各调
        一次；None = 不观测），装配侧也可用 :meth:`set_recorder` 在构造后注入。
        """
        self.logger = get_logger("LLMEngine")
        self._give_up_timer = give_up_timer or _sleep_ms
        self._clock = clock or (lambda: int(time.time() * 1000))
        # 上一次"全部模型失败"告警的记录时刻（毫秒）；0 = 从未记录过
        self._last_all_failed_alert_ms: int = 0
        # 上一次"账户级错误切换"告警的记录时刻（毫秒）；与全模型失败告警各自独立节流
        self._last_account_alert_ms: int = 0
        self._client_factory = client_factory
        # provider_name -> provider 配置 + 客户端实例（共享连接）
        self._providers: Dict[str, Tuple[Dict[str, Any], Any]] = {}
        # provider_name -> 客户端实例（仅客户端引用，便于快速查找）
        self._provider_clients: Dict[str, Any] = {}
        # model_name -> model 配置 + 关联 provider_name（按引用共享给观测器）
        self._models: Dict[str, Tuple[Dict[str, Any], str]] = {}
        # profile_name -> ResolvedProfile 快照
        self._profiles: Dict[str, ResolvedProfile] = {}
        # profile_name -> {model_name: 累计调用次数}；balance 策略挑最闲的模型用，
        # 内存态，进程生命周期内有效
        self._model_call_counts: Dict[str, Dict[str, int]] = {}
        # 价格表（{model_identifier: {price_in, price_out, ...}}），费用计算唯一口径
        self._model_prices: Dict[str, Dict[str, Any]] = {}
        self._retry_config = RetryConfig()
        # 观测出库入口（None = 不观测）；价格表按引用共享——setup 重建表时原地更新
        self._recorder = recorder
        self.setup(llm_config)

    # === setup / 生命周期 ===

    def setup(self, config: Dict[str, Any]) -> None:
        """从三层配置（providers / models / profiles）初始化 LLM 运行时。

        Args:
            config: ``config.llm`` 子树的字典形态，含：
                - ``providers``: list[dict]，每个 provider 含 name/client_type/base_url/api_key 等
                - ``models``: list[dict]，模型清单（name / model_identifier / provider / 价格）
                - ``profiles``: dict[str, dict]，用途 profile；model_list 必填
        """
        # 重置状态：setup 可重复调用（测试 re-setup 共用实例场景）
        self._providers.clear()
        self._provider_clients.clear()
        self._models.clear()
        self._profiles.clear()
        self._model_call_counts.clear()
        self._last_all_failed_alert_ms = 0
        self._last_account_alert_ms = 0
        # 原地清空不改引用：观测器按引用持有价格表，重绑会使其拿到永久空表
        self._model_prices.clear()

        provider_configs = config.get("providers") or []
        if not provider_configs:
            raise ValueError("LLM 配置缺少 llm.providers（至少需要 1 个 provider）")

        # provider 客户端注册（每个 provider 一个连接）与模型索引由 bootstrap 承担；
        # 注入了 client_factory 时客户端构造走注入工厂，装配解析路径不变
        self._providers, self._provider_clients = register_providers(
            provider_configs, self.logger, client_factory=self._client_factory
        )
        # 模型索引原地更新：观测器按引用持有该表，重建引用会使其拿到陈旧快照
        models_index = index_models(config.get("models") or [], self._providers)
        self._models.clear()
        self._models.update(models_index)

        # 解析 profiles 快照（封闭集合校验：未知用途在装配期硬错）
        profile_configs = config.get("profiles") or {}
        for pname, pcfg in profile_configs.items():
            if pname not in KNOWN_PROFILE_NAMES:
                raise ValueError(f"未知的 LLM 用途 profile: {pname!r}（封闭集合：{sorted(KNOWN_PROFILE_NAMES)}）")
            self._profiles[pname] = build_resolved_profile(pname, pcfg, self._models)

        # 价格唯一来源 = [[llm.models]] 的定价字段；按 model_identifier 键入
        # （费用计算用的是请求实际的 API 模型标识），同模型索引一样原地更新
        model_prices = {
            mcfg.get("model_identifier") or mname: {
                "price_in": mcfg.get("price_in", 0.0),
                "price_out": mcfg.get("price_out", 0.0),
                "cache_price_in": mcfg.get("cache_price_in", 0.0),
                "cache": mcfg.get("cache", "none"),
            }
            for mname, (mcfg, _prov) in self._models.items()
        }
        self._model_prices.update(model_prices)

        self.logger.info(
            f"LLM 引擎初始化完成，providers: {list(self._providers.keys())}, profiles: {list(self._profiles.keys())}"
        )

    # === 公共 API：generate ===

    async def generate(
        self,
        input: Union[str, List[Union[Message, Dict[str, Any]]]],
        *,
        profile: Optional[str] = None,
        system: Optional[str] = None,
        tools: Optional[List[Any]] = None,
        temperature: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
        strict_tool_arguments: bool = False,
        on_delta: Optional[Callable[[str, str], None]] = None,
        interrupt: Optional[asyncio.Event] = None,
    ) -> Response:
        """执行一次 LLM 调用（对外唯一入口，返回中立 payload.Response）。

        签名宽是刻意的容错设计：``input`` 接受裸字符串（单轮用户消息）或
        OpenAI 风格 dict 列表——引擎统一归一化到 payload 再调度。
        生成温度与思考强度缺省时回退 profile 档位。
        """
        profile_name = self._resolve_profile_name(profile)
        request = _normalize_generate_input(input, system=system, tools=tools, temperature=temperature)
        request.strict_tool_arguments = strict_tool_arguments
        if isinstance(reasoning_effort, str) and reasoning_effort.strip():
            # 单次调用显式指定思考强度档位时写入请求对象，覆盖用途档默认思考强度
            request.reasoning_effort = reasoning_effort.strip()
        # 装配守卫在故障切换之前——结构性问题重试无意义
        _guard_inline_payload(request)
        return await self._call_with_failover(
            profile_name,
            request=request,
            on_delta=on_delta,
            interrupt_flag=interrupt,
        )

    # === 内部：profile 解析 ===

    def _resolve_profile_name(self, profile: Optional[str]) -> str:
        """把调用方传入的 profile 参数解析为已配置 profile 名。

        None → agent 主档；已是 profile 名 → 原样返回；其余值 fail-fast。
        """
        if profile is None:
            return ProfileNames.AGENT
        if profile in self._profiles:
            return profile
        raise ValueError(f"LLM 用途 profile '{profile}' 未配置。已配置的 profile: {list(self._profiles.keys())}")

    # === 公开查询：装配期模型信息（只读消费方使用） ===

    @property
    def model_prices(self) -> Dict[str, Dict[str, Any]]:
        """价格表（按引用共享给观测出库器，费用计算唯一口径）。"""
        return self._model_prices

    def set_recorder(self, recorder: Optional[Any]) -> None:
        """装配观测出库器（引擎构造后、首次调用前由装配侧设置；None = 不观测）。

        观测出库器须有 ``record(**字段)`` 方法（:class:`maicraft.llm.observation.
        LlmCallRecorder` 满足）。单独成口而不是构造参数：观测出库器要按引用
        持有本引擎的价格表，表在构造后才填得出来。
        """
        self._recorder = recorder

    def get_profile_context_window(self, profile: Optional[str] = None) -> int:
        """该 profile 可用的上下文窗口：名单内已配置窗口的模型取最小值；都未配置返回 0。

        上下文预算按它换算。取最小值是因为故障切换可能落到名单里任何一个模型，
        按最大窗口定预算，切到小窗口模型时请求会被拒收。
        """
        resolved = self._profiles.get(self._resolve_profile_name(profile))
        if resolved is None:
            return 0
        windows = [model.context_window for model in resolved.models]
        configured = [window for window in windows if window > 0]
        return min(configured) if configured else 0

    def is_profile_visual(self, profile: Optional[str] = None) -> bool:
        """该 profile 当前主模型是否声明视觉能力（``llm.models[].visual``）。

        解析失败 / 无模型按 False——判错方向的代价是多一次转述，而不是拿到看不懂的图。
        """
        resolved = self._profiles.get(self._resolve_profile_name(profile))
        if resolved is None or not resolved.models:
            return False
        return self._select_models_for_call(resolved)[0].visual

    def _get_profile(self, profile_name: str) -> ResolvedProfile:
        if profile_name not in self._profiles:
            raise ValueError(f"profile {profile_name!r} 未配置。已配置的 profile: {list(self._profiles.keys())}")
        return self._profiles[profile_name]

    # === 内部：模型选型（按 selection_strategy 定起始顺序）===

    def _select_models_for_call(self, profile: ResolvedProfile) -> List[ResolvedModel]:
        """按 profile.selection_strategy 返回本次调用的模型尝试顺序。

        - sequential：model_list 原序（首个起跑）
        - balance：累计调用次数最少的优先，并列按 model_list 原序稳定
        - random：随机打乱；固定 seed（>0）时每次调用新建同种子 RNG，顺序可复现，
          也不受上次 shuffle 残留状态影响

        策略只决定起始顺序；某个模型失败后仍按返回的顺序依次切下一个。
        """
        models = list(profile.models)
        strategy = profile.selection_strategy
        if strategy == "balance":
            counts = self._model_call_counts.get(profile.profile_name, {})
            indexed = list(enumerate(models))
            indexed.sort(key=lambda pair: (counts.get(pair[1].model_name, 0), pair[0]))
            return [model for _, model in indexed]
        if strategy == "random":
            rng = random.Random(profile.random_seed) if profile.random_seed > 0 else random.Random()
            rng.shuffle(models)
            return models
        # sequential（含未知策略的防御兜底：bootstrap 解析期已拦下未知名字）
        return models

    # === 内部：故障切换调用 ===

    async def _call_with_failover(
        self,
        profile_name: str,
        **kwargs: Any,
    ) -> Response:
        """按 model_list 原序逐个尝试；当前模型失败（超时或异常）切下一个。

        Returns:
            Response：首个成功的模型响应；全部失败则返回 success=False 且
            ``error`` 字段列出尝试过的所有模型名。
        """
        profile = self._get_profile(profile_name)
        models_to_try = self._select_models_for_call(profile)

        request_id = f"req_{uuid.uuid4().hex[:12]}"
        started_at_ms = self._clock()

        attempted_models: List[str] = []
        llm_errors: List[Optional[LLMError]] = []
        last_error: Optional[str] = None

        for idx, resolved_model in enumerate(models_to_try):
            attempted_models.append(resolved_model.model_name)
            # balance 策略的计数口径：每次尝试（含失败后的切换尝试）都累计
            profile_counts = self._model_call_counts.setdefault(profile_name, {})
            profile_counts[resolved_model.model_name] = profile_counts.get(resolved_model.model_name, 0) + 1
            client = self._provider_clients[resolved_model.provider_name]
            model_identifier = resolved_model.model_identifier
            provider_cfg = self._providers[resolved_model.provider_name][0]

            # 每个模型各自筛一遍历史思考：开关与产出模型都按这次实际调用的模型判断
            model_kwargs = dict(kwargs)
            if isinstance(model_kwargs.get("request"), GenerateRequest):
                model_kwargs["request"] = _request_for_model(model_kwargs["request"], resolved_model)
            response, error, llm_error = await self._call_one_with_retry(
                client=client,
                provider_cfg=provider_cfg,
                model_identifier=model_identifier,
                model_name=resolved_model.model_name,
                profile_name=profile_name,
                request_id=request_id,
                started_at_ms=started_at_ms,
                slow_threshold_ms=profile.slow_threshold_ms,
                **model_kwargs,
            )

            if response is not None:
                # 派生副本回填引擎侧字段（请求标识 + 模型名归一 + 思考回传），
                # 不改写 Client 返回的响应对象——它可能被客户端复用，改写会污染后续调用
                response = response.model_copy(
                    update={
                        "request_id": request_id,
                        # 响应 model 是上游自报名（网关会回自己的渠道别名），统一
                        # 归一为引用名，下游落账、展示与计价口径才不随上游漂移
                        "model": resolved_model.model_name,
                        "reasoning_echo": _echo_reasoning(response, resolved_model),
                    }
                )
                if idx > 0:
                    self.logger.warning(
                        f"[LLM 故障切换] profile={profile_name} 切到 {resolved_model.model_name}（之前尝试 {attempted_models[:-1]} 失败）"
                    )
                return response

            llm_errors.append(llm_error)
            last_error = error
            self.logger.warning(
                f"[LLM 故障切换] profile={profile_name} 模型 {resolved_model.model_name} 调用失败，"
                f"尝试下一个：错误={error}"
            )
            # 账户级错误（欠费/未认证/无权限）切换到还有备胎时发运营告警：
            # 切换成功后请求照常跑，"全部模型失败"告警永远不响，运营需被告知主档要充值/换序
            status_code = getattr(llm_error, "status_code", None)
            if status_code in ACCOUNT_ERROR_STATUS_MESSAGES and idx + 1 < len(models_to_try):
                self._emit_account_error_alert(
                    profile_name=profile_name,
                    failed_model=resolved_model.model_name,
                    next_model=models_to_try[idx + 1].model_name,
                    status_code=status_code,
                )

        # 全部失败：区分需运营处理的致命故障（余额/鉴权/持续连不上）与瞬时可重试错误
        fault_kind = _classify_all_failed_fault(llm_errors)
        self.logger.error(
            f"[LLM 全部失败] profile={profile_name} 尝试模型 {attempted_models} 均失败，最后错误={last_error}"
        )
        self._emit_all_failed_alert(profile_name, attempted_models, last_error)
        result = Response(
            success=False,
            content=None,
            error=f"全部模型失败 {attempted_models}: {last_error}",
            fault_kind=fault_kind,
            request_id=request_id,
        )
        self._record_call(
            profile_name=profile_name,
            model_name="",
            model_identifier="",
            request=kwargs.get("request") if isinstance(kwargs.get("request"), GenerateRequest) else None,
            result=result,
            started_at_ms=started_at_ms,
        )
        return result

    # === 告警（旁路：只经日志，带节流） ===

    def _emit_all_failed_alert(self, profile_name: str, attempted_models: List[str], last_error: Optional[str]) -> None:
        """'全部模型失败'告警：同一来源 5 分钟窗口内只记第一条（节流判定用注入时钟）。"""
        now = self._clock()
        if now - self._last_all_failed_alert_ms < ERROR_ALERT_THROTTLE_MS:
            self.logger.debug(f"全部模型失败告警处于节流窗口内，跳过记录: profile={profile_name}")
            return
        self._last_all_failed_alert_ms = now
        self.logger.warning(f"LLM 全部模型失败：profile={profile_name} 模型={attempted_models}，最后错误={last_error}")

    def _emit_account_error_alert(
        self, profile_name: str, failed_model: str, next_model: str, status_code: int
    ) -> None:
        """'账户级错误切换'告警：与"全部模型失败"是两类事件，节流计时各自独立。"""
        now = self._clock()
        if now - self._last_account_alert_ms < ERROR_ALERT_THROTTLE_MS:
            self.logger.debug(f"账户级错误切换告警处于节流窗口内，跳过记录: profile={profile_name}")
            return
        self._last_account_alert_ms = now
        status_text = ACCOUNT_ERROR_STATUS_MESSAGES.get(status_code, "账户级错误")
        self.logger.warning(
            f"LLM 模型 {failed_model} 账户级错误（HTTP {status_code}，{status_text}），"
            f"已切换 {next_model}——主档需要充值、续费或换序"
        )

    # === 内部：单模型重试 ===

    def _record_call(
        self,
        *,
        profile_name: str,
        model_name: str,
        model_identifier: str,
        request: Optional[GenerateRequest],
        result: Response,
        started_at_ms: int,
    ) -> None:
        if self._recorder is None:
            return
        self._recorder.record(
            request_id=result.request_id,
            profile_name=profile_name,
            model_name=model_name,
            model_identifier=model_identifier,
            request=request,
            result=result,
            started_at_ms=started_at_ms,
            duration_ms=max(0, self._clock() - started_at_ms),
        )

    async def _call_one_with_retry(
        self,
        *,
        client: Any,
        provider_cfg: Dict[str, Any],
        model_identifier: str,
        model_name: str,
        profile_name: str,
        request_id: str,
        started_at_ms: int,
        slow_threshold_ms: int,
        **kwargs: Any,
    ) -> Tuple[Optional[Response], Optional[str], Optional[LLMError]]:
        """等待当前模型完成，调用方取消时回收整个请求和重试任务。"""
        call_kwargs = dict(kwargs)
        call_kwargs["model"] = model_identifier
        # 完整等待模型生成；只让单次温度/思考强度覆盖用途默认值，主动中断仍立即回收连接。
        profile = self._get_profile(profile_name)
        request = call_kwargs.get("request")
        if isinstance(request, GenerateRequest):
            # 最终生成参数在引擎单点定序后写进请求对象：调用方显式参数（generate 入口
            # 归一进 request.temperature）> profile 档默认值。Client 只信请求对象字段，
            # 不再各自兜底——优先级只写一处，改序不会两边漂移。
            final_temperature = request.temperature if request.temperature is not None else profile.temperature
            final_effort = (
                request.reasoning_effort
                if isinstance(request.reasoning_effort, str) and request.reasoning_effort
                else profile.reasoning_effort
            )
            if final_temperature != request.temperature or final_effort != request.reasoning_effort:
                call_kwargs["request"] = request.model_copy(
                    update={"temperature": final_temperature, "reasoning_effort": final_effort}
                )
        call = guarded_call(
            lambda: self._retry_loop(
                client=client,
                provider_cfg=provider_cfg,
                model_name=model_name,
                profile_name=profile_name,
                started_at_ms=started_at_ms,
                slow_threshold_ms=slow_threshold_ms,
                call_kwargs=call_kwargs,
            ),
            interrupt_flag=call_kwargs.get("interrupt_flag"),
        )
        if profile.give_up_ms <= 0:
            return await call
        return await self._give_up_after(call, profile.give_up_ms, profile_name=profile_name, model_name=model_name)

    async def _give_up_after(
        self,
        call: Awaitable[Tuple[Optional[Response], Optional[str]]],
        give_up_ms: int,
        *,
        profile_name: str,
        model_name: str,
    ) -> Tuple[Optional[Response], Optional[str], Optional[LLMError]]:
        """等一个模型（连同它的重试）至多 ``give_up_ms``：到点还没返回就收回请求、按失败交回切换循环。

        收回走取消：guarded_call 收到取消会关掉底层连接与重试任务；调用方自己的取消照常向上传。
        """
        task = asyncio.ensure_future(call)
        timer = asyncio.ensure_future(self._give_up_timer(give_up_ms))
        try:
            done, _pending = await asyncio.wait({task, timer}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            error = f"等了 {give_up_ms}ms 没返回，已放弃"
            self.logger.warning(
                f"[LLM 放弃等待] profile={profile_name} model={model_name} 等了 {give_up_ms}ms 没返回，"
                "收回请求并按失败处理"
            )
            return None, error, None
        finally:
            for pending in (task, timer):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, timer, return_exceptions=True)

    async def _retry_loop(
        self,
        *,
        client: Any,
        provider_cfg: Dict[str, Any],
        model_name: str,
        profile_name: str,
        started_at_ms: int,
        slow_threshold_ms: int,
        call_kwargs: Dict[str, Any],
    ) -> Tuple[Optional[Response], Optional[str], Optional[LLMError]]:
        """单模型重试循环：按 ``_RETRY_POLICY`` 分类表驱动重试/切换/中止。

        返回三元组 ``(response, error, llm_error)``：``llm_error`` 是分类异常
        本体，切换决策处需要读它的细节字段（如 FatalError.status_code）
        而不是解析错误字符串。
        """
        max_retries = int(provider_cfg.get("max_retries", self._retry_config.max_retries) or 0)
        base_delay = float(provider_cfg.get("retry_delay", self._retry_config.base_delay) or 0.0)
        max_delay = self._retry_config.max_delay
        # max_retries=0 仍要给 1 次首次尝试；N>0 给 N 次（含首次）
        total_attempts = max(max_retries, 1)

        last_error: Optional[str] = None
        last_llm_error: Optional[LLMError] = None
        for attempt in range(total_attempts):
            attempt_start = self._clock()
            try:
                # 能力解析走 clients 调度表，不在引擎层对客户端做 getattr 动态分派
                method_func = resolve_client_method(client, "generate")
                response = await method_func(**call_kwargs)
                attempt_elapsed_ms = self._clock() - attempt_start
                if attempt_elapsed_ms >= slow_threshold_ms:
                    self.logger.warning(
                        f"[LLM 慢调用告警] profile={profile_name} model={model_name} "
                        f"耗时 {attempt_elapsed_ms}ms（阈值 {slow_threshold_ms}ms，不切换）"
                    )
                if response.success:
                    self._record_call(
                        profile_name=profile_name,
                        model_name=model_name,
                        model_identifier=str(call_kwargs.get("model") or ""),
                        request=call_kwargs.get("request")
                        if isinstance(call_kwargs.get("request"), GenerateRequest)
                        else None,
                        result=response,
                        started_at_ms=started_at_ms,
                    )
                    return response, None, None
                last_error = response.error or "未知客户端错误"
                last_llm_error = None
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                # 分类表驱动：按 Client 产出的分类查决策表，不解析异常内容
                decision = _RETRY_POLICY.get(type(exc), _RETRY_DECISION_FAILOVER)
                last_error = f"{type(exc).__name__}: {exc}"
                last_llm_error = exc
                if decision == _RETRY_DECISION_ABORT:
                    # 中断整体中止，向调用方传播
                    raise
                if decision == _RETRY_DECISION_FAILOVER:
                    # Fatal / Timeout 不在同一模型上重试，直接切下一个模型
                    return None, last_error, exc
                # retry：落到底部退避后继续下一轮
            except Exception as exc:  # noqa: BLE001 - 未分类异常兜底（测试桩直接抛裸异常）
                last_error = f"{type(exc).__name__}: {exc}"
                last_llm_error = None

            if attempt < total_attempts - 1:
                delay = min(base_delay * (2**attempt), max_delay)
                if delay > 0:
                    await asyncio.sleep(delay)

        return None, last_error or "未知错误", last_llm_error

    # === 清理 ===

    async def cleanup(self) -> None:
        """清理所有 provider 客户端资源（按 id 去重）"""
        cleaned: set[int] = set()
        for name, client in self._provider_clients.items():
            client_id = id(client)
            if client_id in cleaned:
                continue
            cleaned.add(client_id)
            try:
                await client.cleanup()
                self.logger.debug(f"已清理 provider '{name}' 客户端")
            except Exception as e:  # noqa: BLE001
                self.logger.warning(f"清理 provider '{name}' 客户端失败: {e}")
        self._provider_clients.clear()
        self._providers.clear()
        self._models.clear()
        self._profiles.clear()
        self._model_call_counts.clear()
        self._model_prices.clear()
