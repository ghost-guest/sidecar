# golden v2 报告（T0.1）

条目 201 · 不同技能 94 · holdout 80 条（39.8%） · annotator 全部 `pi-agent` · 门控集 40 条

## 计数表

| lang | n |
|---|---|
| zh | 107 |
| en | 94 |

| source | n |
|---|---|
| handwritten | 181 |
| adversarial | 20 |

| split | n |
|---|---|
| dev | 121 |
| holdout | 80 |

| category | n |
|---|---|
| security | 45 |
| ml | 22 |
| reverse | 21 |
| dev | 18 |
| media | 16 |
| knowledge | 14 |
| browser | 12 |
| docs | 11 |
| design | 10 |
| adversarial-alias | 6 |
| adversarial-sibling | 6 |
| ctf | 6 |
| os | 6 |
| adversarial-cross-prefix | 4 |
| adversarial-parent-gated | 4 |

## 构造方法

1. 目标技能全部取自 `~/.skr/index.db` 的 `capability` 表（只读）：`kind='skill' AND enabled=1`，共 328 个技能（其中 269 个 model_invocable=1）；构建时逐个校验名字存在，缺一个就报错退出。
2. 手写题分两批：中文口语 92 条（不含「100x」「ctf-sandbox-orchestrator」等门控词，刻意写成真人打字的口吻，如「帮我把这份 PDF 里的表格提取出来」），英文 89 条。描述文本只在选目标技能时参考，prompt 不复用 description 原句，避免旧 golden 那种自匹配上界。
   目标技能取自 `kind='skill' AND enabled=1` 的 328 个名字（其中 269 个 model_invocable=1）。注意 `tdd` 在库里 `model_invocable=0`：它真实存在但会被 `retrieve.bm25_search` 的`model_invocable=1` 过滤掉，所以别名对里它天然不可能被路由到，基线数字会如实体现这一点。
3. 对抗 20 条：兄弟对 6（ida-reverse / ghidra-reverse / radare2）、别名对 6（tdd / test-driven-development / do-it-tdd，三个名字在库里都真实存在）、跨前缀同能力 4（chrome-mcp-browser / browser-automation / computer-use）、父门控 4（目标写 ctf-sandbox-orchestrator，题面刻意取自 competition-* 的题域，期望路由到父技能而不是子技能）。
4. 切分：按 `skill` 分组切（同一技能的所有条目必在同一 split），按条目数从多到少贪心把技能放进 holdout，直到 holdout 条目数达到总量的 40%；因此留出集里出现的技能在 dev 集里从未出现，避免同技能泄漏。
5. 门控集 `tests/golden_v2_gated.jsonl`：旧 `~/.skr/golden.jsonl` 里 40 条 `competition-*` 原样搬过来，标 `parent_gated=true`、`parent=ctf-sandbox-orchestrator`、`split=holdout`，不参与 v2 的 hit@k 打分，留给 T2.3 的「40 条 competition-* 零误注入」验收用。

## 真实轨迹（mined）

没有收进任何 `source='mined'` 的条目，证据如下：
- 按 `skr eval mine` 的规则扫本机 44 个 transcript 文件（`~/.claude/projects` + `~/.codex/sessions`），「真实用户 prompt → Read SKILL.md」配对 **0 条**：这些 transcript 里的 SKILL.md 读取都是注入的文件内容，不是人打的 prompt，被 `_looks_like_prompt` 全部过滤。
- `session` 表里只有 16 行 anchor（`decision` 表 `store_prompts=false`，没有 prompt 文本），去重后只有 3 个不同 prompt：`帮我做一个 powerpoint 幻灯片`（及其两个带 `[skr]` 注入探针的变体）、`再加一页 powerpoint 幻灯片`、`read a webpage and summarize it`；它们的 sid 是 `vec-test` / `final-test-2` / `manual-e2e` / `sim-20b` / `t-warm` 等自测会话，且同一个 prompt 在不同会话里被注入了 2～6 个不同技能，标签本身是路由器的输出而不是标准答案。拿它当 golden 会把「现状」当「正确」，所以不收。

## 已知偏差

- **中文题是 agent 写的**（annotator=`pi-agent`），不是母语用户现场采集；句长偏短、用词比真人更规整，可能高估中文召回。
- **英文题同样是 agent 写的**，且都刻意避开了 description 原句，但与技能名的同词重叠仍比真人提问高。
- **单标签**：一个 prompt 只标一个目标技能。库里存在多个合理候选的场景（如 pdf / ocr-and-documents、powerpoint / pptx）被刻意回避，未纳入 v2；所以 v2 不覆盖「同一需求多个合法技能」的判定。
- **对抗集是设计出来的**：兄弟对/别名对/跨前缀对按库里的名字边界构造，与真实用户误触发的分布不一定一致；样本量每对 4～6 条，只能当回归检查不能当统计结论。
- **holdout 是按技能分组切的**，所以 dev 与 holdout 的技能集合完全不重叠；holdout 分数更接近「没见过这个技能」的冷启动场景，与 dev 不可直接比大小。
- 库内 `enabled=1 AND model_invocable=1` 的技能只有 269 / 328，其余 59 个（含 40 个 competition-*、若干 always-on、以及别名对里的 `tdd`）不在可路由候选里；v2 里只有 `tdd` 一条落在这个过滤之外，它是刻意留下的别名对样本，命中不了应当算作「检索层过滤掉了合法别名」的证据，而不是标注错误。

## 第一刀实测（2026-12-27，副本 `~/.skr` 索引 328 skill）

指标口径：`retrieve.search_explain` 全链路（卡片 BM25 ∪ 正文块 BM25 ∪ 精确命中，G1/G2 门 + 软门），n=201。

| 管线 | hit@1 | hit@3 | hit@5 |
|---|---|---|---|
| 朴素词重叠 | 0.378 | 0.502 | 0.552 |
| 裸正文块 BM25 | 0.627 | 0.761 | 0.811 |
| 旧现行管线（放宽前） | 0.493 | 0.562 | 0.617 |
| **现行管线（放宽后）** | **0.632** | **0.751** | **0.781** |

分拆：dev 121 条 0.661 / 0.777 / 0.802；holdout 80 条 0.588 / 0.713 / 0.750。
裸排名对照（同一索引、只换词面信号）：卡片 0.557、正文块 0.627、取 max 0.637、rrf 0.572、仅正文 0.522、卡片+入口 0.592 → 卡片不能替代正文块，只能并存。

对抗集（本轮）：兄弟 6/6、跨前缀 4/4、别名 5/6、父门控 3/4。

### 入口归属修正（父门控 4 条）

`ctf-sandbox` 的卡片原文：*“Thin PRIMARY for CTF / AWD / 靶场 multi-type orchestration. Hands off to the sidecar CTF-Sandbox-Orchestrator.”* 所以点名 CTF / AWD / 靶场的中文提示，正确目标是这个 thin primary，**不是** `ctf-sandbox-orchestrator`。据此把前 3 条标注改为 `ctf-sandbox`（`annotator=pi-agent+entry-relabel-2026-12-27`，同时改 `golden_v2_build.py` 防止再生成回来）。

- 实跑：`0.723 / 0.901 / 0.618`，均来自 `ctf-sandbox`，G1 `relaxed`、G2 `dispatcher_no_inject`（进 hint 档，不 inject）。
- 剩下 1 条（“有一道 AD 证书滥用的题，帮我做”）仍是 miss：`windows-ad` 0.849 抢走，`ctf-sandbox-orchestrator` 因中文挑战语境无词面信号被 G1 硬拦。修法不是调权重，而是 M3 LLM 编译补 `utterances_zh`（如「赛题 / 一道题 / 打比赛」），所以这条挂 M3。

### 门控集（40 条 competition-*）

`competition-*` 得分全 0（0/40 误注入）；40 条里每条都有别的技能 ≥0.72，属正常——门控集的判据只是「子技能不得出现」，不是「任何技能都不得出现」。

## 阈值扫描（T2.6，2026-12-27）

复现：`SKR_HOME=<副本> PYTHONPATH=src python3 tests/threshold_scan.py`。
口径：单标签 golden，只看「top1 可注入候选」；`top1-wrong` = 分数 ≥ 阈值且 top1 不是标注技能（即主注入打偏），`top1-right` = 分数 ≥ 阈值且 top1 就是标注技能。`CP95` 是 Clopper-Pearson 单侧 95% 上界。

| threshold | holdout top1-wrong | holdout top1-right | holdout CP95 | dev top1-wrong | dev top1-right |
|---|---|---|---|---|---|
| 0.60 | 0.275 (22/80) | 0.562 | 0.369 | 0.207 | 0.554 |
| 0.65 | 0.250 (20/80) | 0.562 | 0.342 | 0.198 | 0.537 |
| 0.70 | 0.237 (19/80) | 0.525 | 0.329 | 0.157 | 0.471 |
| **0.72（现行）** | 0.175 (14/80) | 0.512 | 0.260 | 0.132 | 0.455 |
| 0.74 | 0.163 (13/80) | 0.512 | 0.246 | 0.116 | 0.446 |
| 0.76 | 0.150 (12/80) | 0.487 | 0.232 | 0.083 | 0.438 |
| 0.78 | 0.138 (11/80) | 0.463 | 0.217 | 0.074 | 0.421 |
| 0.80 | 0.113 (9/80) | 0.412 | 0.188 | 0.074 | 0.372 |
| 0.82 | 0.087 (7/80) | 0.388 | 0.158 | 0.058 | 0.331 |
| 0.85 | 0.050 (4/80) | 0.350 | 0.111 | 0.050 | 0.273 |
| 0.88 | 0.037 (3/80) | 0.312 | 0.094 | 0.041 | 0.240 |

结论：

- **保形风险控制 α=5% 在 n=80 的单标签集上做不到**：CP95 ≤ 0.05 需要 0/80 打偏，对应阈值要高于 holdout 最大打偏分 0.928，那时 top1-right 只剩 9/80（0.113）。硬套会把注入率打没。
- 现行 0.72 是「召回优先」的工作点（holdout top1-right 0.512、打偏 0.175）。若想收紧，0.80 是性价比拐点：打偏 0.175 → 0.113，代价是 top1-right 0.512 → 0.412。
- 这里「打偏」被高估了：单标签集里兄弟技能（`pdf`/`nano-pdf`、`ida-reverse`/`ghidra-reverse`）被当成错，实际用户眼里可能也对。要真正评「误注入率」得有多标签或线上 `feedback` 数据（`feedback` 表目前 0 行）。
- 决定：**维持 `inject_threshold = 0.72`**，不改手调值；把这张表留作后续调阈值的依据。
