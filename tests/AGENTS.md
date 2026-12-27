module: tests/
level: L2
parent: ../AGENTS.md
members:
  test_core.py: 隔离技能库与 SQLite 的标准库回归
  test_library.py: 迁移、角色、卡片编译、增量、FTS 卡片与磁盘视图回归
  test_match_v2.py: 卡片 BM25、精确命中、角色门控与 explain trace 的隔离回归
  evaluate_routing.py: 真实语料评测，检查范围正反例、命名入口、中文开发概念、100x 原型门控和 BM25 标注正例
  verify_runtime.py: 已安装用户级 wrapper 回放及资源采样
  routing-baseline.json: 修改前 11 条样本的历史评分证据
  routing-after.json: 当前语料与标注样本的评分证据
[PROTOCOL]: Update this header on change, then check AGENTS.md
