module: src/skr/
level: L2
parent: ../../AGENTS.md
members:
  __init__.py: 包版本
  __main__.py: python -m skr 入口
  adapters.py: Claude Code、OpenBitFun 与 Codex Hook 安装、信任哈希、统一 hook_statuses 诊断与 UTF-8 wrapper 生成
  cli.py: skr 子命令分发、Hook 客户端映射、状态自检与 MCP 缓存诊断、doctor --fix 配置迁移与 refresh 索引校验及 MCP 掉零兜底
  config.py: TOML 配置、资源档位、路由阈值与旧 route.llm_* 迁移
  daemon.py: 本地 HTTP 服务、索引轮询与模型空闲卸载
  db.py: SQLite schema、幂等迁移、图书馆表及索引代次
  embed.py: 可选 ONNX 模型安装与向量编码
  eval.py: 历史对话挖掘与离线评测
  hook.py: 宿主事件输入、路由上下文输出及文件/Shell 读取反馈
  indexer.py: 版本化全文分块、FTS、可选向量与图书馆增量编译
  paths.py: 平台路径、能力源、Hook wrapper 名与进程入口
  library.py: skill/MCP 规则卡编译、FTS 卡片索引、磁盘视图与统计
  policy.py: 提示预算、角色注入限制、待加载状态与已加载技能决策
  rerank.py: 可选 ColBERT 精排、并列组定序与模型安装
  roles.py: 技能角色、父技能、别名归一与互斥候选过滤
  retrieve.py: 卡片/正文 BM25、精确命中、范围与角色门控、评分证据及 explain trace
  router.py: 任务锚点、工作区隔离、active 传递、候选缓存及反馈编排
  scan.py: Skill 全文读取、能力去重、MCP 发现与探测失败缓存兜底
  scope.py: 全文范围证据、双语概念、名称/别名及必要条件提取与检查
  session.py: 会话 JSON、宿主列和过期清理
  textutil.py: frontmatter、CJK 分词、正文分块及词面相似度
[PROTOCOL]: Update this header on change, then check AGENTS.md
