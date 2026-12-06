# 故事引擎 · AI 文字冒险

一个 AI 驱动的文字冒险游戏：新建时选择故事卡，AI 根据该卡的世界、人物与规则生成开场；你输入想做的事，AI 续写剧情。内置修仙「问道 · 玄苍大陆」和科幻「星港余波」。

## 玩法

- 点击「新建故事」，选择故事卡后开始。每张卡包含独立提示词、地图、人物、势力、物品及初始状态。
- 你在输入框自由输入任何行动（不是选项菜单）。
- AI 根据世界逻辑推进剧情，选择有真实后果。
- 网页端流式打字机效果，边生成边显示。「新建故事」可重新选卡开局。
- **自动存档**：每一手由独立 Temporal Workflow 执行，所有后处理完成后以 PostgreSQL CAS 原子提交；失败或取消不会污染正式存档。
- **可取消与可恢复**：生成期间可取消当前回合并立即重新输入；刷新页面会重新附着持久 SSE，模型节点失败会按策略重试。
- **用户隔离**：访问页面后必须先输入 `userid`，每个用户只会看到和操作自己的存档；已有存档使用 `default` 进入。
- **主角状态与物品记忆**：AI 每回合输出身体状态与关键物件，后端保存最新版主角状态并维护物品影子库；状态和近期相关物品会注入后续生成，冷物品收进折叠区，玩家提及时再召回。
- **世界记忆**：新建存档时可选择 RAG 或 AgeMem。RAG 保留固定召回及历史窗口，AgeMem 在回合前统一检索、回合后通过六种记忆工具维护长期记忆和共享 STM。点「记忆」可查看长期事实并询问主角理应知道的背景。
- **长期爽点**：爽点 Agent 在多轮之间维护一个尚未触发的高价值机缘或突破，并按剧情为现有世界机会动态关联故事卡中的技能、装备或身份等奖励；只有玩家满足明确条件且正文实际兑现后，异步审计才将其标记为已触发。

## 技术栈

- 后端：FastAPI + Temporal + SQLAlchemy + PostgreSQL，持久 SSE 流式转发
- 前端：原生 HTML/CSS/JS，`fetch` 读 SSE 流
- 本地召回：fastembed + BGE-small-zh，用于冷物品语义召回；不可用时自动降级为只保留热物品
- 模型：同时支持 **OpenAI 协议**（DeepSeek / 通义 / Kimi / 本地 vLLM / 兼容网关等）和 **Anthropic 协议**（Anthropic 官方或兼容网关），用 `LLM_PROTOCOL` 切换

## 快速开始

```bash
# 1. 装依赖（需要 Python 3.10+，本机用 3.11）
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 配置模型与基础设施
cp .env.example .env
# 编辑 .env 填入 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
docker compose up -d

# 首次迁移旧 SQLite（先检查，再显式写入；不会删除源文件）
./story db import-sqlite backend/data/saves.db --dry-run
./story db import-sqlite backend/data/saves.db --apply

# 3. 同时启动 API 与 Temporal Worker
./story serve --host 0.0.0.0 --port 8888
```

电脑本机访问 `http://127.0.0.1:8888`；同一局域网的手机访问电脑的局域网 IP，例如
`http://192.168.1.251:8888`。手机和电脑需要连接同一个 Wi-Fi，且系统防火墙需允许 8888 端口。

> `--timeout-graceful-shutdown 3`：`--reload` 检测到改动重启时，最多等 3 秒就断开旧连接。
> 否则正在进行的 SSE 流式请求（开场/行动生成）会让重启卡在 "Waiting for connections to close"。
> 想连前端热更新一起开：在命令前加 `LIVE_RELOAD=1`（改前端文件浏览器自动刷新）。

## CLI 与 Agent 测试

命令行和 Agent 测试入口：`./story --help`。支持全部游戏接口、流式 JSON 输出、后台任务等待、模板校验和场景断言，详见 [CLI 使用说明](docs/CLI.md)。例如：

```bash
./story health
./story saves create --user agent-test --card orbital --memory-mode agemem
./story runs list SAVE_ID --user agent-test
./story runs cancel RUN_ID --user agent-test
./story runs rerun RUN_ID narrative --mode current --user agent-test
./story test
# 独立目录与端口启动测试服务
./story serve --port 8901 --data-dir /tmp/story-agent-test --no-embed
```

使用返回的 `session_id` 执行 `./story play opening SID --user agent-test --wait`，随后通过 `play action` 推进，或用 `run examples/cli/orbital-smoke.json` 执行完整场景。

## 配置项（.env）

| 变量 | 说明 | 示例 |
| --- | --- | --- |
| `LLM_PROTOCOL` | 接口协议：`openai` 或 `anthropic` | `openai` |
| `LLM_BASE_URL` | 服务地址（不含 `/chat/completions` 或 `/messages`） | `https://api.deepseek.com/v1` |
| `LLM_API_KEY` | API Key | `sk-...` |
| `LLM_MODEL` | 模型名 | `deepseek-v4-flash` / `claude-sonnet-5` |
| `LLM_TEMPERATURE` | 采样温度，叙事建议 0.8~1.0 | `0.9` |
| `LLM_MAX_TOKENS` | 单次回复最大 token | `2048` |
| `MEMORY_LLM_*` | AgeMem 记忆 Agent 配置，默认继承主模型 | 未设置 |
| `JUDGE_LLM_*` | 剧情矛盾检查的模型配置，默认继承主模型 | 未设置 |
| `AGEMEM_CONTEXT_CHARS` | 共享 STM 文本预算，默认 6000 字符 | `6000` |
| `DIRECTOR_LLM_*` | 可选的独立导演模型配置；协议、地址、Key、模型默认继承主模型 | 未设置 |
| `DIRECTOR_EVENT_MAX_TOKENS` | 事件 Agent 结构化输出上限 | `350` |
| `DIRECTOR_PAYOFF_MAX_TOKENS` | 爽点 Agent 两字段输出上限 | `250` |
| `DIRECTOR_PACING_MAX_TOKENS` | 节奏 Agent 结构化输出上限 | `450` |
| `DIRECTOR_LLM_TIMEOUT` | 每个导演 Agent 的硬超时（秒） | `35` |
| `EMBED_ENABLED` | 是否启用冷物品语义召回；设 `0` 可关闭 | `1` |
| `EMBED_MODEL` | fastembed 模型名 | `BAAI/bge-small-zh-v1.5` |
| `STORY_DATA_DIR` | 独立 SQLite 存档目录，默认 `backend/data` | `/tmp/story-agent-test` |
| `DATABASE_URL` | 应用 PostgreSQL 异步连接地址 | `postgresql+asyncpg://.../become_immortal` |
| `TEMPORAL_ENABLED` | 是否启用持久回合 Workflow；启用后生成不回退旧链路 | `1` |
| `TEMPORAL_ADDRESS` | Temporal Frontend 地址 | `127.0.0.1:7233` |
| `TEMPORAL_NAMESPACE` | Temporal namespace | `default` |
| `TEMPORAL_TASK_QUEUE` | API 与 Worker 共享的任务队列 | `become-immortal-turns` |

旧配置 `DIRECTOR_LLM_MAX_TOKENS` 仍兼容：未设置三个专职 Agent 上限时，它会作为共同上限。

LLM 请求会写入 SQLite 的 `llm_request_metrics` 表，包含请求类型、模型、耗时、状态、字符量及供应商返回的缓存命中/未命中 token。RAG 模式的剧情历史每 10 轮更新一次阶段摘要，并保留最近 16 轮原文。AgeMem 模式由记忆 Agent 管理 STM，长期记忆保存在 memory_items，操作记录保存在 memory_operations。PostgreSQL 使用 pgvector 计算余弦距离，缺少向量扩展或模型时降级为本地检索。旧存档默认 RAG。已有 PostgreSQL 数据卷升级到 pgvector 镜像后须由数据库管理员在应用数据库执行 `CREATE EXTENSION IF NOT EXISTS vector;`。
| `EMBED_CACHE_DIR` | fastembed 模型缓存目录 | `backend/data/fastembed_cache` |

两种协议示例：

```bash
# OpenAI 协议（DeepSeek）
LLM_PROTOCOL=openai
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-v4-flash

# Anthropic 协议
LLM_PROTOCOL=anthropic
LLM_BASE_URL=https://api.anthropic.com/v1
LLM_MODEL=claude-sonnet-5
```

## 目录结构

```
backend/
  db.py        # SQLAlchemy 表定义与数据库连接
  run_store.py # 执行账本、事件流、取消栅栏与最终 CAS
  temporal_workflows.py   # TurnWorkflow / DebugRerunWorkflow
  temporal_activities.py  # 分支执行、Narrative 流与后处理 Activity
  worker.py    # Temporal Worker 入口
  cli.py       # 命令行入口：HTTP/SSE、本地工具和场景测试
  cli_client.py # CLI 的 JSON/SSE 传输与退出码
  background.py # 按存档观察后台任务，不改变 Agent 调度
  main.py      # FastAPI 入口，SSE 接口 + 静态前端挂载
  game.py      # 会话状态管理（内存态）
  llm.py       # OpenAI 兼容的流式客户端
  embed.py     # 本地 embedding 召回（可降级）
  prompts.py   # 模板加载、变量校验和系统规则组合
  prompt_templates/  # 按层与 Agent 拆分的通用 Markdown 提示词模板
  story_cards.py     # 世界包加载、校验和卡片目录
  story_cards/       # 每张故事卡一个目录：card.json + 题材 Markdown
frontend/
  index.html   # 页面
  style.css    # 古风暗色主题
  app.js       # SSE 流式渲染 + 打字机效果
story          # 使用项目虚拟环境启动 CLI
examples/cli/  # Agent 可执行的 JSON 场景
```

## 存档与持久化

- 正式存档和执行账本位于应用 PostgreSQL；Temporal 使用独立数据库保存 Workflow History。
- `backend/data/saves.db` 仅作为旧数据的只读导入来源和隔离单测后端。
- `execution_runs/nodes/llm_attempts/state_snapshots/execution_events` 保存请求、节点、真实模型尝试、节点边界状态和可续传 SSE；完整 Prompt 与 token delta 不写入 Temporal History。
- 每个开场或行动使用独立 `TurnWorkflow`，ID 为 `turn:{sid}:{target_turn}:{run_id}`。正式存档只在最后一次带版本、回合和活动 run 条件的 CAS 中更新。
- 取消会先写持久栅栏并释放 `active_run_id`，再请求 Temporal Cancel，因此旧 Worker 即使稍后恢复也无法提交。
- 每个存档包含：`messages`（喂给 LLM 的上下文，按 40 轮截断省 token）、`transcript`（展示用完整剧情，只增不删）、`character_state`（主角当前状态快照）、`world_memory`（长期世界记忆）与 `inventory`（物品影子库）。旧库中的 `lore` 会自动迁移为 `qa` 类型世界记忆。
- 每局另外保存完整的 `story_card` 快照，修改本地卡片只影响之后的新局；旧修仙存档自动补齐故事卡信息，保留原剧情和当前位置。
- 存档通过必填的 `X-User-ID` 请求头隔离，已有存档仍属于 `default` 用户。该机制适合可信环境下的本地多人区分，不提供密码鉴权。
- 故事卡接口：`GET /api/story-cards` 返回可选卡片；`POST /api/new` 接受 `{"story_card_id":"orbital"}`。省略卡片 ID 时兼容旧客户端，默认使用 `xiuxian`。
- 相关接口：`GET /api/saves` 列表、`GET /api/load` 读档、`GET /api/character-state` 主角状态、`POST /api/action` 行动续写、`POST /api/inquiry` 世界记忆问答、`GET /api/world-memory` 世界记忆列表、`POST /api/world-memory/delete` 删除世界记忆、`POST /api/rename` 改名、`POST /api/delete` 删除。旧 `/api/lore` 接口保留兼容。

## 物品召回

- 近期在正文中出现过的关键物品会保持为热物品，自动注入后续生成。
- 超过热窗口未被正文提及的物品会变冷，只在前端「其他随身物」中折叠展示。
- 玩家输入与冷物品语义相近时，后端用 fastembed 召回它，并重新注入本轮生成。
- `backend/data/fastembed_cache` 被 `.gitignore` 忽略；如果模型缓存不存在或 fastembed 加载失败，服务不会崩，只会跳过语义召回。可设置 `EMBED_ENABLED=0` 显式关闭。

## 说明与后续

- 上下文默认保留最近 40 轮（见 `game.py` 的 `MAX_TURNS`），防止过长。
- 通用提示词在 `backend/prompt_templates/`，变量使用 `${name}`；题材提示词与世界数据在 `backend/story_cards/`。修改后需重启后端。见 [提示词维护说明](docs/PROMPTS.md) 和 [故事卡编写说明](docs/STORY_CARDS.md)。
- 当前用户区分是本地隔离机制；公网部署仍需接入账号认证，并由服务端签发、校验身份。
