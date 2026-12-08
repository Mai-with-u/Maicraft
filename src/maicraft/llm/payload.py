"""LLM 中立数据契约。

引擎与厂商客户端之间的厂商无关数据模型：请求侧（``Message`` /
``ToolSpec`` / ``GenerateRequest``）与响应侧（``Response`` / ``Usage`` /
``ToolCall``）。

硬约束：本模块不得出现任何厂商 SDK 类型或厂商专有命名——各厂商协议的
形状差异（嵌套工具调用 dict、参数 schema 的叫法分歧等）由
``clients/<vendor>/`` 适配端在翻译层消化。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field

from maicraft.llm.errors import FatalFaultKind

__all__ = [
    "TextPart",
    "ImagePart",
    "Part",
    "ReasoningFormat",
    "Reasoning",
    "Message",
    "ToolSpec",
    "ToolCall",
    "Usage",
    "GenerateRequest",
    "Response",
    "response_to_assistant_message",
]


class TextPart(BaseModel):
    """文本内容片段"""

    type: Literal["text"] = "text"
    text: str


class ImagePart(BaseModel):
    """图像内容片段

    ``image`` 为图像地址：HTTP(S) URL 或 data URL（base64 内嵌）。
    maicraft 的图来自 mod 回复，直接以内联片段随消息发送，没有独立的
    图像仓库，历史里允许内联。
    """

    type: Literal["image"] = "image"
    image: str


Part = Union[str, TextPart, ImagePart]
"""消息内容片段：裸字符串是文本的简写形式。"""


class ToolCall(BaseModel):
    """模型发起的一次工具调用（中立形状）

    注意这不是任何厂商协议的原始形状（如嵌套的
    ``{"function": {"name": ..., "arguments": ...}}`` dict）——协议形状
    由 ``clients/<vendor>/`` 适配端负责双向转换。
    ``arguments`` 已解析为对象；解析失败时保留原始参数文本与错误原因
    供调用方反馈给模型自纠，不自动补齐半份数据。
    """

    id: str = ""
    name: str
    arguments: Dict[str, Any] = Field(default_factory=dict)
    raw_arguments: Optional[str] = None
    arguments_error: Optional[str] = None


ReasoningFormat = Literal["field", "think_tag"]
"""思考内容在响应里的承载格式：独立字段，或正文开头的 ``<think>`` 标签。"""


class Reasoning(BaseModel):
    """模型某一步产出的思考，供工具循环内回传给同一个模型

    ``format`` 记录收到时的格式，写回时按原格式还原，服务端看到的历史与
    它当初生成的一致；``model`` 是产出它的模型注册名（``[[models]].name``），
    引擎只把思考发给同一个模型，换到备用模型时这段思考不发。
    """

    text: str
    format: ReasoningFormat = "field"
    model: str = ""


class Message(BaseModel):
    """对话消息（system 不在此列）

    system 提示词不作为 messages 列表成员，而是引擎方法的独立参数
    （``system=None``）——各厂商对 system 的承载位置不同（独立参数 /
    首条消息 / system 指令），由适配端决定翻译方式。

    role 限 user / assistant / tool；parts 依次表达文本与图像片段。
    assistant 既往发起的工具调用由 ``tool_calls`` 承载，role="tool" 的观察
    经 ``tool_call_id`` 关联回对应调用——多轮工具循环喂养上下文时两者缺一
    都会得到协议非法的消息序列（tool 消息必须回应带 tool_calls 的
    assistant），故随 role 一并建模。
    ``reasoning`` 只在 assistant 消息上有意义：该步思考，按模型开关决定是否发出。
    """

    role: Literal["user", "assistant", "tool"]
    parts: List[Part] = Field(default_factory=list)
    tool_calls: List[ToolCall] = Field(default_factory=list)
    tool_call_id: Optional[str] = None
    reasoning: Optional[Reasoning] = None


class ToolSpec(BaseModel):
    """工具声明（供模型选择的被动能力描述）

    ``parameters`` 为 JSON Schema 形式的参数定义；空值表示无参数工具，
    适配端负责补齐协议要求的空对象 schema。
    """

    name: str
    description: str = ""
    parameters: Dict[str, Any] = Field(default_factory=dict)


class Usage(BaseModel):
    """一次调用的 token 消耗

    ``cache_hit_tokens`` / ``cache_miss_tokens`` / ``reasoning_tokens`` 为可空
    （Optional）：None 表示 provider 未上报该项，与"上报了 0"严格区分。
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: Optional[int] = None
    cache_miss_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None


class GenerateRequest(BaseModel):
    """一次生成请求的中立描述（引擎归一化后交给客户端）"""

    messages: List[Message] = Field(default_factory=list)
    system: Optional[str] = None
    tools: List[ToolSpec] = Field(default_factory=list)
    temperature: Optional[float] = None
    strict_tool_arguments: bool = False
    reasoning_effort: Optional[str] = None
    # 当前调用模型是否开启了思考回传：适配端据此决定跨模型切换后缺思考的工具调用步是否补空字段
    reasoning_echo: bool = True


class Response(BaseModel):
    """一次调用的完整响应（引擎的统一返回类型）"""

    success: bool
    content: Any = None
    tool_calls: List[ToolCall] = Field(default_factory=list)
    usage: Optional[Usage] = None
    finish_reason: Optional[str] = None
    # 实际服务这次请求的模型注册名（引擎归一化后的口径，不用响应自报名）
    model: Optional[str] = None
    reasoning_content: Optional[str] = None
    # 思考在响应里的承载格式（客户端解析时记录；无思考为 None）
    reasoning_format: Optional[ReasoningFormat] = None
    # 产出思考的模型开着回传开关时由引擎填写；调用方把它原样放进这一步的
    # assistant 消息（dict 消息用 ``reasoning`` 键），下一步请求即带回给同一个模型
    reasoning_echo: Optional[Reasoning] = None
    error: Optional[str] = None
    # 该用途档全部候选模型均因需运营介入的致命原因（余额不足/鉴权失败/持续连不上）倒下时填写；
    # 限流 429、服务端 5xx、单次超时、空响应等可重试瞬时错误或已成功切换备用模型时恒为 None
    fault_kind: Optional[FatalFaultKind] = None
    # 本次调用的请求标识（观测落库关联键）；失败路径同样回填
    request_id: str = ""
    # 厂商原始 usage dict 的 JSON 序列化字符串：用于追溯重放；不做任何加工
    usage_raw_json: Optional[str] = None

    @property
    def ok(self) -> bool:
        """调用是否成功（``success`` 的直取别名）。"""
        return self.success


def response_to_assistant_message(response: Any) -> Dict[str, Any]:
    """把一次模型响应转回工具循环可继续喂养的 assistant 消息（OpenAI 线协议 dict 形状）

    工具循环调用方收到响应后，要把它作为一条 assistant 消息追加进自己的
    消息历史，再作为下一轮 ``generate`` 的输入。content 非 str 时序列化为
    JSON 字符串（协议要求 content 为 string 或 null）；工具调用的参数必须
    回传 JSON 字符串而非对象（解析失败保留原文供模型自纠）。做成模块级
    函数而非 ``Response`` 方法：属性宽容读取让任何满足 ``Response`` 字段
    形状的对象都能转换。
    """
    content: Any = getattr(response, "content", None)
    if content is not None and not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=str)
    message: Dict[str, Any] = {"role": "assistant", "content": content}
    tool_calls: List[ToolCall] = getattr(response, "tool_calls", None) or []
    if tool_calls:
        message["tool_calls"] = [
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
            for call in tool_calls
        ]
    reasoning_echo: Optional[Reasoning] = getattr(response, "reasoning_echo", None)
    if reasoning_echo is not None:
        message["reasoning"] = reasoning_echo.model_dump()
    return message
