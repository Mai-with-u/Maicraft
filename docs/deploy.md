# 部署与运维手册

写给要把 maicraft 部署到 Minecraft 服务端所在 Linux 服务器上的服主，不需要了解项目的开发经过。读完这篇你能得到：游戏里一个无人值守的角色，到点自动上线陪玩家玩，没人时自己过日子，离线前把经历记下来。

两种部署形态：

- **单独部署**（默认）：只跑 maicraft agent，不需要 MaiGO，`[maigo] enabled = false`。
- **联动部署**：另外跑一个 MaiGO 服务，角色在游戏、群聊、直播几处共享记忆，`[maigo] enabled = true`。

两种形态的 agent 安装步骤完全一样，区别只在 `[maigo]` 配置段和要不要装 MaiGO。

## 前置条件

- 一台 Linux 服务器（agent 就跑在 Minecraft 服务端所在的机器上）。
- Python 3.12 和 [uv](https://docs.astral.sh/uv/)。装 uv：`curl -LsSf https://astral.sh/uv/install.sh | sh`。
- Minecraft 服务端已装 [MaiCraftMod](https://github.com/Mai-with-u/MaiCraftMod)，并确认 mod 版本支持纯服务端模式（服务端角色与管理端点）。用 `uv run maicraft --check` 能连上 mod 即说明装好了。

## 一、配置 mod 侧（服务端角色）

打开 Minecraft 服务端的 `<服务端>/config/maicraft-server.json`，在顶层加（或补全）`serverBot` 块：

```json
{
  "serverBot": {
    "enabled": true,
    "bindHost": "127.0.0.1",
    "port": 8767,
    "bearerToken": "换成一段随机字符串",
    "characterUuid": "角色的玩家 UUID",
    "guardrail": {
      "zone_id": "Asia/Shanghai",
      "allowed_windows": [
        {
          "days": ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY"],
          "start": "19:00",
          "end": "23:00"
        },
        {
          "days": ["SATURDAY", "SUNDAY"],
          "start": "09:00",
          "end": "23:30"
        }
      ],
      "max_session_duration_seconds": 7200,
      "idle_timeout_seconds": 1800,
      "min_tps": 15.0
    }
  }
}
```

逐项说明（字段与默认值以 mod 的 `ServerBotConfig` / `ServerBotGuardrail` 代码为准）：

- `enabled`：是否启用服务端角色，默认 `false`，必须显式改成 `true`。
- `bindHost`：管理端点监听地址，默认 `127.0.0.1`。保持默认即可——agent 就在同一台机器上。**改成非本机地址（如 `0.0.0.0`）时 mod 强制要求非空 `bearerToken`，否则拒绝启动。** 即使绑本机，也建议配上令牌：同机的其他进程误发一次唤醒请求就能把角色叫上线。
- `port`：管理端点端口，默认 `8767`（本机直播客户端模式用的是 8766，两者错开）。
- `bearerToken`：HTTP Bearer 令牌。**必须和 agent `config.toml` 里 `[mod].bearer_token` 填同一个字符串。**
- `characterUuid`：**必须显式填**角色的玩家 UUID。不填的话，服务端角色不会和直播客户端共用同一个存档身份——也就是说"真人客户端上线就顶掉服务端角色"的交接不生效。
- `guardrail`：安全护栏策略，控制角色什么时段能上线、一次最多在线多久：
  - `zone_id`：时段判断用的 IANA 时区。**默认是 `UTC`，必须改成 `Asia/Shanghai`**，否则你写的时段会整体错位 8 小时。
  - `allowed_windows`：允许上线的时间窗口白名单。每一项是 `{"days": ["MONDAY", ...], "start": "HH:mm", "end": "HH:mm"}`，星期用英文全大写；`start` 大于 `end` 表示跨午夜。列表留空表示全天允许。
  - `max_session_duration_seconds`：单趟最长在线秒数，默认 7200（2 小时）。到点 mod 让角色正常下线存档；**只要还在时段内，agent 会立刻发起下一趟，所以整段在线时间由时段表决定，不用怕这 2 小时把角色掐断在半路。**
  - `idle_timeout_seconds`：没有任何工具调用多久后自动休眠，默认 1800。agent 活着时会持续连着事件流，正常不会触发；这个值兜的是 agent 进程崩溃后没人管的情况。
  - `min_tps`：服务器 TPS 低于此值拒绝唤醒，默认 15。

改完配置重启 Minecraft 服务端，角色配置就生效了。

## 二、安装 agent

```bash
# 拉代码
git clone https://github.com/Mai-with-u/Maicraft.git /opt/maicraft
cd /opt/maicraft

# 装依赖（Python 3.12；uv 会自动准备虚拟环境）
uv sync

# 先手动跑一次，让它从模板生成 config.toml，并确认能连上 mod
uv run maicraft --check
```

然后编辑运行目录下的 `config.toml`（逐段的含义也写在模板注释里），要看的段落如下。

### `[mod]`：与 mod 的连接

```toml
[mod]
mode = "server_bot"
url = "http://127.0.0.1:8767/mcp"
bearer_token = "与 mod 侧 serverBot.bearerToken 相同的字符串"
```

注意端口是 **8767**（mod 的服务端模式端点），不是直播客户端模式的 8766。要操作本机客户端里的角色，见 [README](../README.md) 的"两种运行模式"。`bearer_token` 必须与 mod 侧 `serverBot.bearerToken` 一字不差。

### `[llm]`：模型

大模型调用走"连接 → 模型注册 → 用途档"三层配置：一条连接（`[[llm.providers]]`）服务多个模型；模型注册（`[[llm.models]]`）给每个模型起引擎内的名字，登记实际 API 标识、价格与上下文窗口；用途档（`[llm.profiles.*]`）声明每个用途用哪几个模型与起跑顺序怎么定——`selection_strategy` 选 `sequential`（按 `model_list` 原序，默认）、`balance`（优先选累计调用次数最少的模型）或 `random`（每次随机打乱，可固定 `seed` 复现）。策略只决定起跑顺序，某个模型失败后仍按这个顺序依次切下一个。`agent` 是主循环的工具调用档，`digest` 是整理、记忆提炼等提炼类调用的小档。

`[llm]` 段还有 `request_log_retention_days`（默认 30）：每次模型调用的完整请求与响应正文写在 `logs/llm_requests/` 下按小时的 JSONL 文件里，超过保留天数的文件会在程序写入新的小时文件时自动删除；填 `0` 表示永久保留。库里（`data/maicraft.db`）只存调用的统计与预览摘要，完整正文只在这个目录里。

```toml
[[llm.providers]]
name = "default"
base_url = "https://api.example.com/v1"  # 本地模型（Ollama、LM Studio 等）也提供 OpenAI 兼容接口，同样填这里
api_key = "API 密钥"                     # 无鉴权的端点留空

[[llm.models]]
name = "main"                       # 模型注册名，被下面用途档的 model_list 引用
model_identifier = "deepseek-chat"  # 实际发给端点的 model 字段
provider = "default"
visual = false                      # 模型能看图就改 true
# 价格按每百万 token 填：price_in 输入价、price_out 输出价。
# cache = "none" 全价记账；"hit_discount" 分段记账（缓存命中按 cache_price_in、未命中按 price_in），
# 用 DeepSeek 等缓存价差大的模型时选 hit_discount 并填 cache_price_in。
# 注意：cache = "none" 却填了非 0 的 cache_price_in，启动时校验直接报错。
price_in = 2.0
price_out = 8.0
cache = "hit_discount"
cache_price_in = 0.2

[llm.profiles.agent]
model_list = ["main"]    # agent 主档：主循环的工具调用轮次
temperature = 0.3

[llm.profiles.digest]
model_list = ["main"]    # digest 提炼档：整理轮、记忆提炼等提炼类调用
temperature = 0.3
```

至少要有一个 provider；`model_list` 引用的模型注册名必须已在 `[[llm.models]]` 登记、且它的 `provider` 指向已配置的连接，否则启动报错。其余字段（重试、慢调用告警阈值、放弃等待、思考强度）模板里有注释，一般不用动，逐键说明见 `config-template.toml`。

### `[server_bot]`：服务端模式的运行参数

全部有合理默认值，一般不用动：

- `poll_interval_seconds` = 60：等真人退服时多久探测一次状态。
- `presence_debounce` = 2：玩家进出状态要连续几次一致才认定，防抖。
- `max_wake_offset_minutes` = 5：上线时刻在时段起点上加 0 到这么多的随机偏移，让作息不像机器定点打卡。
- `handover_wait_minutes` = 10：被真人客户端顶掉后，看到真人退服再等这么多分钟才重新唤醒。
- `quiet_idle_replan_minutes` = 60：没人在时多久主动规划一轮。
- `quiet_max_empty_turns` = 3：没人在时连续多少轮没事可做就停下等人。

作息时段本身不在这里配——单一来源是 mod 侧护栏的 `allowed_windows`，agent 从 mod 的状态接口读出来自己算唤醒时刻。

### `[maigo]`：联动部署才需要

```toml
[maigo]
enabled = true
url = "http://127.0.0.1:8768"
token = "与 MaiGO 的 MAIGO_AUTH_TOKEN 相同的字符串"
branch_id = "maicraft"
visibility = "group"
```

单独部署保持 `enabled = false`（默认），这一段其余的都不用管。联动部署的完整说明见第四节。

## 三、启用 systemd 服务

仓库的 `deploy/` 目录有两份 systemd unit 示例：`maicraft-agent.service`（必装）和 `maigo.service`（联动部署才要）。复制到 `/etc/systemd/system/` 下，按文件里的注释改好部署目录与用户，然后：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now maicraft-agent   # 开机自启并立即启动
journalctl -u maicraft-agent -f              # 看实时日志
```

程序自己的日志文件在运行目录 `logs/` 下（保留策略见 `[logging]` 配置）。

## 四、联动部署：装 MaiGO

MaiGO 是共享记忆服务：同一个角色在游戏、群聊、直播各处的程序把经历上报给它，它再把这些经历整理成背景资料发回去。联动部署时 MaiGO 与 agent 同机，本机互调、无 TLS，靠令牌鉴权。

```bash
git clone https://github.com/Mai-with-u/MaiGO.git /opt/maigo
cd /opt/maigo
uv sync
```

MaiGO 用 uv 管理，入口同样是 console script（`maigo = maigo.main:main`），鉴权令牌用环境变量 `MAIGO_AUTH_TOKEN`。把 `deploy/maigo.service` 复制到 `/etc/systemd/system/`，改好路径与用户，并在 `Environment=MAIGO_AUTH_TOKEN=…` 处填一段随机字符串。启用：

```bash
sudo systemctl enable --now maigo
```

两处令牌必须同值：**这里的 `MAIGO_AUTH_TOKEN` 与 maicraft `config.toml` 的 `[maigo].token` 填同一个字符串**。`[maigo].url` 指向本机 8768（MaiGO 默认端口）。

`branch_id = "maicraft"` 是本 agent 在 MaiGO 里的分支标识，MaiGO 侧已登记这个端名，不要改。`visibility = "group"` 是本 agent 上报的记忆在 MaiGO 里的可见范围，含义见 [maigo-integration.md](maigo-integration.md)。

## 五、升级

```bash
cd /opt/maicraft        # 联动部署时 MaiGO 同理
git pull
uv sync
sudo systemctl restart maicraft-agent
```

升级后第一次启动时，如果配置模板有更新，程序会自动升级 `config.toml`（先备份成 `config.toml.backup`，保留你的设置和注释）。本地数据库 `data/maicraft.db` 的表结构也由程序自动迁移，不需要手工处理。

## 六、常见问题

**端口 8767 被占用**：mod 的管理端点起不来。换一个端口（改 `serverBot.port`，同步改 `[mod].url`），或用 `ss -ltnp | grep 8767` 找出占用的进程处理。

**启动时日志里有 `409 client_online`**：这是真人客户端正在线上，属于正常现象。真人客户端用同一账号登录会顶掉服务端角色（交接），agent 会等真人退服、再等 `handover_wait_minutes` 分钟的缓冲后重新唤醒。

**角色上线时间和你写的时段对不上**：九成是 mod 侧 `guardrail.zone_id` 没改，还是默认的 UTC——UTC 的 19:00 是北京时间次日凌晨 3:00。改成 `Asia/Shanghai` 并重启 Minecraft 服务端。

**MaiGO 挂了会影响游戏吗**：不会。联动部署下 MaiGO 不可用时角色照常玩，上报的经历先落在本地 `data/maigo_pending.jsonl` 待发队列里，MaiGO 恢复后自动补发；语义细节见 [maigo-integration.md](maigo-integration.md)。唯一需要人工的是日志里出现"令牌有问题（HTTP 401/403）"——核对两边令牌后重启 agent。

**想先在 Windows 上试试**：可以，README 的"安装与运行"一节是本机直跑的说明；但无人值守部署（systemd、作息上线）只支持 Linux。
