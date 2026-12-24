project: skr - 本地 Skill 与 MCP 能力路由服务
stack: Python >=3.11 + SQLite FTS5 + 可选 ONNX
modules:
  src/skr/: 扫描、全文索引、评分、会话和客户端入口
  tests/: 标准库回归、本机标注评测和用户级 wrapper 回放
config:
  pyproject.toml: 包元数据、可选向量依赖与 skr 命令入口
  ~/.skr/config.toml: 用户级运行参数
  README.md: 安装、运行与验证入口
