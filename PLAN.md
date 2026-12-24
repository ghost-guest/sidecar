# Skill Router Sidecar — 实现方案

> 本地能力路由服务：每轮对话自动判断该用哪些 Skill / MCP 工具，跨 agent、跨操作系统。
> 版本：v0.1（方案稿） 日期：2026-12-23

---

## 0. TL;DR

做一个**本地常驻 sidecar**（`skr`）：离线建立「技能 + MCP 工具」统一索引，每轮对话被 hook 强推一次，输出三档决策（inject / hint / drop），并维护会话级技能状态。

三个不可让步的结论：

1. **入口用 hook，不用 MCP。** MCP 是 pull（模型得先想起来调），而"模型没想起来"正是要解决的问题。
2. **索引正文，不索引描述。** 实测本机 582 个技能，描述中位数 713 token、总元数据约 85 万 token —— 塞不进上下文，而且光看描述分不清相似技能。
3. **跨平台是架构约束，不是适配工作。** 核心不得依赖 MLX / launchd / bash；Windows 上必须能跑通全链路。

---

## 1. 调研结论（开源现状）

### 1.1 已有项目

| 项目 | 定位 | 可复用部分 | 结论 |
|---|---|---|---|
| [SkillRouter](https://github.com/zhengyanzhao1997/SkillRouter) 285★ | 8 万技能池 retrieve-and-rerank，开 0.6B 检索/重排模型，Hit@1 74% | 方法论 + 可选模型权重（HF: zhengyanzhao1997/SkillRouter-*-Embedding/Reranker） | **核心依据**：正文才是召回信号 |
| [Vibe-Skills](https://github.com/foryourhealth111-pixel/Vibe-Skills) 3.9k★ | 技能编排 agent（先选技能再拆任务） | 设计理念（少而准 + 依赖排序） | 是整套 agent，不是路由层，不复用 |
| [SkillOrchestra](https://github.com/jiayuww/SkillOrchestra) | NeurIPS'26，学习式路由 | 论文思路 | 需训练，v1 不做 |
| [microsoft/mcp-gateway](https://github.com/microsoft/mcp-gateway) 947★ | MCP 反向代理 + 工具级路由 | 工具发现/转发思路 | k8s 基础设施，不复用 |
| [semantic-router](https://github.com/aurelio-labs/semantic-router) 4.1k★ | 向量/小模型意图路由，含阈值校准 | 决策阈值策略 | 思路参考，实现自写（避免多一层依赖） |

结论：**没有现成的"跨 agent + 每轮强推 + 会话粘性"方案**。路由算法是成熟问题，缺的是采集归一化和注入管道。

### 1.2 各家 hook 机制（跨平台关键）

| 客户端 | 每轮注入点 | macOS | Windows | 备注 |
|---|---|---|---|---|
| Claude Code | `UserPromptSubmit` hook | ✅ | ✅ 已有先例（`~/.orca/agent-hooks/claude-hook.cmd`） | 本机 settings.json 已挂 15 类 hook，需**追加**不覆盖 |
| Codex CLI | 无常驻 hook；`~/.codex/config.toml` + AGENTS.md + 包装器 | ✅ | ✅ | 走 CLI wrapper |
| opencode | 插件 / AGENTS.md | ✅ | ✅ | 走 CLI wrapper |
| Alma | 内置 ToolSearch + 可配置 hook | ✅ | ✅ | 与内置能力对齐，不抢它 |
| 任意 agent | MCP meta-tool（`skill_route`/`skill_load`） | ✅ | ✅ | 兜底通道 |
| 完全封闭 | 系统提示 30 字规则 | ✅ | ✅ | 最后手段 |

### 1.3 本机真实资产（决定索引设计）

```
SKILL.md 总数 612（跟随符号链接 1295）→ 去重后 582 个技能、606 份唯一正文
正文总量 ≈ 10.7 MB
描述长度：中位 713 token，p90 3696，最大 24715
元数据总量 ≈ 85 万 token  ← 全量塞系统提示 = 不可能
115 个技能带 disable-model-invocation  ← 禁止自动路由，必须过滤
MCP：Claude 全局 18 个 server + Alma 4 个
多源重叠：~/.claude/skills、~/.codex、~/.agents/skills 三处大量重复
```

这组数字说明三件事：必须去重、必须过滤 `disable-model-invocation`、必须索引正文分块。

---

## 2. 目标与非目标

**目标**
- 每轮对话零配置自动路由，用户不需要说"用 xx 技能"
- 技能触发一次后，后续轮次保持可用状态，不重复刷屏、也不丢失
- 一个索引服务同时服务 Claude Code / Codex / opencode / Alma / 任意 MCP 客户端
- macOS + Windows 全链路可用，公司机器无管理员权限也能装
- 默认全离线，不产生 API 费用；需要更强判断时才可选接 LLM

**非目标（v1 明确不做）**
- 训练模型 / 学习排序
- 图形界面（只做 CLI + 一个静态统计页）
- 自动改写 SKILL.md、自动安装技能
- 跨机器实时同步（M3 之后再考虑共享评测集）

---

## 3. 总体架构

### 3.1 分层

```
          ┌──────────── 客户端层 ────────────┐
          │ Claude hook │ Codex wrap │ MCP meta-tool │ CLI │
          └───────────────┬──────────────────┘
                          │ HTTP 127.0.0.1:47821
          ┌───────────────▼──────────────────┐
          │  ② Router Service (daemon)        │
          │  cache → retrieve → rerank → policy│
          └───────┬──────────────────┬───────┘
                  │                  │
      ┌───────────▼──────┐  ┌────────▼─────────┐
      │ ③ State Store    │  │ ④ Index (SQLite) │
      │ session/sticky   │  │ FTS5 + sqlite-vec│
      │ decision log     │  │ capability/chunk │
      └──────────────────┘  └────────▲─────────┘
                                     │
          ┌──────────────────────────┴─────────┐
          │ ① Registry Builder（离线/增量）      │
          │ scan skills → MCP tools/list → cards│
          └────────────────────────────────────┘
```

### 3.2 进程模型

- `skr serve`：常驻，绑 `127.0.0.1` 随机端口，端口+token 写 `~/.skr/daemon.json`
- `skr hook`：hook 调用的薄壳，读 stdin → 请求 daemon（超时 250ms）→ 失败则降级进程内冷跑 → 输出 hook JSON
- `skr index` / `skr route` / `skr doctor` / `skr eval`：一次性命令
- 常驻的理由：Windows 上 Python 进程冷启动 200–400ms，每轮都付不起；daemon 让热路径稳定在 150ms 内

### 3.3 决策流水线

```
prompt ──► normalize ──► cache hit? ──yes──► return
                            │no
                            ▼
            BM25(top40)  +  vector(top40)  ──RRF(k=60)──► top30
                            ▼
                    rerank（可选，降级档：无 → 向量 → BM25）
                            ▼
         policy：分数分档 + 会话状态 + token 预算
                            ▼
              {inject[] | hint[] | drop[]} + 落盘 decision
```

### 3.4 三档策略 + 会话状态机（解决"第二轮不触发"）

这是整个方案的**核心逻辑**，不是可选项。

| 档位 | 阈值（校准前） | 行为 | 成本 |
|---|---|---|---|
| `inject` | ≥ 0.72 | 注入「加载指令 + 正文摘要 200–400 token」 | ~400 token |
| `hint` | 0.55 – 0.72 | 注入一行「可能需要 x，需要时 `skr load x`」 | ~30 token |
| `drop` | < 0.55 | 不注入，只记日志 | 0 |
| `sticky` | 已挂载且话题未漂移 | 不重复注入，仅保留可用标记 | 0 |

会话状态：

```
suggested ──(模型实际 Read 了 SKILL.md)──► loaded ──► active
                                                   │
                              话题漂移 & 再次命中 ─┴─► 重新 inject
                              连续 N 轮未用 ─────────► dormant
```

- 话题漂移判定：当前轮 prompt 向量 与 技能挂载时 prompt 向量 余弦 < 0.35
- `active` 技能每 10 轮输出一次 ≤ 30 token 的持有清单，防"以为还记得"
- 状态落 `session(sid).json`，`sid` 取自 hook payload 的 `session_id`；无 sid 时用 `cwd + pid` 兜底

### 3.5 延迟预算（硬指标）

| 阶段 | M1 16GB | Windows 商务本 | 降级动作 |
|---|---|---|---|
| 缓存命中 | <5ms | <5ms | — |
| query embedding | 10ms | 20ms | BTW 复用上次 |
| 召回 top40 | 15ms | 25ms | 降 top20 |
| rerank 30 条 | 90ms | 180ms | 跳过 rerank |
| 总计 p95 | ≤150ms | ≤300ms | 按序降级 |

超预算就按 `rerank → vector → BM25` 顺序降级，绝不阻塞对话。

---

## 4. 数据模型

```sql
-- 能力卡（技能与 MCP 工具统一）
capability(
  id TEXT PK,            -- skill:<name> | mcp:<server>:<tool>
  kind TEXT,             -- skill | mcp_tool
  name TEXT,
  summary TEXT,          -- 一行摘要（截断 200 字）
  triggers TEXT,         -- JSON 数组，自动生成 + 可手改
  body_digest TEXT,      -- 正文前 1200 token + 所有 ## 标题（强信号）
  load_spec TEXT,        -- JSON: {type: read|mcp, ...}
  source TEXT,           -- claude|codex|agents|alma|mcp
  paths TEXT,            -- JSON 数组，多源合并
  content_hash TEXT,
  tokens INTEGER,
  agents TEXT,           -- JSON: ["claude-code","codex","*"]
  model_invocable INTEGER,-- 0 = disable-model-invocation，禁止自动路由
  priority INTEGER,      -- 多源冲突时的偏好
  mtime INTEGER, enabled INTEGER
)

chunk(id, cap_id, ord, text, tokens)
vec_chunk(rowid→chunk.id, embedding FLOAT[384])   -- sqlite-vec
fts_chunk  -- FTS5，含 name/summary/triggers/body

session(sid, client, cwd, created, last_seen, state_json)
decision(ts, sid, prompt_hash, tier_json, scores_json, latency_ms, used INTEGER)
feedback(decision_id, signal, at)
```

索引体量估算：582 技能 × 平均 3 块 ≈ 1800 块；向量 int8 量化后约 0.8 MB，全文 + FTS 约 3 MB → 全库约 4 MB。低配机器无压力。

---

## 5. 路由算法细节

**索引构建**（`skr index`，增量）
1. 扫描多源 → 解析 frontmatter（`name/description/disable-model-invocation/license/allowed-tools`）
2. 按 `sha1(正文)` 去重，同内容多路径合并，按 source 优先级（claude > agents > codex > alma）定主源
3. 切块：`summary` 一块；`body_digest` 一块；正文按 `##` 标题切，单块上限 800 token
4. 生成 `triggers`：从标题 + 正文高频命令/关键词抽取（无需 LLM）；用户可用 `skr edit <id>` 覆盖
5. embedding：默认 `multilingual-e5-small`（384 维，int8 量化），ONNX CPU；低配档可降到 24M 的 `bge-small-zh-v1.5`
6. MCP：读 `mcp.json` / `~/.claude.json`，逐个 `tools/list`（超时 3s 强杀，结果缓存 1h），每个 tool 一张卡，schema 只留必填字段摘要

**在线路由**
- 输入向量：`prompt + 上 2 轮用户话 + cwd 目录名`（cwd 是强先验：在 `~/code/xxx` 下更容易命中代码技能）
- 融合：RRF（k=60），避免 BM25 与向量尺度不一致
- 重排：cross-encoder（ONNX，base 级）对 `(prompt, chunk.text)` 打分；分数接近时（Δ<0.05）才叫 LLM 裁决
- 阈值：按客户端分别校准（Claude Code 与 Codex 的分布不同），落 `calibration.json`
- 缓存键：`sha1(normalized_prompt + skillset_version)`，TTL 45min，LRU 2000
- 幂等：同 sid 相邻两轮 prompt 相似度 >0.9 直接复用上轮决策

**反馈闭环**
- `PostToolUse` hook 看到 `Read` 的目标路径命中某技能 → `feedback(used=1)`
- 每技能维护 EMA 先验（0.9 衰减），乘到最终分数上；上限 ±15%，防止自我强化跑偏
- 用户说"不是这个" → `skr nope <id>` 直接打负分

### 5.5 轻量化设计（硬约束：低配机器也要跑得动）

**足迹预算**（写进 CI，超了就 fail）：

| 指标 | 目标 | 上限 |
|---|---|---|
| 安装体积（不含模型） | ≤ 40 MB | 60 MB |
| 模型文件 | 0 / 30 MB / 100 MB（按档） | 120 MB |
| 索引库 | ≤ 8 MB | 20 MB |
| 常驻内存 RSS（空闲） | ≤ 60 MB | 90 MB |
| 常驻内存 RSS（推理峰值） | ≤ 180 MB | 260 MB |

> 实测修正（2026-12-24）：`standard` 档加载 multilingual-e5-small int8 后，实测峰值 RSS ≈ 600 MB（权重 118 MB，onnxruntime 首次推理分配大）。因此自动降级阈值已从 8 GB 提高到 12 GB：<12 GB 一律走 `lean`（约 40 MB）。备选小模型 bge-small-zh-v1.5 实测仅 116 MB，但英文技能召回明显变差，只作为可选。
| 冷路径（无 daemon，纯 BM25） | < 120 ms | 250 ms |

**关键做法**

- **不引入 torch**（省 800 MB+），只用 `onnxruntime` + `tokenizers`，两个 wheel 合计约 20 MB
- 模型 **int8 动态量化**，存 `~/.skr/models/`
- **懒加载 + 空闲卸载**：daemon 空闲 10 分钟释放模型；下次首轮多付 300 ms，之后恢复热路径
- 推理线程锁 2 线程（低配 CPU 不被占满）；`OMP_NUM_THREADS=2`
- 向量存 **int8**（384 维 × 1 字节 ≈ 0.4 KB/块），2000 块 ≈ 0.8 MB；精度损失对 Top-30 召回可忽略
- 索引分块上限：每技能最多 4 块，全库封顶 4000 块（超了按技能优先级截断）

**三档，安装时按内存自动选，可手动改**

| 档 | 触发条件 | 组成 | 磁盘 | 峰值 RSS |
|---|---|---|---|---|
| `lean` | 内存 < 12 GB | 纯 BM25 + triggers 关键词（无模型） | ~5 MB | ~40 MB |
| `standard`（默认） | 12–24 GB | BM25 + e5-small int8 向量 | ~50 MB + 130 MB 模型 | ~600 MB |
| `strong` | > 24 GB 或用户强制 | 上面 + 可选 LLM 重排 | 同上 | ~600 MB |

`lean` 档不是残废档：BM25 + triggers + cwd 先验在 582 技能的池子里实际能打到不错的效果，先保证"能用"，再谈"准"。

### 5.6 增量索引与自动发现（回答"以后新增技能能自动加上吗"）

**答：能，四条路径兜住，全部无人工干预。**

1. **轮询变更（兜底，零依赖）** — daemon 后台线程每 60 s 对全部源目录做一次 `stat`（只读 mtime+size，612 个文件约 30 ms），有变更才解析。不用 `watchdog`，避免多一个依赖 + Windows 事件 API 差异。
2. **首轮快检（保证新鲜）** — `SessionStart` hook 触发 `skr index --quick`：只做 stat diff，预算 50 ms，超预算直接放弃（后台线程会补上）。
3. **命中回填（懒索引）** — 路由时若 prompt 里出现未收录的技能名，或某目录从未索引过 → 立即对该目录做增量扫描，再重跑本次召回。
4. **配置热感知** — `mcp.json` / `~/.claude.json` 的 mtime 变化 → 清空该源缓存并重探测 `tools/list`（不等到 1h TTL）。

**一致性**

- 索引带 `generation` 号，写新数据先入临时表再 swap，路由只读已提交 generation → 永远不会读到半成品
- 删除/改名：检测到消失的路径 → `enabled=0` 保留统计，不物理删（避免用户改回名字后历史丢失）
- `skr index` 幂等：重复跑不重算 embedding（按 `content_hash` 命中缓存）
- 支持 drop-in：`~/.skr/skills/` 放任何 `*/SKILL.md` 即被收录，多源冲突按 priority 定

**验收**：新建一个 `~/.claude/skills/foo-bar/SKILL.md`，不重启 daemon，60 s 内 `skr route "用 foo-bar 那套方法"` 必须能召回；`skr stats` 能看到 `generation` 增长。



### 6.1 兼容性矩阵

| 能力 | macOS | Windows | 实现方式 |
|---|---|---|---|
| 索引 / 向量 | ✅ | ✅ | sqlite-vec 有 `macos_arm64` + `win_amd64` wheel；ONNX Runtime CPU 双平台 |
| 加速 | MLX（可选） | DirectML（可选） | 非必需，只作为"有就快"的路径 |
| 注入 | `.sh` hook | `.cmd` hook | Claude Code 在 win32/msys 下走 cmd，本机已有先例 |
| 常驻服务 | Unix socket 或 127.0.0.1 | 127.0.0.1 + port file | 统一用 TCP，避免命名管道差异 |
| 路径 | `~/.claude/skills` | `%USERPROFILE%\.claude\skills` | 统一 `Path.home()` + 环境变量覆盖 |
| 配置 | `~/.skr/config.toml` | 同（`Path.home()`） | 不依赖 XDG |
| 安装 | `install.sh` | `install.ps1`（无 admin） | uv 用户级安装 + 离线 wheelhouse |
| 开机自启 | launchd | 任务计划程序（用户级） | 均可选，缺省靠首次调用拉起 |

### 6.2 公司 Windows 机器的额外约束与对策

- **无管理员权限** → 全程用户目录；不写 HKLM、不装服务、不依赖 WSL/Docker
- **pip 源可能被墙** → 提供 `wheelhouse/` 离线包；`install.ps1 -Offline` 直接本地安装
- **Python 不一定有** → 检测失败时用 python-embed 便携包（约 15MB）放进 `~/.skr/runtime`
- **Windows 无 Git Bash 时 hook 会失败** — 官方文档专门有 *Failed hooks on Windows without Git Bash* 一节；对策：hook 一律用 `.cmd` 入口（`cmd /c` 语义），不用 bash 语法，`skr doctor` 检查 shell 环境并告警
- **注入输出上限 10,000 字符** — Claude Code 对 `additionalContext` / 纯 stdout 单串封顶 1 万字符，我们的 400 token 预算远低于此，但要在 policy 层硬截断防超
- **路径含空格/中文** → 所有 hook 命令走引号包裹 + `%~dp0` 相对定位，禁用裸 `python skr.py`
- **杀软误报** → 不打包 exe 主入口（PyInstaller 产物易被误杀），用 python + 脚本入口；M4 再评估签名

### 6.3 平台抽象层（代码层面）

```python
# src/skr/platform.py
def skills_roots() -> list[Path]      # 按 OS 返回候选目录，环境变量可覆盖
def hook_entry() -> Path              # .sh / .cmd
def daemon_endpoint() -> str          # 统一 tcp://127.0.0.1
def install_hook(client: str) -> None # 各客户端配置文件写入（追加不覆盖）
def spawn_detached(cmd) -> Popen      # win: CREATE_NEW_PROCESS_GROUP
```
所有平台分支只允许出现在这一个模块里，其他模块禁止出现 `sys.platform` 判断。

---

## 7. 配置

```toml
[core]
db = "~/.skr/index.db"
port = 47821
log_level = "info"

[sources]
skills = ["~/.claude/skills", "~/.agents/skills", "~/.codex", "~/.config/alma/skills"]
mcp_configs = ["~/.config/alma/mcp.json", "~/.claude.json"]

[footprint]
tier = "auto"            # auto | lean | standard | strong （auto 按物理内存判定）
unload_after_min = 10    # 空闲卸载模型，省内存
threads = 2              # ONNX 推理线程，低配机器别开满
max_chunks = 4000        # 全库分块上限

[route]
embed_model = "multilingual-e5-small"   # 低配档自动切 bge-small-zh-v1.5
rerank = "auto"                          # auto | off | cross-encoder | llm
llm_endpoint = ""                        # 留空 = 纯本地；填 OpenAI 兼容地址即可
llm_model = ""
inject_threshold = 0.72
hint_threshold = 0.55
max_inject_skills = 2
max_inject_tokens = 400
drift_threshold = 0.35
cache_ttl_min = 45

[clients.claude-code]
enabled = true
tier_bias = 0.0        # 分客户端阈值偏置

[clients.codex]
enabled = true
mode = "wrapper"       # wrapper | mcp

[privacy]
redact_patterns = ["sk-", "ghp_", "password", "token"]
store_prompts = false  # 只存 hash，不存原文
```

模型三模式（对齐你的需求）：`local`（默认，零 key 全离线）/ `inherit`（跟随客户端当前模型）/ `custom`（任意 OpenAI 兼容端点）。

---

## 8. 目录结构

```
sidecar/
├─ PLAN.md
├─ pyproject.toml
├─ install.sh
├─ install.ps1
├─ wheelhouse/            # 离线依赖（Windows 用）
├─ src/skr/
│  ├─ platform.py         # 唯一的平台分支点
│  ├─ config.py
│  ├─ cli.py              # index|route|serve|hook|load|doctor|eval|nope|stats
│  ├─ registry/ scan_skills.py scan_mcp.py cards.py build.py
│  ├─ route/ retrieve.py rerank.py policy.py session.py cache.py
│  ├─ server/ daemon.py http.py
│  ├─ adapters/ claude.py codex.py alma.py mcp_server.py generic.py
│  ├─ eval/ mine.py metrics.py
│  └─ hooks/ claude.sh claude.cmd
├─ tests/
└─ data/                  # index.db 等，gitignore
```

---

## 9. 里程碑与验收

| 里程碑 | 内容 | 验收标准（可执行） | 估时 |
|---|---|---|---|
| **M0** | registry + BM25 + `skr route`（= `lean` 档全链路） | 索引 582 技能无重复；跑 20 条真实 query，Top3 召回人工判断 ≥70% 正确；**新增技能 60 s 内自动可召回**；安装体积 ≤ 10 MB、RSS ≤ 50 MB | 0.5 天 |
| **M1** | 向量 + rerank + Claude Code hook（`standard` 档） | `UserPromptSubmit` 生效；p95 ≤150ms(mac)/300ms(win)；连续 20 轮对话无技能丢失也无重复刷屏；RSS 峰值 ≤ 180 MB | 1.5 天 |
| **M2** | MCP 采集 + 会话状态机 + 缓存 + Windows 安装脚本 | Windows 上同等跑通全链路；`install.ps1` 无 admin 成功；决策缓存命中率 >40%；索引 generation 换表无读到半成品 | 1.5 天 |
| **M3** | 评测集自动挖掘 + 反馈闭环 + Codex/opencode wrapper | golden 集 ≥120 条；Hit@1 ≥60%、Hit@3 ≥80%；EMA 反馈生效 | 1.5 天 |
| **M4** | MCP 代理模式（工具收纳）+ 统计页 + 文档 | 18 个 MCP server 收敛为 3 个元工具；`skr stats` 出图 | 2 天 |

每个里程碑结束都留一个可回滚的 tag，且 `skr doctor` 能自检（索引版本、hook 安装状态、daemon 健康、模型可用性）。

---

## 10. 评测方案

**自动构建 golden 集**（这是你自己数据的最好用法）：
- 来源：Claude Code 会话 `~/.claude/projects/**/*.jsonl`、Codex `~/.codex/sessions`、Alma `~/.config/alma/chats`
- 抽取规则：一条 user 消息之后 N 轮内出现 `Read <某个 SKILL.md 路径>` → `(prompt → skill_id)` 样本
- 去噪：排除 `disable-model-invocation` 技能；排除 30 分钟内重复 prompt
- 目标：≥120 条覆盖 ≥40 个技能，人工抽检 20 条确认

**指标**：Hit@1 / Hit@3 / MRR / 误注入率（inject 了但最终没用）/ 平均注入 token / p95 延迟 / 缓存命中率。

**基线对比**：纯 BM25、纯向量、BM25+向量+RRF、加 rerank 四组，用数据决定 rerank 值不值得要。

---

## 11. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 误注入污染上下文 | 模型被带偏，比不注入更糟 | 三档 + 阈值偏高 + `max_inject_skills=2` + 反馈负分 |
| 相似技能分不开（同名不同实现） | 路由错 | 索引正文不索引描述；rerank 用完整 chunk |
| Windows 上 hook 不触发 | 全盘失效 | `skr doctor` 自检；hook 内记录写入延迟；保留 MCP/CLI 兜底 |
| 公司机器无 Python | 装不上 | python-embed 便携运行时 |
| 杀软误报 | 入口被杀 | 不用 PyInstaller 主入口；文档说明 |
| 每轮额外延迟 | 用户感知卡顿 | 缓存 + 降级阶梯 + 幂等复用 |
| 索引陈旧（新装技能） | 召不到 | `SessionStart` hook 触发增量 `skr index --quick`（比对 mtime，<200ms） |
| 隐私（prompt 入库） | 数据外泄 | 默认只存 hash，不存原文；可选全本地 |

---

## 12. 已确认决策（2026-12-23）

1. **embedding**：`multilingual-e5-small`（384 维，int8）为默认；低配机器自动降 `bge-small-zh-v1.5`（24M）。M3 用评测集复测后再定是否升级 `bge-m3`。
2. **rerank**：默认 `auto`，超预算自动跳过。
3. **首个接入客户端**：Claude Code（hook 基建现成），Codex wrapper 放 M3。
4. **硬约束（用户新增）**：低内存机器必须能带动、性能过关、体积尽量小 → 见 §5.5 三档足迹设计，写进 CI 门禁。
5. **自动发现（用户新增）**：已安装之外的新增技能/新 MCP 必须自动纳入 → 见 §5.6 四条路径。

**遗留待定**（M0 跑完用数据决定，不阻塞开发）：
- 阈值 0.72 / 0.55 需按客户端校准，先用默认跑通
- `lean` 档纯 BM25 的召回够不够，用 M0 的 20 条 query 实测

---

## 附：不做成 MCP-first 的理由（留档）

MCP 工具的调用权在模型手里 —— 模型必须"先想起来"调 `skill_route`。而本工具要解决的恰恰是"模型想不起来"。hook 是服务端强推，模型无权跳过，这是确定性注入的唯一位置。MCP 通道保留，用于：无 hook 的客户端、以及把几十个 MCP 工具收敛为元工具（M4）。

---

## 13. 实现状态（2026-12-24）

v0.1.0 已在本机跑通（macOS M1 / 16 GB）：

- **M0** lean 档：零依赖 BM25 + 触发词 + 会话状态 → 索引 5.6 MB / RSS 33.6 MB ✅
- **M1** 向量 + Claude Code `UserPromptSubmit` hook：e5-small int8 384 维；hook 热路径 90 ms；daemon p50 12 ms / p95 14 ms ✅
- **M2** MCP 采集：22 个 server → 988 个工具，`tools/list` 3 s 超时并行探测，1 h 缓存；会话状态机 + 决策缓存；Windows 脚本已写（未在 Windows 实测，⚠️ 需在 Windows 机器上跑 `install.ps1` 验收） ✅/⚠️
- **M3** 评测：`skr eval mine/run`，本机真实命中样本不足 → 合成 269 条基线（Hit@1 85.5%）；Codex wrapper 已写（`skr install codex`） ✅/⚠️
- **M4** `skr stats` + README；MCP 代理模式（meta-tool 收敛）**未做**，留作 v0.2

实测偏差与决策：

- `standard` 档峰值 RSS 实测 ≈ 590 MB（不是设计预估的 180 MB）→ 自动降级阈值提到 12 GB，<12 GB 走 lean
- 索引体积 13.8 MB（含 2836 条 × 384 维向量）略超 8 MB 目标，低于 20 MB 上限
- `drift` 判定改成"连续 3 轮检索不到才休眠"，避免短追问被误判为换话题
