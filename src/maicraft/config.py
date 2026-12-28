"""配置模型与配置文件加载：不存在就从模板创建，模板更新时升级旧配置文件。"""

import os
import shutil
import tomllib as tomli
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from packaging import version
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from maicraft.utils.logger import get_logger


class ConfigValidationError(Exception):
    """配置文件无法使用：找不到模板、校验不通过等，异常消息是给用户看的中文说明。"""


class MetaConfig(BaseModel):
    """配置文件格式版本，只用来和模板比较"""

    model_config = ConfigDict(extra="forbid")

    version: str = Field(default="0.5.0", description="配置格式的版本，只用来和模板比较")


class LoggingConfig(BaseModel):
    """Logging配置模型"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="是否写日志文件")
    format: Literal["text", "jsonl"] = Field(default="text", description="文件里每行是纯文本，还是一个 JSON 对象")
    directory: str = Field(default="logs", description="日志目录，相对运行目录")
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO", description="写进文件的最低级别"
    )
    console_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO", description="控制台的最低级别"
    )
    rotation: str = Field(default="10 MB", description="单个文件多大时轮转")
    retention: str = Field(default="7 days", description="轮转出的旧文件保留多久")
    compression: str = Field(default="zip", description="轮转出的旧文件的压缩格式")


class LLMProviderConfig(BaseModel):
    """LLM 连接配置模型（[[llm.providers]]，一个服务端一条连接）

    多个模型复用同一连接；``extra_body`` 是发给该端点每个请求的额外参数
    （厂商方言逃生舱，如 ``thinking = { type = "disabled" }``）。
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="default", description="连接名，被模型的 provider 字段引用")
    client_type: str = Field(default="openai", description="客户端适配端类型；本地模型（Ollama 等）也用 openai")
    base_url: str = Field(default="", description="API 基础地址")
    api_key: str = Field(default="", description="API 密钥；无鉴权的端点留空")
    auth_type: Literal["bearer", "header", "query", "none"] = Field(
        default="bearer", description="鉴权方式：密钥头（Bearer 前缀）/ 自定义请求头 / 查询参数 / 无鉴权"
    )
    auth_header_name: str = Field(default="Authorization", description="自定义鉴权请求头的名字（header 方式用）")
    auth_header_prefix: str = Field(default="Bearer", description="鉴权请求头值的前缀（header 方式用）")
    auth_query_name: str = Field(default="api_key", description="密钥查询参数的名字（query 方式用）")
    extra_body: Dict[str, Any] = Field(default_factory=dict, description="随每个请求发给该端点的额外参数")
    max_retries: int = Field(default=3, ge=0, description="单模型内瞬时失败的重试次数（含首次）")
    retry_delay: float = Field(default=1.0, ge=0.0, description="重试退避的基础间隔秒数（逐次加倍）")


class LLMModelConfig(BaseModel):
    """LLM 模型注册配置模型（[[llm.models]]）

    注册名（name）是引擎与用途档引用它的名字；实际发给 API 的模型标识是
    ``model_identifier``（网关别名只存在于上游响应里，落账与计价一律用注册名）。
    价格是费用计算的唯一口径（每百万 token）。
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="default", description="模型注册名，被用途档的 model_list 引用")
    model_identifier: str = Field(default="gpt-4o-mini", description="实际 API 模型标识（发给端点的 model 字段）")
    provider: str = Field(default="default", description="所属连接名（对应 llm.providers[].name）")
    visual: bool = Field(default=False, description="模型能不能看图；false 时 mod 发来的画面只把旁边的文字给模型")
    reasoning_echo: bool = Field(
        default=True,
        description="多步工具调用时把该模型自己上一步的思考原样带回给它；换到备用模型时不带别家模型的思考",
    )
    price_in: float = Field(default=0.0, ge=0.0, description="输入 token 单价（每百万 token）")
    price_out: float = Field(default=0.0, ge=0.0, description="输出 token 单价（每百万 token）")
    cache: Literal["none", "hit_discount"] = Field(
        default="none",
        description=(
            "缓存计费方式：none = 缓存命中也按输入价全价记账；"
            "hit_discount = 分段记账（命中 token 按 cache_price_in，未命中按 price_in）"
        ),
    )
    cache_price_in: float = Field(default=0.0, ge=0.0, description="缓存命中输入 token 单价（每百万 token）")
    context_window: int = Field(default=0, ge=0, description="上下文窗口 token 总量；0 = 未配置")

    @model_validator(mode="after")
    def _validate_cache_pricing(self) -> "LLMModelConfig":
        """缓存计费自洽：声明 none 却填缓存价 = 配置矛盾（分段不会生效），启动拦下。"""
        if self.cache == "none" and self.cache_price_in > 0:
            raise ValueError(
                f"模型 {self.name!r} 配置矛盾：cache='none' 时缓存分段计费不生效，"
                f"但填了 cache_price_in={self.cache_price_in}；"
                "改为 'hit_discount' 启用分段计费，或把 cache_price_in 置 0"
            )
        return self


class LLMSelectionStrategyConfig(BaseModel):
    """LLM 用途档的模型选型策略配置（[llm.profiles.<用途>.selection_strategy]）

    策略只决定每次调用从名单里的谁起跑：sequential = 按 model_list 原序；
    balance = 优先选累计调用次数最少的模型（并列按 model_list 原序）；
    random = 每次调用随机打乱名单。失败后仍按这个顺序依次切下一个。
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="sequential", description="选型策略名：sequential / balance / random")
    seed: int = Field(default=0, ge=0, description="random 策略的随机种子；0 = 不固定，>0 = 固定种子便于复现")


class LLMProfileConfig(BaseModel):
    """LLM 用途档配置模型（[llm.profiles.<用途>]）

    用途档是"这个用途按顺序用哪几个模型"的配置单元：model_list 的第一个是
    主模型，其余是回退链。合法用途是封闭集合（agent / digest），未知用途在
    配置加载期硬错。
    """

    model_config = ConfigDict(extra="forbid")

    model_list: List[str] = Field(default_factory=list, description="引用的模型注册名列表（按顺序回退）")
    selection_strategy: LLMSelectionStrategyConfig = Field(
        default_factory=LLMSelectionStrategyConfig, description="模型选型策略（起跑顺序谁先谁后）"
    )
    temperature: float = Field(default=0.3, ge=0.0, le=2.0, description="生成温度")
    slow_threshold_ms: int = Field(default=15000, ge=100, description="慢调用告警阈值（毫秒）；只告警不切换")
    give_up_ms: int = Field(default=0, ge=0, description="一个模型这么久没返回就放弃并切下一个（毫秒）；0 = 一直等")
    reasoning_effort: str = Field(
        default="",
        description="思考强度档位（如 low/medium/high，取值看模型支持；空串 = 不控制）",
    )


class LLMProfilesConfig(BaseModel):
    """LLM 用途档集合（[llm.profiles]；合法用途的封闭集合，未知用途硬错）"""

    model_config = ConfigDict(extra="forbid")

    agent: LLMProfileConfig = Field(default_factory=LLMProfileConfig, description="agent 主档：主循环的工具调用轮次")
    digest: LLMProfileConfig = Field(
        default_factory=LLMProfileConfig, description="digest 提炼档：整理轮、记忆提炼等提炼类调用的小档"
    )


class LLMSectionConfig(BaseModel):
    """LLM 配置段（[llm]）：连接、模型注册与用途档三层"""

    model_config = ConfigDict(extra="forbid")

    providers: List[LLMProviderConfig] = Field(default_factory=list, description="服务端连接清单")
    models: List[LLMModelConfig] = Field(default_factory=list, description="模型注册清单")
    profiles: LLMProfilesConfig = Field(default_factory=LLMProfilesConfig, description="用途档（agent / digest）")
    request_log_retention_days: int = Field(
        default=30,
        ge=0,
        description="请求正文 JSONL（logs/llm_requests/）的保留天数，到期文件启动后写入新小时文件时删除；0 = 永久保留",
    )

    @model_validator(mode="after")
    def _validate_references(self) -> "LLMSectionConfig":
        """三层引用关系在配置加载期校验：模型引用不存在的连接、用途档引用不存在的
        模型，都是启动硬错，不静默兜底。主档 model_list 为空也在引擎装配期拦下。"""
        provider_names = [provider.name for provider in self.providers]
        model_names = [model.name for model in self.models]
        for model in self.models:
            if model.provider not in provider_names:
                raise ValueError(
                    f"模型 {model.name!r} 的 provider={model.provider!r} 未在 llm.providers 中找到"
                    f"（可用：{provider_names}）"
                )
        for profile_name in ("agent", "digest"):
            profile = getattr(self.profiles, profile_name)
            for model_name in profile.model_list:
                if model_name not in model_names:
                    raise ValueError(
                        f"用途档 {profile_name!r} 的 model_list 引用未知模型 {model_name!r}（可用：{model_names}）"
                    )
        return self


class ModConfig(BaseModel):
    """MaiCraftMod 连接配置模型"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["server_bot", "client"] = Field(
        default="server_bot",
        description="操作哪种角色：server_bot = 服务端角色，按作息自动上下线；client = 本机游戏客户端里的角色",
    )
    url: str = Field(default="http://127.0.0.1:8766/mcp", description="mod 的 MCP 端点地址")
    events_wait_ms: int = Field(default=25000, ge=1000, le=55000, description="事件长轮询的单次等待毫秒数")
    bearer_token: str = Field(default="", description="访问 mod 端点用的 Bearer 令牌；留空表示端点不需要鉴权")


class AgentConfig(BaseModel):
    """agent 行为配置模型"""

    model_config = ConfigDict(extra="forbid")

    max_steps_per_turn: int = Field(default=30, ge=1, le=200, description="一轮对话里最多执行的动作步数")
    idle_replan_minutes: int = Field(
        default=10, ge=0, le=1440, description="空闲多少分钟后主动叫醒模型；0 表示不主动叫醒"
    )
    max_empty_turns: int = Field(default=3, ge=1, le=20, description="连续多少轮没有实际动作后停下")
    long_term_goal: str = Field(
        default="", description="人定的长期目标，原样放进提示词，优先于角色自己定的；留空时由角色自己定"
    )
    keep_recent_results: int = Field(default=6, ge=1, le=30, description="提示词里保留最近几条动作结果")
    memory_context_max_chars: int = Field(
        default=1500, ge=100, le=20000, description="每轮记忆背景一节的总字符上限，超了就截断"
    )
    persona_prompt: str = Field(default="", description="补充到系统提示词末尾的人设与说话风格说明")
    persona_file: str = Field(default="", description="外部人设文件路径，启动时读入系统提示词末尾")
    history_max_chars: int = Field(default=32000, ge=2000, le=200000, description="跨轮保留对话历史的总字符上限")


class ChatConfig(BaseModel):
    """聊天相关配置模型"""

    model_config = ConfigDict(extra="forbid")

    mention_names: list[str] = Field(default_factory=list, description="除角色名之外还接受哪些称呼")
    batch_window_ms: int = Field(default=2000, ge=200, le=10000, description="把相邻消息合并处理的等待毫秒数")
    nearby_distance: float = Field(default=24.0, ge=0.0, le=256.0, description="附近玩家无点名直接唤醒的距离门槛（米）")
    partner_window_ms: int = Field(
        default=120_000, ge=0, le=3_600_000, description="近期对话对象免点名唤醒时间窗（毫秒）"
    )
    recent_ttl_ms: int = Field(
        default=600_000, ge=10_000, le=3_600_000, description="最近双向对话窗保留的时长上限（毫秒）"
    )


class MaigoConfig(BaseModel):
    """Maigo 对接配置模型"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=False, description="是否启用 Maigo 对接")
    url: str = Field(default="http://127.0.0.1:8768", description="Maigo 服务地址")
    branch_id: str = Field(default="maicraft", description="在 Maigo 里使用的分支标识")
    visibility: Literal["public", "group", "private"] = Field(
        default="group", description="本 agent 的记忆在 Maigo 里的可见范围"
    )
    token: str = Field(default="", description="访问 Maigo 用的 Bearer 令牌；留空表示服务端不设令牌")
    heartbeat_seconds: int = Field(default=60, ge=5, description="上线期间给 Maigo 发心跳的间隔秒数")


class ServerBotConfig(BaseModel):
    """非直播时段服务端模式的参数配置模型"""

    model_config = ConfigDict(extra="forbid")

    wake_mode: Literal["schedule", "on_demand", "hybrid"] = Field(
        default="schedule",
        description="唤醒模式：schedule = 按作息自动上线；on_demand = 待命等外部指令上线；hybrid = 两者都支持",
    )
    poll_interval_seconds: int = Field(default=60, ge=1, description="服务端模式下轮询状态的间隔秒数")
    presence_debounce: int = Field(default=2, ge=1, description="在线状态抖动要连续几次才认定的次数")
    max_wake_offset_minutes: int = Field(default=5, ge=1, description="计划唤醒时刻最多允许多大的偏差分钟数")
    handover_wait_minutes: int = Field(default=10, ge=1, description="接管时等上一个 agent 交出的最长分钟数")
    quiet_idle_replan_minutes: int = Field(default=60, ge=1, description="安静时段空闲多少分钟后主动重新规划")
    quiet_max_empty_turns: int = Field(default=3, ge=1, description="安静时段连续多少轮没有实际动作后停下")


class MaicraftConfig(BaseModel):
    """Maicraft 配置模型"""

    model_config = ConfigDict(extra="forbid")

    meta: MetaConfig = Field(default_factory=MetaConfig, description="配置格式版本")
    logging: LoggingConfig = Field(default_factory=LoggingConfig, description="Logging配置")
    llm: LLMSectionConfig = Field(default_factory=LLMSectionConfig, description="LLM配置（连接/模型/用途档三层）")
    mod: ModConfig = Field(default_factory=ModConfig, description="mod连接配置")
    agent: AgentConfig = Field(default_factory=AgentConfig, description="agent行为配置")
    chat: ChatConfig = Field(default_factory=ChatConfig, description="聊天配置")
    maigo: MaigoConfig = Field(default_factory=MaigoConfig, description="Maigo对接配置")
    server_bot: ServerBotConfig = Field(default_factory=ServerBotConfig, description="服务端模式参数配置")


def template_path() -> Path:
    """包内自带的配置模板；装成 wheel 之后也在包里"""
    return Path(str(files("maicraft").joinpath("config-template.toml")))


def _get_version_from_toml(toml_path: str) -> Optional[str]:
    """从TOML文件中获取版本号"""
    try:
        with open(toml_path, "rb") as f:
            data = tomli.load(f)
        return data.get("meta", {}).get("version")
    except Exception:
        return None


def _compare_versions(template_version: str, config_version: str) -> bool:
    """比较版本号，返回True表示模板版本更高"""
    try:
        return version.parse(template_version) > version.parse(config_version)
    except Exception:
        # 如果版本号格式不正确，认为需要更新
        return True


def _parse_toml_with_comments(file_path: str) -> tuple[Dict[str, Any], str]:
    """解析TOML文件并保留注释"""
    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    # 使用tomli解析数据
    with open(file_path, "rb") as f:
        data = tomli.load(f)

    return data, content


def _is_sensitive_key(key: str) -> bool:
    """键名含密钥类词（key、token、secret、password）时视为敏感，日志里不输出取值"""
    lowered = key.lower()
    return any(word in lowered for word in ("key", "token", "secret", "password"))


def _update_config_from_template(config_path: str, template_path_str: str) -> None:
    """从模板更新配置文件，保留用户的自定义设置和注释"""
    logger = get_logger("ConfigLoader")

    try:
        # 读取模板和现有配置
        template_data, template_content = _parse_toml_with_comments(template_path_str)

        # 如果配置文件存在，读取现有配置
        existing_data = {}
        existing_content = ""
        if os.path.exists(config_path):
            existing_data, existing_content = _parse_toml_with_comments(config_path)

        # 创建备份
        if os.path.exists(config_path):
            backup_path = config_path + ".backup"
            shutil.copy2(config_path, backup_path)
            logger.info(f"[配置更新] 已创建备份文件: {backup_path}")

        # 合并配置：以模板为基础，保留用户的自定义值
        merged_data = {}

        # 首先添加模板中的所有配置项
        for section, values in template_data.items():
            if isinstance(values, dict):
                merged_data[section] = {}
                for key, template_value in values.items():
                    # 如果现有配置中有相同的键，且与模板值不同，则保留用户设置；
                    # api_key 的占位值不保留，版本号始终跟随模板
                    if (
                        section in existing_data
                        and key in existing_data[section]
                        and existing_data[section][key] != template_value
                        and not (key == "api_key" and existing_data[section][key] == "your-api-key")
                        and not (section == "meta" and key == "version")
                    ):
                        merged_data[section][key] = existing_data[section][key]
                        if _is_sensitive_key(key):
                            logger.info(f"[配置更新] 保留用户设置: {section}.{key} = 已设置（不显示）")
                        elif isinstance(existing_data[section][key], (str, int, float, bool)):
                            logger.info(f"[配置更新] 保留用户设置: {section}.{key} = {existing_data[section][key]}")
                        else:
                            # 结构值（清单/子表）不展开输出，避免把里面的密钥打进日志
                            logger.info(f"[配置更新] 保留用户设置: {section}.{key} = （结构配置，不展开）")
                    else:
                        merged_data[section][key] = template_value
            else:
                merged_data[section] = values

        # 生成新的配置文件内容，保留注释
        new_content = _generate_config_content_with_comments(merged_data, template_content, existing_content)

        # 写入更新后的配置
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(new_content)

        logger.info(f"[配置更新] 配置文件已更新: {config_path}")

    except Exception as e:
        logger.error(f"[配置更新] 更新配置文件失败: {e}")
        raise


def _format_toml_value(value: Any) -> str:
    """将Python标量值（或标量列表）转换为TOML字面量字符串，确保布尔为小写true/false。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        escaped = value.replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, (int, float)):
        return str(value)
    if value is None:
        return '""'
    if isinstance(value, list) and all(not isinstance(item, (dict, list)) for item in value):
        items = ", ".join(_format_toml_value(v) for v in value)
        return f"[ {items} ]"
    return f'"{value}"'


def _generate_config_content_with_comments(
    merged_data: Dict[str, Any], template_content: str, existing_content: str
) -> str:
    """生成包含注释的配置文件内容

    值是标量（或标量列表）的键直接写在本表内；值是字典的键展开成
    ``[父表.键]`` 子表；值是"全是字典的列表"的键展开成一行一个
    ``[[父表.键]]``。注释从模板里按同名表头/同名键提取，取不到就不写注释。
    """
    lines = []
    # 添加文件头注释
    lines.append("# Maicraft配置")
    lines.append("")

    def _emit_table(prefix: str, values: Dict[str, Any]) -> None:
        # 先写标量键，再写子表，保证 TOML 里键都归属正确的表头
        for key, value in values.items():
            if isinstance(value, dict) or (isinstance(value, list) and value and isinstance(value[0], dict)):
                continue
            key_comment = _extract_key_comment(template_content, prefix, key)
            if key_comment:
                lines.append(key_comment)
            lines.append(f"{key} = {_format_toml_value(value)}")
        for key, value in values.items():
            if isinstance(value, dict):
                sub = f"{prefix}.{key}"
                lines.append("")
                section_comment = _extract_section_comment(template_content, sub)
                if section_comment:
                    lines.append(section_comment)
                lines.append(f"[{sub}]")
                _emit_table(sub, value)
            elif isinstance(value, list) and value and isinstance(value[0], dict):
                sub = f"{prefix}.{key}"
                for item in value:
                    lines.append("")
                    section_comment = _extract_section_comment(template_content, sub)
                    if section_comment:
                        lines.append(section_comment)
                    lines.append(f"[[{sub}]]")
                    _emit_table(sub, item)

    # 为每个section生成内容
    for section, values in merged_data.items():
        lines.append("")
        section_comment = _extract_section_comment(template_content, section)
        if section_comment:
            lines.append(section_comment)

        lines.append(f"[{section}]")

        if isinstance(values, dict):
            _emit_table(section, values)
        else:
            lines.append(f"value = {_format_toml_value(values)}")

    return "\n".join(lines)


def _extract_section_comment(content: str, section: str) -> str:
    """从内容中提取表的注释：表头写作 ``[表名]`` 或数组表 ``[[表名]]`` 都认。"""
    lines = content.split("\n")
    for section_line in (f"[{section}]", f"[[{section}]]"):
        for i, line in enumerate(lines):
            if line.strip() == section_line:
                # 查找section前的注释
                for j in range(i - 1, -1, -1):
                    comment_line = lines[j].strip()
                    if comment_line.startswith("#"):
                        return comment_line
                    elif comment_line == "":
                        continue
                    else:
                        break
                break

    return ""


def _extract_key_comment(content: str, section: str, key: str) -> str:
    """从内容中提取key的注释：表头 ``[表名]`` 与 ``[[表名]]`` 都认。"""
    lines = content.split("\n")
    headers = (f"[{section}]", f"[[{section}]]")
    in_section = False

    for i, line in enumerate(lines):
        line_stripped = line.strip()

        # 检查是否进入目标section
        if line_stripped in headers:
            in_section = True
            continue

        # 如果遇到新的section，退出当前section
        if in_section and line_stripped.startswith("[") and line_stripped.endswith("]"):
            break

        # 在目标section中查找key
        if in_section and line_stripped.startswith(f"{key} ="):
            # 查找key前的注释
            for j in range(i - 1, -1, -1):
                comment_line = lines[j].strip()
                if comment_line.startswith("#"):
                    return comment_line
                elif comment_line == "":
                    continue
                else:
                    break
            break

    return ""


def _create_config_from_template(config_path: Path, template: Path) -> None:
    """把模板复制为配置文件"""
    logger = get_logger("ConfigLoader")

    if not template.exists():
        logger.error("[配置创建] 未找到config-template.toml文件")
        raise FileNotFoundError(f"config-template.toml文件不存在: {template}")

    config_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(template, config_path)
    logger.info(f"[配置创建] 已从模板创建配置文件: {config_path}")


def load_config(path: str | os.PathLike[str] | None = None) -> MaicraftConfig:
    """加载配置并校验成 MaicraftConfig

    文件不存在时从模板复制；存在时模板版本更高、或用户配置的版本号读不出来，就按模板
    升级一次（先备份，保留用户设置和注释）。找不到模板、校验不通过时抛
    :class:`ConfigValidationError`，消息是给用户看的中文说明。

    Args:
        path: 配置文件路径；不给时用运行目录下的 config.toml

    Returns:
        校验后的配置对象
    """
    logger = get_logger("ConfigLoader")

    config_path = Path(path) if path is not None else Path.cwd() / "config.toml"
    template = template_path()

    if not config_path.exists():
        if not template.exists():
            raise ConfigValidationError(
                f"没有找到配置模板：应该在 {template}。模板随程序一起打包，找不到通常说明安装不完整；"
                f"请重新安装本程序，或先把一份 config.toml 放到 {config_path}，再用 --config 指定它的路径。"
            )
        logger.info("[配置加载] 未找到config.toml文件，正在创建默认配置...")
        _create_config_from_template(config_path, template)
    else:
        template_version = _get_version_from_toml(str(template))
        config_version = _get_version_from_toml(str(config_path))
        # 用户配置的版本号读不出来（缺 [meta]（旧文件里是 [inner]）、缺 version、不是合法版本号）而模板在位时，
        # 也按模板升级路径处理一次：备份、去掉模板里没有的段和键、补上缺的、保留用户已有的值
        if template_version and (config_version is None or _compare_versions(template_version, config_version)):
            if config_version is None:
                logger.info(f"[配置更新] 旧配置读不到格式版本，按模板升级到 {template_version}")
            else:
                logger.info(f"[配置更新] 检测到模板版本更新: {config_version} -> {template_version}")
            _update_config_from_template(str(config_path), str(template))

    with open(config_path, "rb") as f:
        data = tomli.load(f)

    try:
        return MaicraftConfig.model_validate(data)
    except ValidationError as exc:
        lines = [f"配置文件校验失败：{config_path}"]
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"]) or "（顶层）"
            lines.append(f"- {field}：{error['msg']}")
        raise ConfigValidationError("\n".join(lines)) from exc
