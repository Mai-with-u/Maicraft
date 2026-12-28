# 记忆与数据存储设计

> 状态：**已实现**（本地存储、MaiGO 联动与 Amaidesu 历史数据迁移均已落地）。本文描述的就是代码里的现状，表名、文件名、配置键与实现一致，可对照 `src/maicraft/storage.py` 核对。
>
> 文中的"本项目"指 Maicraft 这个常驻程序。相邻仓库：MaiCraftMod（下称 mod）、MaiGO。

一句话结论：本地一个 SQLite 文件装两层——活动记录（流水账）与记忆（喂模型的长期知识）；MaiGO 是联动部署时的共享副本，不是本项目的记忆后端；mod 自己存的世界记忆只当实时状态读，不当长期记忆依赖。

## 1. 设计原则

1. **本地是完整记录。** 角色做过什么、见过什么人，以本地库为准；联动时上报给 MaiGO 的是副本，可以事后补发，丢了可以不补。
2. **只有进程结束后还要用、或者别的进程要读的信息才写到磁盘。**
3. **存储不能给常驻运行增加负担。** 不带额外的常驻进程；写库失败只降级（记日志、这次不落库），不让主循环停下。
4. **记忆的主要成本是进上下文的 token，不是磁盘。** 设计目标是让模型不必重复观察，而不是记得多。
5. **mod 只提供此刻的状态。** 角色以后还要记得的东西都由本项目保存；mod 里的世界记忆当作随时可能清空的缓存。

## 2. 本地存储

### 2.1 一个 SQLite 文件

运行目录 `data/maicraft.db`，Python 标准库 `sqlite3`，不引入 ORM、向量库或第三方数据库库。sqlite3 是同步库；写库都是单行小写入，在 asyncio 事件路径里直接同步写。打开失败（建库、迁移出错）时记日志并返回空实现：本次运行不落库，程序照常玩。

### 2.2 两层内容

**活动记录**是流水账，只追加不改，表前缀 `activity_`：

| 表 | 记什么 |
|---|---|
| `activity_sessions` | 会话起止与下线原因 |
| `activity_chat` | 聊天原话：方向（`in`/`out`）、发送者名字与编号、原文、是否私聊、时刻 |
| `activity_goals` | 目标起止：能力、目的、结束时刻、结果状态与摘要 |
| `activity_milestones` | 上报的要事（目标完成、阶段性成果） |
| `activity_usage` | 每次模型调用的 token 用量 |

**记忆**是喂模型的长期知识：

| 表 | 记什么 |
|---|---|
| `players` | 玩家名册，按 UUID 全服唯一：现名、曾用名、称呼、备注、角色、首见与末见。mod 只报得出名字时先按占位编号（`name:` 前缀）记，拿到 UUID 后原行升级成真编号 |
| `commitments` | 约定：对哪个玩家答应或被拜托了什么事，状态 `open`/`closed`（履行完）/`void`（作废） |
| `rules` | 别人交代的规矩，按存档编号（mod 的 `world.id`）区分 |
| `world_facts` | 要长期记住的世界事实，按存档编号区分 |

世界相关的表（`rules`、`world_facts`）按存档隔离，玩家按 UUID 跨存档共享。

### 2.3 表结构版本化

`schema_migrations` 注册表只记最新版本号，每版一个迁移函数、按列表排列。迁移**严格加一**：只允许"当前最新版 → 最新版+1"，启动时逐版应用、每版一个事务。库比程序新（注册表版本超过代码里的迁移数）时拒绝打开——用旧库文件跑新程序会把新表结构当缺失处理，宁可明确失败让人换程序版本。

### 2.4 进上下文的方式

- 每轮资料固定有"记忆背景"一节：在服玩家的往来卡、开放约定、本存档的规矩与世界事实、最近要事；总字符上限 `[agent].memory_context_max_chars`（默认 1500）。
- 模型可以用本地工具 `recall` 主动检索：按关键词、玩家、时间窗搜活动记录与记忆。
- 需要判断的记忆（称呼、备注、约定、规矩）由模型在整理轮里主动写库；纯机械的（见面更新末见、聊天落库）由程序自动记。

### 2.5 本库之外还写磁盘的

- `data/notes/<存档>.json`：模型写给自己的长期目标、笔记和待办，每个存档一个文件（早于本库存在，不并入本库）。待办可以写上级、理由和怎样算做完；配置里人定的长期目标优先于这里的。
- `usage/<模型>_usage.json`：按模型累计的用量与估算费用（本库的 `activity_usage` 存的是逐次明细）。
- `data/maigo_pending.jsonl`：联动部署时的上报待发队列，见第 4 节。
- `logs/`：文本日志，给人排错用，程序不读。
- `logs/llm_requests/YYYYMMDD-HH.jsonl`：每次模型调用的完整请求与响应正文，按小时一个文件。这是本程序唯一 GB 量级、按年增长的数据，因此按文件轮转清理：保留天数由 `[llm].request_log_retention_days` 控制（默认 30，`0` = 永久保留），超期文件在程序写入新的小时文件时删除，删除失败只告警。本库只存调用的统计与预览摘要（`activity_llm_calls` 等表，库内数据不做清理），库行经 `request_id` 与正文文件的一行 JSON 关联。

## 3. mod 记忆的定位

mod 自己存的世界记忆（箱子、设施、命名地点）**只当实时状态读**，不当长期记忆依赖。它会丢：容器方块没了对应记录当场删除、格式版本对不上整册读不出、删档重建后编号变了旧记忆读不到。所以角色需要长期记住的世界事实，程序在本项目的 `world_facts` 留一份；mod 那边每次现读，读到什么算什么。

## 4. MaiGO 的定位

MaiGO 是同一团队的共享记忆服务：同一个角色在群聊、直播、游戏端的程序里各做各的事，MaiGO 让它们互通记忆。对本项目它是**联动部署时的共享副本**，不是本项目的记忆后端。

- **单独部署**（默认，`[maigo] enabled = false`）：完全零依赖——不签出、不上报、背景与召回只走本地。这是正式支持的形态，不是故障降级。
- **联动部署**（`[maigo] enabled = true`）：MaiGO 承担四件事——场次记账（一次上线到下线是一个 `rehearsal` 场次，签出、心跳、签入）、经历上报（聊天、玩家进出、目标完成经 `events` 接口进库）、背景叠加（每轮资料在本地记忆背景之后叠 MaiGO 的稳定背景与实时动态）、召回一路（`recall` 工具同时查 MaiGO）。完整契约见 [maigo-integration.md](maigo-integration.md)。

口径重申：本地为完整记录，MaiGO 为联动时的共享副本。MaiGO 里丢失的内容，本地都在；本地从不从 MaiGO 恢复。MaiGO 返回的背景是资料，不是指令。

被推翻并删除的旧结论：MaiGO 定位"可选的跨程序记忆交换方、只用常驻端接口、不接场次信令"——2026-12-07 的设计讨论定案联动是一等公民，场次（rehearsal 签出/心跳/签入）、经历上报、背景叠加全部接入，见上方契约文档。

## 5. 已实现：Amaidesu 历史数据一次性迁移

角色此前在 Amaidesu（旧实现）里积累的玩家记忆已经带了过来。迁移工具是 `src/maicraft/migrate_amaidesu.py`，命令行运行：

```bash
uv run python -m maicraft.migrate_amaidesu --source <amaidesu.db 路径> [--target <maicraft.db 路径>] [--dry-run]
```

`--target` 默认 `data/maicraft.db`；`--dry-run` 只统计要迁什么、不写目标库。目标库用 `import_sources`（版本 2 迁移建的来源追踪表，`source` + `source_row_id`）记下每条已导入的源行，**重复运行同一命令时已导入的源行直接跳过，不会重复导入**；跑完打印各表导入与跳过条数。Amaidesu 的库缺哪张源表就跳过那一段并提示。时间字段 Amaidesu 本来就是毫秒整数，只做类型核对，核对不过的行跳过并计数。迁移只写本地库，不碰 MaiGO 与 mod。mod 的库不迁移、不依赖。

| Amaidesu 的表 | 进本库哪里 | 映射要点 |
|---|---|---|
| `game_players` | `players` | Amaidesu 按 (game, uuid) 记人，同一个 UUID 的多行合并成一人；现名取末见最晚的行，见过的其余名字进 `former_names`，`aliases` 并进 `display_name`（`名（常叫：…）`）；发过"忘了我"的玩家整段不迁；没有 UUID 的行按占位规则记 `name:<名字>` |
| `game_chat` | `activity_chat` | 只存过公屏，一律 `private=0`；direction `player`→`in`、`streamer`→`out`（发送者留空），`other`（认不出是谁、无原话）跳过；发送者按 `player_id` 连 `game_players` 拿名字与 UUID，UUID 为空按占位规则记 |
| `game_player_interactions` | `activity_milestones` | `kind="interaction"`；summary 用人话陈述（如"和 Steve 打过招呼（3 次）"），`fact` 里的原文引用拼进 summary |
| `commitments` | `commitments` | `target_player_id` 换算成玩家 UUID，对不上人的记空串；`closed`/`void` 的 `closed_at_ms` 用 `updated_at_ms` 兜底（Amaidesu 没有单独的结案时刻列） |
| `game_work_docs.pinned_rules` | `rules` | Amaidesu 没有独立的规矩表，跨场次持久化的钉住规矩存在 `game_work_docs.pinned_rules`（按 game + save_id）；`save_id` 就是本库的存档编号原样对上；每条规矩的时刻用该行的 `updated_at_ms` |

字段映射的权威依据是 Amaidesu 仓库的 `src/modules/storage/schema.py`。
