# sidecar 开发 To-do（v0.2「图书馆」路线，2026-12-27）

依据：`docs/library-design.md` v3.3。目标三条（最高判据）：
**G1** 装上后自动把本机所有 skill + MCP 整理清洗成图书馆 → **G2** 之后每次对话自动触发相应的 skill / MCP → **G3** 提高开发效率与准确度。

图例：`[ ]` 待做 · `[x]` 完成（T0.3/T0.4/T1.1–T1.5 已于 2026-12-27 在 `feat/library-foundation` 落地） · 括号里是粗估工作量与依赖。

2026-12-27 第二轮拍板（用户）：① dispatcher 允许进 hint 档（不 inject）；② 616 个被禁用的 MCP 工具暂不处理；③ 放宽 G1 范围门（软门规则见 `docs/library-design.md` §2「第一刀实测修正」）。

---

## M0 地基：可信测量 + 数据模型（必须先做）

- [x] **T0.1 golden v2**（0.5d）清退 40 条 `competition-*`（标 `parent-gated`）；`skr eval mine` 挖真实 `Read SKILL.md` 轨迹；手写 ≥40 条自然中文口语；20 条对抗集（兄弟对 `ida/ghidra/radare2`、别名对 `tdd/do-it-tdd/test-driven-development`、跨前缀同能力对 `chrome-mcp-browser/browser-automation/computer-use`、父门控对 `ctf-sandbox-orchestrator/competition-*`）。验收：≥120 条、≥40 技能、40% 留出、中文 ≥40 条、每条的来源与标注者记录在案。（2026-12-27 完成：201 条 / 94 技能 / holdout 80 = 39.8% / zh 107 / 对抗 20；真实轨迹 mine 0 条，见 `tests/golden_v2_report.md`）
- [x] **T0.2 延迟归因**（0.5d）每档 n≥200 的 p50/p95/p99，拆冷/热、向量/rerank/编译；查 `decision` 表为何只有 82 行、daemon `request_timeout_ms=250` 截断影响。验收：归因表入 `tests/` 报表；p95 ≤150ms 的差距有结论。（2026-12-27 完成：`tests/latency_report.py`；`request_timeout_ms` 无代码读取=死旋钮，hook 硬编码 800ms；三档 n 均 <200 标「样本不足」）
- [x] **T0.3 schema 迁移**（0.5d，依赖 T0.1）`capability` 新增 `aliases, role, parent, facets, utterances_zh/en, card_text, card_source, card_hash, prompt_version, verified`；新表 `fts_card`、`shelf`、`shelf_member`、`compile_log`；`index_version` 升版；`ALTER TABLE` 幂等。验收：旧库原地迁移成功；迁移耗时可测（<60s，低配机）。
- [x] **T0.4 角色字段**（0.5d）`role ∈ direct | parent-gated | subcommand-of:X | always-on | dispatcher`、`parent`、`aliases`。来源：frontmatter、正文 `Other skills:`、名字规范化、`scope.py` 名字边界。规则：先别名归一（`tdd` 三兄弟合并），`do-it-tdd` 只有 `$do-it:tdd` 式调用才算子命令；`competition-*` → parent-gated；`principle-*` → always-on；`100x-*` → subcommand-of:100x；`reverse-engineering` / `ctf-sandbox` / `ctf-sandbox-orchestrator` → dispatcher。验收：40 个 `competition-*` 全部 parent-gated；单测覆盖每条规则；`dispatcher` 不进互斥候选。
- [x] **T0.5 基线三行**（0.25d，依赖 T0.1）朴素词重叠 / 现管线 / 关闸 三条基线固定进报表，后续任何机制必须跑赢 max(三者)。（2026-12-27 完成：`tests/baseline_v2.py`；基线 0.378 / 0.627 / 旧管线 0.493 → 放宽后 0.632）

**M0 出口**：`skr eval run` 能输出按 {家族 × 语言 × 档位} 的指标表 + p50/p95/p99 归因表。

---

## M1 图书馆 v1：规则档编译（skill + MCP 全量入馆）

- [x] **T1.1 编译器骨架**（0.5d，依赖 T0.3）`skr/library/compiler.py`：`compile_source(source) -> Card`，两种 source：`skill_md`、`mcp_tool`；`card_hash` 幂等；入口 `skr library build [--only changed|all]`。
- [x] **T1.2 skill 规则卡**（0.5d，依赖 T1.1）frontmatter/标题/When to use/`Other skills:` → `capability`（description 原文，中文缺省标 `pending_llm`）、`facets`（action/object/tool 词表映射）、`negative`（仅原文排除句）。验收：328 个 skill 全部有卡；抽 20 张与源文逐字段可追溯。
- [x] **T1.3 MCP 工具卡**（0.5d，依赖 T1.1）`name`（`server:tool`）、description → `capability`、`server`、`params_required[]`、facets 映射；`role=mcp-tool`；大 server 护栏（`jshook-full` 381 / `claude-flow` 257 / `jshook` 174 → 只出 server 级摘要 + 工具卡）。验收：988 个 MCP 工具全部有卡；单 server >50 时注入只给 server + ≤3 工具名。
- [x] **T1.4 自动发现 + 增量**（0.5d）`SKILL.md` 文件 hash 变化 / 新文件 / 删除；`mcp_cache` 指纹变化 → 增量编译，只重编变化项。验收：新增 1 个 skill 30s 内入馆；删掉后候选里消失；不触发全量重建。
- [x] **T1.5 磁盘视图导出**（0.25d）`~/.skr/library/<shelf|inbox>/<name>/CARD.md` + `CATALOG.md`；只读视图，可删可重建，路由不读它。
- [x] **T1.6 测试 + 验收**（0.25d）索引膨胀 ≤20%；`lean` 档仍零依赖（纯标准库）；p95 不上升。（2026-12-27 完成：`tests/latency_bench.py` + `tests/latency_report.md`；n=603/档，p95 32.3 ms（预算 150 ms），`fts_card` 占全库 4.9%，lean 导入无 numpy/onnxruntime/tokenizers）

**M1 出口**：`skr library build` 一条命令把 328 skill + 988 MCP 全量编译成卡片并落库落盘。

---

## M2 匹配 v1：自动触发（最小切片的核心）

- [x] **T2.1 `fts_card` 接入 BM25**（0.5d，依赖 T0.3/T1.6）`retrieve.search` 的 BM25 改打 `card_text`（capability + utterances + name/aliases）。**实测修正**：卡片单独 hit@1 0.557 < 正文块 0.627，两者取 max 置信度 0.637 → 改为并存叠加（`s1 = max(conf_card, conf_chunk)`），不替换正文块；golden v2 hit@1 0.493 → 0.632。
- [x] **T2.2 S3 精确命中**（0.25d）名字/别名/触发词词边界命中 → 0.90；同分时字面命中 name 者优先于只命中 alias 者（`tdd` 别名组），嵌套别名不重复计 exact。验收：对抗别名对 5/6。
- [x] **T2.3 硬门 G1/G2**（0.5d，依赖 T0.4）G1 negative 继续当否决门；`missing_required_scope` 在「缺失项全是泛化 intent（≥3 技能共用）」且 `s1 ≥ hint_threshold` 时软放行（relaxed），domain/source/target 与稀有 intent 仍硬拦；G2：`parent-gated` 只有父技能 active 才可注入，`subcommand` 只在显式调用时压过父，`dispatcher` 只进 hint 不 inject（用户 2026-12-27 拍板），`always-on` 只提醒。验收：40 条 `competition-*` 零误注入（0/40）。
- [x] **T2.4 `skr route --explain`**（0.5d）输出各维得分、门控原因、命中证据（哪段词面/哪条概念）；relaxed 门标 `~relaxed`。验收：每条 decision 可解释。
- [x] **T2.5 MCP 注入文案**（0.25d）`MCP：<server> 的 <tool>（一句用途）`，受 `max_inject_tokens` 约束；大 server 只给 server + ≤3 工具名。（2026-12-27 完成：`policy._load_line` 单工具行带 60 字用途；`_inject_block` 同 server ≥2 个折叠成一行，最多 3 个工具名 + 「等 N 个」；`tests/test_inject_text.py`）
- [x] **T2.6 阈值重标**（0.5d，依赖 T0.1）留出集上用保形风险控制选 `inject_threshold`（误注入率 ≤5%），不再手调 0.72。（2026-12-27 实测结论：`tests/threshold_scan.py`；单标签 holdout n=80 上 CP95≤5% 需 0/80 打偏 → 阈值 >0.928 → top1-right 只剩 0.113，不可行；现行 0.72 = holdout top1-right 0.512 / 打偏 0.175，**维持 0.72**；0.80 是收紧拐点，表见 `tests/golden_v2_report.md`）
- [x] **T2.7 hook 文案**（0.25d）skill 与 MCP 两类注入的最终文案；无匹配仍返回 `{}`。（2026-12-27 完成：注入块 = `[skr] 这轮可能用得上以下技能…` + skill 行 `name — 加载: Read …` + MCP 行；hint 块 `[skr] 还可能用到: …`；无候选 `context=""` → hook 返回 `{}`，测试覆盖）

**M2 出口**：hook 实跑：中文自然口语命中正确 skill；`competition-*` 不再被误注入；MCP 工具能被提示；p95 ≤150ms（每档 n≥200）。

---

## M3 LLM 编译档（可选，离线）

- [x] **T3.1 `[llm]` 单一配置 + resolver**（0.5d）`mode=inherit|custom|off`；优先级 `SKR_LLM_*` > 宿主 env > `~/.claude/settings.json` env > `~/.codex/config.toml` > off；key 只从环境变量读；`route.llm_*` 标 legacy 并由 `skr doctor` 提示；URL 归一化、`/v1` 去重、404/405 切方言、`127.0.0.1` 强制 `no_proxy`；记录 `endpoint_source`。（2026-12-27 完成：`src/skr/llm.py` + `config.llm_config()`；`route.llm_*` 已删，doctor 对旧 config 提示迁移）
- [x] **T3.2 编译契约 + 程序化验收关**（1d，依赖 T3.1）JSON schema；evidence 偏移 + 片段双校验；实体黑名单（数字/命令/路径/URL/其他技能名）；`capability` 失败整卡回退规则档；`role/parent/aliases` 不给模型；分节截取（frontmatter → description → When to use → 排除句），截断标 `truncated` 默认走规则档；正文包定界符防注入。（2026-12-27 完成：`src/skr/compile_llm.py` 的 `validate_patch` 六道校验 + `select_excerpt` 保排除句截断 + repair 一次；negative 必须逐字在原文、utterances 幻觉 token >30% 整卡回退）
- [x] **T3.3 缓存 / 预算 / 脱敏**（0.5d）指纹 = hash(SKILL.md + prompt_version + model + endpoint_host + dialect + gate_version + glossary_version + temperature)；`response_hash`；重试 ≤2；并发 ≤2；`max_requests` 预算上限；断点续跑；key 全链路脱敏。（2026-12-27 完成：`max_cards_per_run` 预算、repair 一次、`--only changed` 断点续跑、`llm.redact()` 全链路；并发为顺序执行）
- [ ] **T3.4 复核命令**（0.5d）`skr library diff <name>`、`pin <name> rules|llm`（存 `~/.skr/library-pins.json`，不入库）、`revert <batch>`（带快照 + 清缓存）、`stats`（llm 比例/verified/填充率/截断率/中文覆盖率/回退原因）。（2026-12-27：`revert` 与 `stats` 已有；`diff` / `pin` 未做）
- [x] **T3.5 utterances 进 FTS**（0.25d）只写 `fts_card`，**不进注入文本**。（2026-12-27 完成：`library.card_text()` 重组并重建该条 FTS；回归断言锁住注入侧只读 name/description）
- [ ] **T3.6 验收**（0.5d）schema 100%；evidence 双校验通过率 ≥95%；抽检 50 张幻觉率 ≤2%（κ≥0.6）；20 条注入样本 100% 拦截；中文技能/模板技能误杀 ≤5%；失败 100% 回退；`grep` 全链路无 key。（未做：需要拿真实端点跑一轮，属于要用户点头的花费）

**M3 出口**：`skr library compile` 在有 endpoint 时可用（`--dry-run` 先报将发给谁），无 endpoint 时返回人话且不改卡；`--revert` 回退规则档。

---

## M4 分面书架

- [ ] **T4.1 词表版本化**（0.5d）action / object / tool 三张封闭词表 + `glossary_version`；从 `scope.CONCEPTS` 迁移出 44 个动作概念并补 tool/object。
- [ ] **T4.2 shelf 派生**（0.5d，依赖 T0.4/T4.1）判定顺序：role/parent → 正文互引 union-find → 同 facets 且互斥 → 前缀兜底（`shelf_source=prefix`）；>12 成员按 object 拆；`do-it-*`/`100x-*` 按 action 拆；`principle-*` 不入互斥书架。
- [ ] **T4.3 验收**（0.5d）`ida/ghidra/radare2/binary-ninja` 同书架且能举证区分；无 >12 成员书架；手标 40 对同书架精度 ≥0.85；新技能 churn ≤5%。

---

## M5 MCP meta-tool（v0.2，可选）

- [ ] **T5.1 `skr_mcp` search + call 代理**（1d）
- [ ] **T5.2 与原生 MCP 注册共存 / 切换配置**（0.5d）
- [ ] **T5.3 验收**：代理调用成功率 ≥99%；上下文 token 相比全量注册 −70%；不回归提示注入路径。

---

## M6 跨平台与发布

- [ ] **T6.1 Windows 实机验收**（1d）`install.ps1`、`.cmd` hook、路径含空格/中文、无 Git Bash、无 admin；`skr doctor` 全绿。（2026-12-27 静态部分已过：`tests/test_windows_wrappers.py` 2 条跨平台单测 + hook stdin/stdout UTF-8 reconfigure；真机清单见 `docs/windows-verification.md`，待在公司 Windows 上照单跑）
- [ ] **T6.2 文档**（0.5d）README / PLAN / `docs/library-design.md` / 本 To-do 更新；写明未采用的方案与否决理由（向量、ColBERT、7 维加权）。
- [ ] **T6.3 发布**（0.25d）打 tag `v0.2.0`，推送 GitHub（`ghost-guest/sidecar`）。

---

## 第一刀（最小可验证切片，约 2–3 天）

只做 **T0.3 + T0.4 + T1.2（skill 卡） + T1.3（MCP 卡） + T2.1 + T2.3 + T2.4**：
不出 LLM、不做 shelf、不做加权。
验收：40 个 `competition-*` 全部 `parent-gated` 且 golden v2 零误注入；988 MCP 全部有卡；中文子集 hit@1 不下降；`skr route --explain` 可用；p95 不上升。

## 已否决 / 不做（避免回头路）

- ✗ 默认向量层、ColBERT 精排（实测零收益，保留代码默认关）
- ✗ 7 维加权求和（无标签支撑，改评分卡取 max）
- ✗ 互斥目录树（改分面 + 派生 shelf 视图）
- ✗ 每轮调 LLM 路由
- ✗ 书架加分作为证据项
- ✗ 用旧 golden 的 0.956 当基线（自匹配上界）

## 存量待办（沿用）

- [ ] Windows 实机验收（并入 T6.1）
- [ ] MCP meta-tool 收敛（并入 M5）
- [ ] 真实 golden 重校阈值（并入 T0.1/T2.6）
- [ ] `docs/memvid-eval.md` 仅在用户点头后写（未点头，不动）
