# sidecar

**skr — Skill Router Sidecar**：本地能力路由服务，**每一轮对话**自动判断该用哪些 Skill / MCP 工具，跨 agent、跨平台（macOS / Windows / Linux）。

> 默认不调用任何模型、不联网：`lean` 档只依赖 Python 标准库；索引体积随本机 Skill 全文数量变化。
> 已用 Claude Code 2.1.318 实测：`UserPromptSubmit` hook 注入的 `[skr]` 上下文能被模型看到。

- 计划与设计依据：[PLAN.md](./PLAN.md)
- 版本：0.1.0（`uv build` 产出单文件 wheel，约 41KB，零依赖）

```
           Claude Code hook ─┐
           OpenBitFun hook  ─┼─►  skr daemon (127.0.0.1)  ─►  SQLite (FTS5 + 向量)
           Codex hooks      ─┼─┘        │
           CLI / 其他 agent  ─┘         │
                                       └─► inject / hint / drop 三档决策
```

## 它解决什么

- 技能越装越多，模型想不起来用哪个；系统提示里那一次性的技能列表，聊几轮就"失忆"了
- **每轮都被 hook 强推一次**（不是靠模型自觉调用工具）
- 建议技能进入 pending，真实读取或显式加载后进入 active，同任务短跟进复用任务锚点
- 新增技能 / 新增 MCP server **自动发现**（60s 轮询 + 首轮快检 + 命中回填）
- 默认零依赖、零模型、离线：`lean` 档就是纯标准库

## 验收实测（Windows，2026-12-25）

| 项 | 结果 |
|---|---|
| 索引 | 233 个本机 Skill，3257 全文块，0 向量 |
| 索引体积 | `lean` 19.89 MB（本机生产库） |
| 全量重建 | 233 项能力约 27.2 s；无模型、不索引 MCP |
| hook 热路径 | 17 条实机 wrapper 路由中位 74.0 ms |
| 内存与 CPU | 采样 RSS 56.73 MB，系统内存 77.4%，1 秒空闲 CPU 0.0% |
| 两轮连续会话 | 普通 Three.js 原型提示 `ui-ux-pro-max`，不注入 `100x`；可保留原型提示 `100x`，模拟 Read 后日出修改保持 `100x` active；独立会话不继承 |
| 标注回归 | 42 项单元检查通过；44 条标注 strict 通过（无留出集准确率结论） |
| 安装包 | wheel 41 KB（纯 Python、零依赖；`uv build` 生成） |
| 自动发现 | 新增/删除 SKILL.md 下一轮 `build()` 即生效（generation+1） |
| 用户级 Hook | OpenBitFun 由 `skr install openbitfun` 写入用户级 hooks.json；Codex 由 `skr install codex` 写入并受信任，项目级 Hook 关闭 |

## 安装

### macOS / Linux

```sh
cd sidecar
sh install.sh              # 初始化 + 建索引 + 启动 daemon + 安装 Claude Code hook
sh install.sh --vector     # 追加：向量档（下载 ~130MB 模型，需 numpy/onnxruntime/tokenizers）
```

### Windows（PowerShell，无需管理员）

```powershell
cd sidecar
powershell -ExecutionPolicy Bypass -File install.ps1
powershell -ExecutionPolicy Bypass -File install.ps1 -Vector
```

Windows 注意事项：

- hook 走 `%USERPROFILE%\.skr\bin\skr-hook-claude.cmd`，不依赖 Git Bash
- 所有路径都带引号（兼容空格/中文用户名）
- 无管理员权限：只写用户目录
- 公司机器装不了依赖时，`lean` 档只用标准库也能跑

## 每天怎么用

装完就不用管了。Claude Code 里每发一条消息，skr 会：

1. 收到 `UserPromptSubmit` hook
2. 检索 → 重排 → 决策
3. 在上下文里注入一小段（≤400 token）：

```
[skr] 这轮可能用得上以下技能（按需读取，用不上就忽略）：
- `xlsx` — 加载: Read /Users/me/.claude/skills/xlsx/SKILL.md
[skr] 还可能用到: pdf（需要时调 `skr load <id>`）
```

没有匹配就不注入（零开销）。

## 全文检索与路由验证

`SKILL.md` 的完整 frontmatter 和正文均保存为 SQLite 分块。范围块使用完整名称、description 和适用章节，正文按标题和段落完整分块。`scope_contract` 保存带正文行号的正向范围、排除条款、运行依赖和必要条件。索引版本变化会刷新旧分块，保留会话和反馈。

BM25 对范围块最高分与正文块最高分按 0.7 / 0.3 加权，同一技能的重复段落取最高分。候选还需通过范围词重叠检查。输出分数属于启发式评分，尚未经概率校准。RRF 仅作为诊断信号。

范围条件从全文的适用声明、转换任务两端和入口意图提取。平台条件、源格式、目标格式和动作分别检查。仅文档明确列出的离线输入可替代在线平台定位，cookie、登录和 Python 等运行依赖只保存证据。旧 `route.scope_requirements` 已停止参与评分。

中文和英文通过同一小型概念词表扩展 BM25。单一交付物的跨语言命中还要求制作动作和另一项交付证据，抽取结果带原文证据。脚本改写意图要求改写、修复等动作与脚本或断言对象同现；仅出现“后置断言失败”等症状不构成命中。保留价值原型类技能需命中“值得保留/可保留/新原型”或显式技能名；普通原型请求和技能名路由讨论不进入。概念命中分数与 BM25 共同参与排序，通过范围检查后才可提示。规则覆盖常见结构，复杂 Markdown、隐含语义和否定仍有启发式边界。

短跟进使用同会话、同工作区的原文任务锚点。建议提示进入 pending，收到 Read 或 Codex Bash 读取反馈后进入 active，后续按 sticky 延续。`/skill` 或 `$skill` 的显式命令限制本轮入口，技能名按边界精确匹配。路由只提供建议，实际技能读取和工具执行由宿主完成。

用户级 OpenBitFun Hooks 使用 `%APPDATA%/openbitfun/config/hooks.json`，由 `skr install openbitfun` 写入并备份原文件。三个事件分别调用 `skr-hook-openbitfun.cmd user-prompt`、`session-start`、`post-tool`，会话 `client=openbitfun`；安装会替换旧的 `skr-hook-claude` 接入并保留其他 Hook。`PostToolUse` 无 matcher，覆盖 OpenBitFun 的 `Read` 与 `ExecCommand` 读取反馈。

Codex 用户级 Hooks 使用 `~/.codex/hooks.json`，由 `skr install codex` 追加在既有 Hook 之后，并生成 `~/.skr/bin/skr-hook-codex.cmd`。安装时按 Codex 的声明哈希算法把新增 Hook 的 `sha256:` 信任值写入 `~/.codex/config.toml` 的 `[hooks.state.'...']`；修改前备份两个文件。Codex 的 `PostToolUse` 把 Shell 工具名归一为 `Bash`，适配器识别 `Get-Content`、`cat`、`type` 等读取命令中的 `SKILL.md` 路径并触发 `mark_loaded`，`Get-ChildItem`、`Test-Path` 和写入命令不计入。`skr-codex` 命令行 wrapper 仍可用于非 Hook 场景。

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
PYTHONPATH=src python tests/evaluate_routing.py --reindex --check --output tests/routing-after.json
PYTHONPATH=src python tests/evaluate_routing.py --strict --output tests/routing-after.json
PYTHONPATH=src python tests/verify_runtime.py
```

`--check` 检查明确标注的禁选技能及录制转换正例。`--strict` 对每条带 acceptable 的样本要求至少一个可接受技能出现在 inject 或 hint。acceptable 表示可选集合。所有正例也有通过断言，防止以全部拒绝通过检查。

### 可选精排（ColBERT，默认关闭）

`answerai-colbert-small-v1`（int8 34MB）可以接在检索末端做 MaxSim 重排。机制已验证可用，但**在当前评测集上没有测出收益**，所以默认 `off`：

```sh
skr models install answerai-colbert-small-v1   # 34MB，hf-mirror 兜底
# ~/.skr/config.toml -> [route] rerank = "colbert"
```

- **只在模糊轮触发**：top1/top2 分差 ≥ `rerank_margin`（0.02）就跳过；top1 低于 `hint_threshold` 的"没命中"轮次也直接跳过。
- **只重排并列组**：带宽内候选按 ColBERT 定序，分数只差 1e-4 一个名次，注入/提示阈值不受影响。
- **不重建索引**：文档向量按能力懒加载并缓存（LRU 4000），无需 `skr index --embed`。
- **lean 档不加载**：保持零标准库依赖。

实测（本机 M1/16GB，269 条合成 golden，328 技能，gen 13 索引）：

| | hit@1 | hit@3 | mrr | p50 |
|---|---|---|---|---|
| `rerank = "off"` | 0.818 | 0.844 | 0.835 | 59.5ms |
| `rerank = "colbert"` | 0.818 | 0.844 | 0.835 | 76.7ms |

精排触发的轮次热态约 75ms、首次约 590ms（含模型加载与正文编码）。指标一动没动，说明现有启发式（范围契约 + 概念门控）在这批合成查询上已经选对了 top1，ColBERT 的不同意见反而没有更好；合成样本由技能描述生成、只有 25 条中文，不代表真实分布。等你积累了真实 golden（`skr eval mine`）再开，用 `rerank_margin` / 阈值实测决定去留。

评测样本区分真实用户请求与分析探针，共用已安装技能语料，尚无留出集准确率结论。`sunrise-context` 是静态拼接消融。`verify_runtime.py` 通过已安装 wrapper 连续发送两轮事件和模拟 Read 反馈，检查真实 daemon 的会话、sticky、隔离和资源，写入独立测试会话。回放覆盖事件链路，技能执行和业务 MCP 调用需另行实测。

## 命令

| 命令 | 作用 |
|---|---|
| `skr index [--force] [--embed] [--no-mcp]` | 建/更新索引 |
| `skr refresh [--json] [--no-mcp] [--allow-mcp-drop]` | 强制重建索引，核对 generation 与完整性；MCP 掉零时自动恢复旧索引 |
| `skr library [build\|export\|stats] [--only changed\|all] [--json]` | 编译/导出技能与 MCP 规则卡 |
| `skr route "你好"` | 看一条 prompt 会命中什么（调试用） |
| `skr ensure` / `skr stop` | 启动 / 停止 daemon |
| `skr status` / `skr doctor` | 状态 / 自检（status 显示 MCP 缓存回退；doctor --fix 迁移旧 `route.llm_*` 配置键） |
| `skr install claude` / `skr uninstall claude` | 装卸 Claude Code hook（会先备份 settings.json） |
| `skr install openbitfun` / `skr uninstall openbitfun` | 装卸 OpenBitFun 用户级 hooks（备份 hooks.json，替换旧 skr-hook-claude 接入） |
| `skr install codex` / `skr uninstall codex` | 安装 Codex hooks + trust，并生成 `~/.skr/bin/skr-codex` wrapper |
| `skr load <id>` / `skr nope <id>` | 给路由打分（正/负反馈） |
| `skr stats` | 索引与使用统计 |
| `skr models list` / `skr models install` | 可选模型（向量 / ColBERT 精排） |
| `skr setup-vector` | 建 `~/.skr/venv` 装向量依赖 |
| `skr eval mine` / `skr eval run` | 从历史对话挖评测集 / 跑评测 |

没有安装 `skr` 到 PATH 时，用 `./bin/skr`（macOS/Linux）或 `bin\skr.cmd`（Windows）。

技能库更新后固定执行 `skr refresh`。它先备份当前索引，再强制重建并核对 generation 增长、数据库完整性和非空能力集；MCP 工具从有到零时按异常处理并恢复旧索引，确需清空时加 `--allow-mcp-drop`。校验失败会自动恢复备份，恢复失败时保留 `index.db.refresh-bak` 并返回非零。空语料环境可显式加 `--allow-empty`。

## 三档足迹（低配机器友好）

| 档 | 自动条件 | 组成 | 磁盘 | 峰值 RSS（实测） |
|---|---|---|---|---|
| `lean` | 内存 < 12GB | 纯 BM25 + 关键词（无模型） | ~18MB（本机 226 Skill 全文） | ~54MB |
| `standard` | 12–24GB（本机 16GB 默认） | + e5-small int8 向量（384维） | ~50MB + 130MB 模型 | ~600MB |
| `strong` | > 24GB 且手动 | 上面 + 可选 LLM 重排 | 同上 | ~600MB |

`~/.skr/config.toml` 里 `footprint.tier` 可强制指定。模型空闲 10 分钟自动卸载。

## 配置（`~/.skr/config.toml`）

```toml
[footprint]
tier = "auto"          # auto | lean | standard | strong

[route]
inject_threshold = 0.72
hint_threshold = 0.55
max_inject_skills = 2
max_inject_tokens = 400
drift_threshold = 0.35
rerank = "auto"        # auto(装了 ColBERT 就用) | off | colbert | llm
rerank_margin = 0.02   # top1/top2 分差小于此值才精排
rerank_topk = 10
llm_endpoint = ""      # 任何 OpenAI 兼容端点（可选）
llm_model = ""

[sources]
mcp_enabled = true
mcp_timeout_s = 3

[daemon]
poll_seconds = 30
idle_unload_min = 10
```

## 自动发现（新增技能/MCP 不用手动操作）

1. daemon 每 30s 对源目录做内容 hash，有变化才增量编译
2. `SessionStart` hook 触发一次快检
3. 路由 miss 时对可疑目录回填
4. `mcp.json` / `~/.claude.json` mtime 变化 → 清缓存重探测 `tools/list`
5. 卡片同步写入 `~/.skr/library/`（只读视图，可删可重建）

支持 drop-in：往 `~/.skr/skills/<name>/SKILL.md` 丢一个技能就会被收录（优先级最高）。

## 目录

```
~/.skr/
├─ config.toml
├─ index.db          # 索引（capability / chunk / fts / vector / session / decision）
├─ daemon.json       # pid + port + token
├─ bin/              # hook wrapper 脚本
├─ models/           # 可选向量模型
└─ venv/             # 可选向量依赖环境
```

## 自检 / 排错

```sh
skr doctor        # 一眼看全：python、tier、索引、daemon、hook
skr stats --json  # 索引统计
tail -n 50 ~/.skr/daemon.log   # 如果手动被重定向
```

常见问题：

- **hook 没生效** → `skr doctor`，确认 `hook_events` 非空；再 `skr ensure`
- **Windows hook 报错** → 确认用的是 `.cmd` wrapper，没有依赖 Git Bash
- **索引没更新** → `skr refresh`（失败自动恢复旧索引）
- **向量没生效** → `skr setup-vector` → `skr stop && skr ensure` → `skr models install` → `skr index --force --embed`

## 开发

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m skr route "帮我做个 ppt"
```

项目结构：

```
src/skr/
  paths.py      # 唯一的平台分支点（OS 差异全在这里）
  config.py     # 配置 + 内存档位判定
  textutil.py   # frontmatter / CJK bigram 分词 / 切块
  db.py         # SQLite schema
  scan.py       # 技能扫描 + MCP stdio 探测
  indexer.py    # 增量索引（fingerprint + generation）
  embed.py      # 可选 ONNX embedding
  retrieve.py   # BM25 + 向量 + RRF
  scope.py      # 全文范围契约提取与检查
  policy.py     # 三档决策 + 会话状态机
  session.py / router.py / daemon.py / hook.py / adapters.py / cli.py / eval.py
```
