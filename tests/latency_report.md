# 延迟与体积报告（T1.6 验收，2026-12-27）

复现：`SKR_HOME=<索引副本目录> PYTHONPATH=src python3 tests/latency_bench.py --rounds 3`
（脚本用 sqlite backup 把 `$SKR_HOME/index.db` 拷到临时目录再测，不写库、不进 daemon。）

环境：Apple M1 / 16 GB / macOS 26.6，索引副本 328 skill（`fts_card` 328 行、`fts_chunk` 4973 行）。
样本：golden v2 的 201 条 prompt × 3 轮 = **每档 n=603**（满足 n≥200）。`retrieve` = `retrieve.search_explain`；`hook` = retrieve + `policy.decide`（纯函数，不含 HTTP/进程启动）。

| 档位 | n | retrieve p50 | p95 | p99 | hook p50 | p95 | p99 | inject 率 | 候选均值 |
|---|---|---|---|---|---|---|---|---|---|
| standard | 603 | 23.1 ms | 32.3 ms | 34.9 ms | 23.1 ms | 32.3 ms | 35.0 ms | 62.7% | 27.4 |
| lean（强制 `footprint.tier=lean`） | 603 | 23.2 ms | 32.3 ms | 35.3 ms | 23.2 ms | 32.4 ms | 35.3 ms | 62.7% | 27.4 |

结论：

- **p95 32 ms**，离 hook 预算 150 ms 还有 4.6 倍余量；lean 与 standard 在本机几乎无差（该副本未装向量模型，standard 实际走的是纯词面路径）。
- 最慢一条 35 ms 量级（p99），没有长尾尖刺。
- 之前 `latency_report.py` 读 `decision` 表只有 82 行、样本不足的问题，用这份「直接压函数」的测量绕开了；`decision` 表那条口径保留作线上观测，不参与验收。

## 索引膨胀

| 项 | 值 |
|---|---|
| `index.db` 总大小 | 16.01 MB |
| `fts_card`（328 行）占全库 | **4.9%** |
| `fts_chunk`（4973 行）占全库 | 45.6% |
| `capability` 占全库 | 17.0% |
| `vector` 占全库 | 0.0%（该副本未建向量） |

验收线是「索引膨胀 ≤20%」，卡片索引占 4.9%，通过。

## lean 档零重依赖

子进程 `import skr.retrieve, skr.policy, skr.router` 后检查 `sys.modules`：

- `numpy` / `onnxruntime` / `tokenizers` / `torch`：**都没有被导入**。
- 依赖只有标准库 + SQLite FTS5。

## 备注

- `SKR_FORCE_TIER=lean` 只在 `latency_bench.py` 的子进程检查里当提示用；真正的 lean 由 `config.detect_tier()` 按物理内存判定（`<12 GB → lean`）。
- 本机是 standard 档，`tests/verify_runtime.py` 原先硬断言 `tier == "lean"` 会直接 `AssertionError`；已改成只断言 tier 合法，需要时用 `SKR_EXPECT_TIER=lean` 显式要求。
