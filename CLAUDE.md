# CLAUDE.md

Maicraft：基于 MaiCraftMod 的独立常驻 Minecraft agent。程序挂着等 mod 的事件，有必要时才调用大模型，由模型给 mod 下达目标。

## 常用命令

```bash
uv run pytest -q             # 跑全部测试，提交前必须全绿
uv run ruff check            # 代码检查
uv run ruff format --check   # 格式检查
uv run maicraft --check      # 连一次 mod，打印握手与角色、目标、技能概况后退出
uv run maicraft              # 常驻运行
```

测试提交前三样都要通过。测试与 ruff 的约定见下面"约定"。

## 目录结构与模块职责

```
src/maicraft/
├── main.py                  # 命令行入口：解析参数（--config / --check / --version）、组装各模块、常驻主循环与自检
├── config.py                # 配置模型（pydantic）与配置文件加载：配置模板打在包里，不存在就从包内模板创建，模板更新时升级旧文件
├── mod_client.py            # 连接 MaiCraftMod 内嵌的 MCP 端点：握手、会话、超时、断线后重连
├── control_client.py        # 连接 mod 的 /control 控制接口：查状态、请求唤醒与休眠，错误按可处置的情形分型
├── guardrail.py             # mod 安全护栏里作息时段的读取与下一个唤醒时刻的计算
├── agent_session.py         # 两种模式共用的在线会话：开关 agent 主循环、记录会话起止、签出签入 MaiGO 场次
├── client_supervisor.py     # 直播客户端模式的生命周期主循环：角色进世界就开始玩，离开世界就停下等
├── supervisor.py            # 服务端模式的生命周期主循环：待命/在线—有人在/在线—没人在三态切换、作息唤醒、被顶接续、退出下线
├── agent/                   # 与 mod 打交道的协议层、状态层与事件跟踪
│   ├── agent.py             # 主循环：读 mod 的事件，有必要时叫醒模型跑一轮，没事就挂着等
│   ├── mod_protocol.py      # mod 五个工具的注册名、统一回复格式与目标运行状态，只在这里解读一次
│   ├── wake_rules.py        # 叫醒规则：一种处境要不要叫醒模型、给模型看的那句话怎么写（纯函数）
│   ├── wake_queue.py        # 唤醒队列：立刻叫醒的内容与下次顺带捎上的内容
│   ├── presence.py          # 在线玩家名单：scene 全量读建名单，玩家进出事件维护，驱动两档空闲
│   ├── chat_filter.py       # 公屏筛选与长话拆分：哪些公屏消息唤醒模型，超长发言怎么拆成几条发
│   ├── event_stream.py      # 事件流长轮询的读取与游标管理（角色事件流和公屏事件流共用）
│   ├── goal_watch.py        # 后台目标跟踪：盯本 agent 下达的目标何时需要处理
│   ├── goal_registry.py     # 目标登记表：下达给 mod 的目标在内存里的记录与通知文案
│   ├── context.py           # 一轮对话里工具结果的收起与取回：太长或太旧时换成占位，原文按编号留着
│   ├── local_tools.py       # 程序自己加给模型的八个本地工具：notes、read_skill、retrieve、recall、四个记忆写入
│   ├── notes.py             # 模型写给自己的长期目标、笔记和待办：每个 Minecraft 存档一份 JSON 文件
│   ├── skills.py            # mod 发布的技能：从 MCP 资源清单认出 skill:// 资源，按名字读正文
│   ├── memory_service.py    # 共享记忆服务（MaiGO）的接口与空实现；接入还没实现
│   ├── memory_tools.py      # 记忆写入工具：模型提议、代码全校验、通过即落库并记审计，驳回给自纠建议
│   ├── world_identity.py    # 从 mod 报的 world 认出当前 Minecraft 存档，判定"换了存档"
│   ├── mod_facts.py         # 解析目标结果里的连锁挖矿统计与取材留坑回填事实
│   ├── recall.py            # 查记忆工具 recall：按关键词、玩家、时间窗搜本地库的活动记录与记忆，可注入结果来源
│   └── prompts/             # 给模型看的提示词：system.md 是系统提示词，client_mode.md 是直播客户端模式的补充
├── llm/                     # 大模型调用的统一通道：三层配置（连接/模型/用途档）与故障切换
│   ├── __init__.py          # LLMClient 薄接缝：agent 主循环等调用点用 OpenAI 线协议 dict 进出
│   ├── engine.py            # 调用引擎：按用途档的选型策略（原序/均衡/随机）定尝试顺序、单模型内重试、故障切换、慢调用告警
│   ├── bootstrap.py         # 装配层：把三层配置解析成 provider 池、模型索引与用途档快照
│   ├── payload.py           # 中立数据契约：引擎与厂商客户端之间厂商无关的请求/响应数据模型
│   ├── errors.py            # 错误分类：客户端把底层失败翻译成分类异常，引擎按分类表驱动重试决策
│   ├── clients/             # 厂商适配端调度表：按 client_type 构造客户端；openai/ 适配 OpenAI 兼容端点
│   ├── observation.py       # 调用观测：用量账与调用明细落库（正文只留预览）
│   ├── request_log.py       # 请求正文出库：一次调用的完整请求与响应写成按小时的 JSONL，按保留天数清理超期文件
│   ├── prefix_guard.py      # 前缀守卫：相邻两次请求的稳定前缀被改写时记告警（服务端前缀缓存失效提示）
│   ├── interrupt.py         # 主动中断：等待完整生成的同时让取消可靠地回收底层请求
│   ├── reasoning.py         # 思考链分离：把推理模型的思考与最终响应内容拆开
│   └── stall.py             # 流式停滞判据：连续一段时间没有输出块即判定上游挂死
└── utils/
    └── logger.py            # 基于 loguru 的日志：configure_from_config 按配置挂控制台与文件输出（轮转、保留、压缩），get_logger 给各模块返回带模块名标注的日志接口
```

## 约定

这些约定在日常改代码时都要遵守：

**命名与注释**。名字直接说事物是什么，不了解这个项目历史的开发者第一眼要能看懂；不用比喻（不把东西叫成"账本""旗标"之类），不造新词，不自造分类词。代码标识符用英文：类名 PascalCase，函数和变量 snake_case，私有成员前导下划线。注释和文档字符串用中文，只写"这段代码是什么、为什么这样设计"，不写变更记录和步骤编号。给模型看的消息前缀只用四种：`[系统]`（程序的通知）、`[角色]`（游戏角色身上发生的事）、`[游戏公屏]`、`[计时]`。

**时间**。代码里的时刻和时长用毫秒整数，变量名以 `_ms` 结尾；时钟从构造函数注入，测试里用假时钟推进。配置文件里的字段可以用对使用者友好的单位（比如分钟）。

**与 mod 的接口**。调 mod 的工具走 fastmcp 的 `call_tool_mcp`，拿协议原样的结果。mod 的业务拒绝（`ok: false`）是给模型看的反馈，是数据，不能当成异常或连接故障。不引入 Amaidesu 的运行时依赖，不和 Amaidesu 通信。

**代码质量**。所有函数和方法写完整的类型注解。服务对象通过构造函数注入，测试里用假件替换，不去 patch 私有成员。不为"将来可能用"写分支，只写当前任务要求的东西。不新增依赖。

**测试**。测试放在 `tests/` 下与 `src/` 对应的目录；假件统一放在 `tests/fakes.py`，只追加、不改变已有假件的行为。测试里不 sleep 等真实时间，不联网，时间用注入的假时钟推进。提交前 `uv run pytest -q` 全绿，`uv run ruff check` 和 `uv run ruff format --check` 通过。

**提交信息**。遵循 Conventional Commits：`type(scope): subject`；subject 用中文、动词开头、句末不加句号、约 30 个字符以内；fix 类 subject 必须点名被修复的缺陷，用"修复 X 因 Y 而 Z"的形态。改动限于一个模块时 scope 写模块名，跨整个仓库时不带。提交信息要说人话：任何人不看 diff 也能看懂，不用比喻和黑话，不写本地编号、过程标记和机器本地信息。版本号完全由用户决定，不自作主张推进版本号。

## 发布流程

dev 是开发主线，平时不动版本号；发布时的步骤与版本号规则见 [docs/release.md](docs/release.md)。

## 设计文档

- [记忆与数据存储设计](docs/memory-and-storage-design.md)：本地存储与 MaiGO 定位的正式设计，与实现一致。
- [MaiGO 联动契约](docs/maigo-integration.md)：场次、事件映射、待发队列语义的正式契约。

请用中文与我交流，并尽可能使用中文注释。
