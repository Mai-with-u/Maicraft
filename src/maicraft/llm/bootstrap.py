"""LLM 装配层 - provider 池 / 模型索引 / profile 解析

负责把三层配置（providers / models / profiles）解析为运行期数据结构：

- **provider 池**：每个 ``[[llm.providers]]`` 项经 clients 调度表构造一个
  共享客户端实例，多个 profile / model 复用同一连接。
- **模型索引**：``[[llm.models]]`` 按 name 建索引并校验 provider 引用。
- **profile 解析快照**：``[llm.profiles.<name>]`` 的 ``model_list`` 锁定为
  有序的 (model, provider) 序列，连同选型策略（sequential / balance / random）
  一起供引擎定每次调用的尝试顺序。

引擎在 setup 期调用本模块，自身不接触装配细节。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from maicraft.llm.clients import get_client_impl
from maicraft.utils.logger import get_logger

__all__ = [
    "ProfileNames",
    "KNOWN_PROFILE_NAMES",
    "ResolvedModel",
    "ResolvedProfile",
    "build_resolved_profile",
    "index_models",
    "register_providers",
    "validate_profile_binding",
]


class ProfileNames:
    """用途 profile 命名常量（与配置 ``[llm.profiles.<name>]`` 一一对应）。

    profile 集合是封闭集合：权威成员清单由配置 schema 的
    :class:`maicraft.config.LLMProfilesConfig` 显式字段定义（见
    :data:`KNOWN_PROFILE_NAMES`），未知用途在配置加载与装配期一律硬错。
    """

    AGENT = "agent"
    DIGEST = "digest"


# 封闭 profile 集合的运行期权威源 = 配置 schema 容器的显式字段名集合。
KNOWN_PROFILE_NAMES: frozenset[str] = frozenset({"agent", "digest"})


def validate_profile_binding(profile_name: str) -> None:
    """校验组件声明的 profile 存在于封闭集合；未知 profile 硬错。

    消费方声明自己绑定的 profile 时调用本函数，声明错误在装配期暴露，
    不允许静默兜底。
    """
    if profile_name not in KNOWN_PROFILE_NAMES:
        raise ValueError(f"未知的 LLM 用途 profile: {profile_name!r}（封闭集合：{sorted(KNOWN_PROFILE_NAMES)}）")


class ResolvedModel(BaseModel):
    """单个 model 在引擎视角下的解析结果

    Attributes:
        model_name: model 注册名（对应 ``llm.models[].name``）
        model_identifier: 实际 API 模型标识
        provider_name: 关联 provider 名
        visual: 是否声明视觉能力
        reasoning_echo: 工具循环内是否回传该模型自己产出的思考
        context_window: 上下文窗口 token 总量（0 = 未配置）
    """

    model_name: str
    model_identifier: str
    provider_name: str
    visual: bool = False
    reasoning_echo: bool = True
    context_window: int = 0

    model_config = {"frozen": True}


class ResolvedProfile(BaseModel):
    """profile 解析快照（按选型策略确定每次调用的尝试顺序，失败按该顺序回退）"""

    profile_name: str
    slow_threshold_ms: int
    give_up_ms: int = 0  # 一个模型这么久没返回就放弃、切下一个；0 = 一直等
    selection_strategy: str = "sequential"  # 选型策略名：sequential / balance / random
    random_seed: int = 0  # random 策略的随机种子；0 = 不固定
    temperature: float = 0.3
    reasoning_effort: str = ""
    models: List[ResolvedModel] = Field(default_factory=list)

    model_config = {"frozen": True}


def register_providers(
    provider_configs: List[Dict[str, Any]],
    logger: Any = None,
    client_factory: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> Tuple[Dict[str, Tuple[Dict[str, Any], Any]], Dict[str, Any]]:
    """构造 provider 连接池：每个 provider 配置实例化一个共享客户端。

    Args:
        provider_configs: ``[[llm.providers]]`` 配置列表
        logger: 装配日志载体（引擎把自己的 logger 传入，保持日志名一致）
        client_factory: 客户端构造工厂；缺省 None 走 clients 调度表按
            ``client_type`` 构造，注入时每个 provider 配置都交给它实例化
            （测试注入替身客户端用，装配解析路径与其余步骤完全一致）

    Returns:
        (providers, provider_clients)：
        providers 为 ``{name: (配置, 客户端实例)}``；
        provider_clients 为 ``{name: 客户端实例}``（快速查找用）。
    """
    log = logger if logger is not None else get_logger("LlmBootstrap")
    providers: Dict[str, Tuple[Dict[str, Any], Any]] = {}
    provider_clients: Dict[str, Any] = {}
    for pcfg in provider_configs:
        name = pcfg.get("name", "default")
        if name in providers:
            raise ValueError(f"llm.providers 中存在重复的 provider name: {name!r}")
        client_type = pcfg.get("client_type", "openai")
        if client_factory is not None:
            client_instance = client_factory(pcfg)
        else:
            impl = get_client_impl(client_type)
            client_instance = impl(pcfg)
        providers[name] = (pcfg, client_instance)
        provider_clients[name] = client_instance
        log.info(f"已注册 provider '{name}' (客户端: {client_type}, 端点: {pcfg.get('base_url', 'N/A')})")
    return providers, provider_clients


def index_models(
    model_configs: List[Dict[str, Any]],
    providers: Dict[str, Tuple[Dict[str, Any], Any]],
) -> Dict[str, Tuple[Dict[str, Any], str]]:
    """按 name 索引 ``[[llm.models]]``，并校验 provider 引用存在。"""
    models: Dict[str, Tuple[Dict[str, Any], str]] = {}
    for mcfg in model_configs:
        mname = mcfg.get("name", "default")
        if mname in models:
            raise ValueError(f"llm.models 中存在重复的 model name: {mname!r}")
        provider = mcfg.get("provider")
        if provider not in providers:
            raise ValueError(
                f"llm.models[{mname!r}].provider={provider!r} "
                f"未在 llm.providers 中找到（可用：{sorted(providers.keys())}）"
            )
        models[mname] = (mcfg, provider)
    return models


def build_resolved_profile(
    pname: str,
    pcfg: Dict[str, Any],
    models: Dict[str, Tuple[Dict[str, Any], str]],
) -> ResolvedProfile:
    """构造 profile 解析快照：model_list → [(model_name, identifier, provider)]"""
    model_list = pcfg.get("model_list") or []
    if not model_list:
        raise ValueError(f"profile {pname!r} 的 model_list 为空（至少 1 个模型）")

    resolved_models: List[ResolvedModel] = []
    for mname in model_list:
        if mname not in models:
            raise ValueError(f"profile {pname!r}.model_list 引用未知 model {mname!r} （可用：{sorted(models.keys())}）")
        mcfg, provider_name = models[mname]
        resolved_models.append(
            ResolvedModel(
                model_name=mname,
                model_identifier=mcfg.get("model_identifier", mname),
                provider_name=provider_name,
                visual=bool(mcfg.get("visual", False)),
                reasoning_echo=bool(mcfg.get("reasoning_echo", True)),
                context_window=int(mcfg.get("context_window", 0) or 0),
            )
        )

    strategy_cfg = pcfg.get("selection_strategy") or {}
    if isinstance(strategy_cfg, dict):
        strategy_name = str(strategy_cfg.get("name", "sequential") or "sequential")
        seed = int(strategy_cfg.get("seed", 0) or 0)
    else:
        # 兼容 pydantic 对象形态（构造方直接传模型对象而非 dict）
        strategy_name = str(getattr(strategy_cfg, "name", "sequential") or "sequential")
        seed = int(getattr(strategy_cfg, "seed", 0) or 0)

    if strategy_name not in ("sequential", "balance", "random"):
        raise ValueError(
            f"profile {pname!r}.selection_strategy.name={strategy_name!r} 不认识，"
            "可选值：'sequential'（按 model_list 原序）、'balance'（优先选调用次数最少的模型）、"
            "'random'（每次随机打乱名单）"
        )

    return ResolvedProfile(
        profile_name=pname,
        slow_threshold_ms=int(pcfg.get("slow_threshold_ms", 15_000) or 15_000),
        give_up_ms=max(0, int(pcfg.get("give_up_ms", 0) or 0)),
        selection_strategy=strategy_name,
        random_seed=seed,
        temperature=pcfg.get("temperature", 0.3),
        reasoning_effort=pcfg.get("reasoning_effort", "") or "",
        models=resolved_models,
    )
