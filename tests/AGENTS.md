module: tests/
level: L2
parent: ../AGENTS.md
members:
  test_core.py: 隔离技能库与 SQLite 的标准库回归，含 Codex 与 OpenBitFun Hook 安装、信任、读取反馈、旧 LLM 配置迁移、refresh 回滚、MCP 掉零保护与 status 缓存诊断
  test_library.py: 迁移、角色、卡片编译、增量、FTS 卡片与磁盘视图回归
  test_match_v2.py: 卡片 BM25、精确命中、角色门控与 explain trace 的隔离回归
  test_golden_v2.py: golden v2 不变量、延迟报表与基线函数的回归断言（不触碰 ~/.skr/index.db）
  evaluate_routing.py: 真实语料评测，检查范围正反例、命名入口、中文开发概念、100x 原型门控和 BM25 标注正例
  verify_runtime.py: 已安装用户级 wrapper 回放及资源采样
  golden_v2_build.py: T0.1 测量集构造器，只读校验目标技能后生成 golden_v2.jsonl / golden_v2_gated.jsonl / golden_v2_report.md
  golden_v2.jsonl: T0.1 手写口语 + 对抗样本测量集（source=handwritten|adversarial，按技能分组切 dev/holdout）
  golden_v2_gated.jsonl: 旧 golden 里 40 条 competition-*，标 parent_gated，供 T2.3 零误注入验收
  golden_v2_report.md: T0.1 计数表、构造方法与已知偏差
  latency_report.py: T0.2 只读 decision 表的延迟归因报告（每档 n/p50/p95/p99 + 截断影响）
  baseline_v2.py: T0.5 三行基线报表（朴素词重叠 / 裸 BM25 / 现行管线），按 split × lang 出 hit@1/3/5
  routing-baseline.json: 修改前 11 条样本的历史评分证据
  routing-after.json: 当前语料与标注样本的评分证据
[PROTOCOL]: Update this header on change, then check AGENTS.md
