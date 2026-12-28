# Maicraft

Maicraft 是一个独立运行的程序，通过 [MaiCraftMod](https://github.com/Mai-with-u/MaiCraftMod) 操作 Minecraft 里的一个角色。程序常驻运行：没事时挂着等 mod 的事件，有必要时才调用大模型，由模型决定给 mod 下达什么目标。mod 像正常玩家那样用游戏的正常交互把目标做成，并如实报告结果。

仓库地址：<https://github.com/Mai-with-u/Maicraft>

> 当前实现还没有做过实机验证，请先在备份过的测试世界里试用。

## 前提

- Python 3.12
- [uv](https://docs.astral.sh/uv/)
- 装了 MaiCraftMod 的 Minecraft 客户端，或者开了服务端角色的 Minecraft 服务端（见下面"两种运行模式"）
- agent 必须和游戏在同一台机器上：mod 的 MCP 端点只允许本机访问

## 安装与运行

Windows 下双击 `start.cmd`，它先安装依赖（`uv sync`）再启动程序。参数会原样传给程序，所以也可以 `start.cmd --check`。

或者手动执行：

```bash
uv sync
uv run maicraft            # 常驻运行，Ctrl+C 退出
uv run maicraft --check    # 连一次 mod，打印握手信息与角色、目标、技能概况后退出
uv run maicraft --version  # 打印版本号
uv run maicraft --config 其他路径.toml  # 指定配置文件，默认用运行目录下的 config.toml
```

第一次运行时，程序会从随程序打包的 `config-template.toml` 复制生成 `config.toml`，所以在任意目录都能运行。运行前必须先填 `[llm]` 里的模型和 API key。之后模板更新时，程序会升级旧配置文件（先备份，保留你的设置和注释；模板里没有的旧段和旧字段会被去掉）。从旧版本升级时，原文件留有 `config.toml.backup` 备份。

## 两种运行模式

用 `[mod].mode` 选操作哪种角色，`[mod].url` 的端口要跟着改：

| | `server_bot`（默认） | `client` |
|---|---|---|
| 操作的角色 | 服务端角色，没有画面 | 本机游戏客户端里的角色，例如直播用的客户端 |
| 端口 | 8767 | 8766 |
| 什么时候玩 | 按 mod 侧的作息自动上下线 | 人把客户端开进世界后开始，退出世界后停下 |
| 真人用客户端登录 | 让位，等真人退服 | 正常情况，照常玩 |
| 服务器里没有别人 | 放慢，默认 60 分钟想一次 | 不放慢，按 `[agent].idle_replan_minutes` |

`client` 模式的用法：

1. 在 `config.toml` 里写 `[mod].mode = "client"`，`url` 保持默认的 `http://127.0.0.1:8766/mcp`。从旧配置升级时要自己加上 `mode` 这一行。
2. 运行 `uv run maicraft`。它和游戏谁先开都行，游戏没开或停在主菜单时会一直等。
3. 进入世界，角色开始玩。掉线重进、重启游戏后会自动接上，不用重启 Maicraft。

同一个客户端同时只能由一个程序操作。用 Maicraft 时，先停用其他会操作这个客户端的程序（例如 Amaidesu 自带的 Minecraft 玩法），否则会抢着下达目标。

停掉 Maicraft 不会关闭游戏，也不会取消已经下达的目标，角色会把手上的目标做完。`[server_bot]` 里的上下线设置在这个模式下不起作用，也不接收 MaiGO 转来的上线、下线指令。

## 配置

配置文件是 TOML 格式，逐段说明（字段含义也写在模板的注释里）：

- `[llm]`：调用的模型。`model`（模型名称）、`api_key`（API 密钥，必须自己填）、`base_url`（API 地址，留空用服务方默认）、`temperature`、`max_tokens`、`supports_vision`（模型能不能看图；不能时画面只取旁边的文字）、`request_timeout_s`。
- `[mod]`：与 mod 的连接。`mode`（操作服务端角色还是客户端里的角色，见上面"两种运行模式"）、`url`（mod 的 MCP 端点地址，默认 `http://127.0.0.1:8766/mcp`）、`events_wait_ms`（事件长轮询的单次等待毫秒数）。
- `[agent]`：agent 行为。`max_steps_per_turn`（一轮对话里最多执行的动作步数）、`idle_replan_minutes`（空闲多少分钟后主动叫醒模型，0 表示不叫醒）、`max_empty_turns`（连续多少轮没有实际动作后停下）、`long_term_goal`（长期目标，原样放进提示词）、`keep_recent_results`（提示词里保留最近几条动作结果）。
- `[chat]`：公屏聊天。`mention_names`（除角色名之外还接受哪些称呼）、`batch_window_ms`（把相邻消息合并处理的等待毫秒数）。
- `[maigo]`：MaiGO 共享记忆服务的对接。目前只定义了接口，还没有接入；`enabled = true` 时程序会打一条警告并按未启用运行。

另有 `[logging]` 和 `[meta]` 两段，一般不用动：

- `[logging]`：日志。`enabled`（是否写日志文件）、`format`（文件里每行是纯文本 `text` 还是一个 JSON 对象 `jsonl`）、`directory`（日志目录，相对运行目录）、`level`（写进文件的最低级别，`DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` 之一）、`console_level`（控制台的最低级别）、`rotation`（单个文件多大时轮转，如 `"10 MB"`）、`retention`（轮转出的旧文件保留多久，如 `"7 days"`）、`compression`（旧文件的压缩格式，如 `"zip"`）。
- `[meta]`：配置格式版本，由升级流程自动推进，不要手动改。

## 运行时会生成的文件

都在运行目录下：

- `config.toml`：你的配置文件（第一次运行时从模板生成）。
- `logs/`：一个按大小轮转的日志文件 `maicraft_<时间>.log`，轮转出的旧文件压缩保留。
- `data/notes/`：模型写给自己的长期目标（配置里的 `long_term_goal` 优先，留空时才由模型自己定）、笔记和待办，按 Minecraft 存档分开，一个存档一个 JSON 文件。
- `usage/`：模型用量记录，一个模型一个 JSON 文件，含 token 数和按内置价格表估算的费用。

## 无人值守部署（服务端模式）

把 agent 部署到 Minecraft 服务端所在的 Linux 服务器上，让角色按作息表自动上线陪玩家玩：mod 侧开服务端角色（`serverBot`），agent 侧用 systemd 常驻。完整步骤（含 mod 与 agent 两侧的配置清单、联动部署 MaiGO、常见问题）见 [docs/deploy.md](docs/deploy.md)。

## 它怎么工作

程序通过 mod 内嵌的 MCP 端点连到游戏，用长轮询读两条事件流：角色事件流和游戏公屏事件流。以下情况会叫醒模型跑一轮对话：

- 角色身上发生了它自己处理不了的事（身体需求没人管、死亡），或计时到点；
- 模型下达的目标提问、被暂停、结束或长时间停滞；
- 公屏上有私聊或点名（原话里出现角色名或配置的称呼）的消息；其余公屏消息只进最近的聊天记录，不叫醒模型；
- 空闲超过 `idle_replan_minutes` 分钟时主动叫醒，让模型重新想想做什么。

一轮对话里，模型可以调用 mod 的四个工具：`observe`（看自己和周围）、`lookup`（查能力与资料）、`execute`（下达目标）、`goal`（查看与管理目标），以及程序自己提供的三个本地工具：`notes`（读写长期目标、笔记和待办）、`read_skill`（读 mod 发布的技能正文）、`recall`（取回之前被收起的工具结果原文）。工具结果太长时在提示词里换成占位，原文按编号留着，模型可以用 `recall` 取回。

给模型看的完整提示词在 `src/maicraft/agent/prompts/system.md`。

## 旧版本

基于 mineflayer 的旧实现固定在 tag `mineflayer-legacy`，不再维护。

## 许可证

[MIT](LICENSE)
