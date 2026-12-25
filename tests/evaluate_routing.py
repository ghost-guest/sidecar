"""[INPUT]: 依赖本机 Skill 语料、SQLite 备份与显式标注样本。
[OUTPUT]: 提供 BM25 候选、真实 policy 决策与正负向验收。
[POS]: 离线诊断入口，在临时数据库评测范围正反例、命名入口和代码修改场景。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python tests/evaluate_routing.py --output tests/routing-baseline.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from skr import config, db, indexer, paths, policy, retrieve

SUNSET = "请用 Three.js 实现一个日落海边的实时 3D 场景，包含海面、太阳、地平线、渐变天空和轻柔海浪动画。请做成当前项目可运行的页面。"
SUNRISE = "修复下，改为日出的背景"
CASES = [
    ("sunset", "captured-user", SUNSET, ["ui-ux-pro-max", "ui-styling", "frontend-design"], ["100x", "rec2postman", "serial-assert-fix", "case-disable-and-push", "jailbreak-research", "caveman"]),
    ("sunrise-alone", "captured-user-context-ablated", SUNRISE, [], ["rec2postman", "serial-assert-fix", "jailbreak-research"]),
    ("sunrise-context", "captured-user", SUNSET + "\n" + SUNRISE, ["ui-ux-pro-max", "ui-styling", "frontend-design"], ["100x", "rec2postman", "serial-assert-fix", "case-disable-and-push", "jailbreak-research", "caveman"]),
    ("develop-router", "captured-user", "按两位评审建议落实最小修复：完整索引 SKILL.md 分块、修正评分与跟进上下文状态，并补齐这两轮场景的回归测试。先基于真实标注样本验证 BM25 方案，再决定是否启用轻量向量模型。", ["debugging", "systematic-debugging", "python", "sqlite"], ["rec2postman"]),
    ("web-project", "analyst-negative", "开发一个 React 项目，实现用户设置页面和表单校验", [], ["rec2postman"]),
    ("user-correction", "captured-user", "rec2postman 这个肯定不对，这个是我做的一个自己开发的skill，适用于录制脚本转为postman的，这个和开发项目一点关系的都没有，你能选择这个，说明现在的路由能力很垃圾，这个做一个一判断标准，开发项目 不能路由到rec2postman ,如果选到，说明你的优化不到位，继续修改", [], ["rec2postman"]),
    ("reviewer-python", "reviewer-negative", "请给当前 Python 项目的 src/skr/retrieve.py 增加 BM25 检索排序，并补一个 pytest。", ["python"], ["rec2postman", "serial-assert-fix", "case-disable-and-push"]),
    ("reviewer-sunrise", "reviewer-negative", "把 Three.js 日落海景页面改成日出背景，修改天空渐变颜色和太阳位置，并确保 npm run dev 能打开。", [], ["rec2postman"]),
    ("reviewer-assert", "reviewer-negative", "修复 tests/test_core.py 中失败的分页断言，原因是数据库返回行顺序变化导致期望值和实际值不一致。", [], ["rec2postman", "serial-assert-fix", "case-disable-and-push"]),
    ("reviewer-har", "reviewer-positive", "这是 DevTools 导出的 HAR，请分析接口链路并生成公司内部平台可导入的 Postman 集合，缺失变量请阻断并列出补链项。", ["rec2postman"], []),
    ("python-project", "analyst-negative", "修复 Python 项目的 SQLite 索引与会话状态，并补齐回归测试", ["python", "sqlite"], ["rec2postman", "serial-assert-fix", "case-disable-and-push"]),
    ("capture-positive", "analyst-positive", "把浏览器录制 capture.json 转成 Postman collection，导入 YonAPI", ["rec2postman"], []),
    ("har-positive", "analyst-positive", "把 DevTools HAR 录制转换成 Postman v2.1 collection", ["rec2postman"], []),
    ("named-tdd", "analyst-positive", "Use mp-tdd for TypeScript red green refactor tests", ["mp-tdd"], []),
    ("named-style", "analyst-positive", "Use caveman to explain this in terse short phrases", ["caveman"], []),
    ("react-tests", "captured-user-probe", "开发一个 React 页面并补齐测试", ["react"], ["rec2postman", "serial-assert-fix", "case-disable-and-push"]),
    ("prototype-zh", "analyst-positive", "开发一个值得保留的可运行网页原型，包含海边动画和太阳场景", ["100x"], ["rec2postman", "serial-assert-fix", "case-disable-and-push"]),
    ("code-greenfield-agent-zh", "analyst-positive", "从零开始做一个新项目，开发一个智能体，需要架构设计和计划", ["writing-plans", "planning", "subagent-driven-development", "ai-engineering", "brainstorming"], ["100x", "rec2postman", "bip-api-hub"]),
    ("code-aegis-agent-plan-zh", "analyst-positive", "在 pcagent 目录下从头开发一个智能体，按 Aegis 流程先做需求分析和计划", ["writing-plans", "planning", "subagent-driven-development", "ai-engineering"], ["100x", "rec2postman", "bip-api-hub"]),
    ("code-feature-architecture-plan-zh", "analyst-positive", "帮我规划一下这个新功能，先做需求分析和架构设计", ["writing-plans", "planning", "brainstorming"], ["100x", "rec2postman"]),
    ("code-implement-test-zh", "analyst-positive", "帮我实现一个功能：在干预动作里记录库存业务参数，并补测试", ["mp-tdd"], ["100x", "rec2postman", "bip-api-hub"]),
    ("100x-generic-prototype-negative", "analyst-negative", "开发一个 Three.js 海边动画原型，做成可运行网页", ["ui-ux-pro-max", "ui-styling", "frontend-design"], ["100x", "rec2postman"]),
    ("100x-new-prototype-zh", "analyst-positive", "做一个新原型，做一个咖啡店网页", ["100x"], ["rec2postman"]),
    ("100x-routing-discussion-negative", "analyst-negative", "100x 仅在显式 100x 或“可保留原型/新原型”时进入，不要自动显示触发", [], ["100x"]),
    ("serial-positive", "analyst-positive", "YonAPI 执行历史 execHistoryId=123 的后置脚本断言串行，同一组期望值顺序置换，帮我按差异值修复断言", ["serial-assert-fix"], ["rec2postman", "case-disable-and-push"]),
    ("serial-offline", "analyst-positive", "本地执行历史 JSON 有行序错位，修复同一组值顺序置换导致的后置断言失败", ["serial-assert-fix"], ["rec2postman", "case-disable-and-push"]),
    ("disable-positive", "analyst-positive", "YonBIP 执行历史 execHistoryId=123，保存快照并批量停用失败用例接口，标记开发完成后发布推送上线", ["case-disable-and-push"], ["rec2postman", "serial-assert-fix"]),
    ("disable-readonly", "analyst-negative", "YonBIP 执行历史 execHistoryId=123，只查看失败原因，不改任何状态，不停用也不推送", [], ["case-disable-and-push", "serial-assert-fix", "rec2postman"]),
    ("serial-real-mismatch", "analyst-negative", "YonAPI 执行历史的后置断言失败是真实数据不匹配，期望值与实际值集合不同", [], ["serial-assert-fix", "case-disable-and-push", "yontest-transformer"]),
    ("serial-real-mismatch-script-words", "analyst-negative", "YonAPI 执行历史的后置脚本断言失败，期望值与实际值集合不同，属于真实数据不匹配", [], ["serial-assert-fix", "case-disable-and-push", "yontest-transformer"]),
    ("script-transform-query", "analyst-positive", "YonTest 用例的后置 JS 脚本用数组索引取值会因为行顺序不稳定而失败，帮我改写成 filter 语法", ["yontest-transformer"], ["serial-assert-fix", "case-disable-and-push", "rec2postman"]),
    ("english-conversion", "analyst-positive", "Convert HAR recordings into a Postman collection", ["rec2postman"], ["harmonyos", "serial-assert-fix", "case-disable-and-push"]),
    ("prototype-mode-words", "analyst-negative", "100x 开发一个咖啡店网页原型，包含 status page 和 report 导出文案", ["100x"], ["100x-status", "100x-report", "100x-bakeoff", "100x-overnight", "rec2postman"]),
    ("named-status", "analyst-positive", "Use /100x-status to tell me where this 100x project is at", ["100x-status"], ["100x-report", "rec2postman"]),
    ("history-compare", "analyst-positive", "对比 YonTest 多次执行历史，扫描反复失败的高频用例，生成失败频次报告", ["fail-case-scan"], ["case-disable-and-push", "rec2postman"]),
    ("script-transform", "analyst-positive", "改写 YonTest 后置 JS 脚本的 getPathObj 数组索引为 filter 语法，并模拟运行断言", ["yontest-transformer"], ["case-disable-and-push", "rec2postman"]),
    ("code-simplify-zh", "analyst-positive", "帮我修复这个 bug，代码要简洁，不要重复造轮子，并补测试", ["ponytail", "systematic-debugging"], ["rec2postman", "serial-assert-fix", "case-disable-and-push", "bip-api-hub", "ponytail-audit", "100x", "planning"]),
    ("code-refactor-zh", "analyst-positive", "重构一下这段代码，精简重复逻辑，保持原有功能不变", ["ponytail"], ["100x", "rec2postman", "ponytail-audit", "bip-api-hub", "planning"]),
    ("code-review-verify-zh", "analyst-positive", "改完后帮我审查代码并自验证", ["ponytail-review", "verification-before-completion"], ["ponytail-audit", "rec2postman", "100x"]),
    ("pcagent-code-modify-zh", "analyst-positive", "修改 pcagent 的干预动作代码，减少重复实现，改完做自验证", ["ponytail", "verification-before-completion"], ["100x", "bip-api-hub", "planning", "ponytail-audit", "rec2postman"]),
    ("pcagent-bug-zh", "analyst-positive", "修复这个 bug：任务计划执行时干预动作没有生效", ["systematic-debugging", "debugging", "tdd"], ["bip-api-hub", "planning", "rec2postman", "ponytail-audit", "serial-assert-fix", "case-disable-and-push"]),
    ("explicit-ponytail-zh", "analyst-positive", "用 ponytail 帮我改这段代码", ["ponytail"], ["ponytail-audit", "rec2postman"]),
    ("explicit-pstack-zh", "analyst-positive", "用 pstack 精简这段代码", ["pstack-any"], ["rec2postman", "100x"]),
    ("no-match", "analyst-negative", "今天午饭吃什么？", [], ["rec2postman", "serial-assert-fix", "case-disable-and-push"]),
]


def evaluate(conn, cfg):
    results = []
    ordinary_development = {"sunset", "sunrise-context", "web-project", "reviewer-sunrise", "prototype-zh", "prototype-mode-words", "react-tests"}
    for case_id, source, prompt, acceptable, forbidden in CASES:
        forbidden = list(forbidden)
        if case_id in ordinary_development:
            forbidden = sorted(set(forbidden) | {"rec2postman", "serial-assert-fix", "case-disable-and-push", "brand", "defuddle", "understand-dashboard", "scm-skill-creator", "harmonyos", "office"})
        if case_id in {"disable-positive", "disable-readonly", "serial-real-mismatch"}:
            forbidden.append("fail-case-scan")
        if case_id in {"disable-positive", "disable-readonly"}:
            forbidden.append("yontest-transformer")
        if case_id in {"serial-positive", "serial-offline"}:
            forbidden.append("fail-case-scan")
        start = time.perf_counter()
        candidates = retrieve.search(conn, prompt, cfg)
        decision = policy.decide(candidates, {}, cfg, prompt)
        selected = decision["inject"]
        shown = selected + decision["hint"]
        names = [c["name"] for c in candidates if c["score"] > 0][:3]
        results.append({
            "id": case_id, "source": source, "prompt": prompt,
            "acceptable": acceptable, "forbidden": forbidden,
            "top3_hit": bool(set(names) & set(acceptable)) if acceptable else None,
            "positive_surfaced": bool({c["name"] for c in shown} & set(acceptable)) if acceptable else None,
            "injected": [c["name"] for c in selected],
            "surfaced": [c["name"] for c in shown],
            "forbidden_surfaced": [c["name"] for c in shown if c["name"] in forbidden],
            "top": [{k: c[k] for k in ("name", "score", "signals")} for c in candidates[:5]],
            "targets": [{k: c[k] for k in ("name", "score", "signals")} for c in candidates
                        if c["name"] in acceptable + forbidden],
            "latency_ms": round((time.perf_counter() - start) * 1000, 2),
        })
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reindex", action="store_true")
    parser.add_argument("--check", action="store_true", help="负向误召回或录制转换正向漏召回时失败")
    parser.add_argument("--strict", action="store_true", help="任意已标注正例未提示时失败")
    args = parser.parse_args()
    cfg = config.load()
    cfg["footprint"]["tier"] = "lean"
    cfg["sources"]["mcp_enabled"] = False
    with tempfile.TemporaryDirectory() as directory:
        conn = db.connect(Path(directory) / "eval.db")
        try:
            source = sqlite3.connect(f"file:{paths.db_path().as_posix()}?mode=ro", uri=True)
            try:
                source.backup(conn)
            finally:
                source.close()
            db.init(conn)
            stats = indexer.build(conn, cfg, force=True, with_mcp=False) if args.reindex else None
            results = evaluate(conn, cfg)
            report = {
                "label_scope": "Captured user prompts and separately tagged analyst probes. Labels checked against Skill scope, not user-approved gold. No held-out accuracy claim. Empty acceptable means no positive assertion.",
                "model": "BM25 only", "reindex": stats,
                "skills": conn.execute("SELECT count(*) FROM capability WHERE enabled=1").fetchone()[0],
                "chunks": conn.execute("SELECT count(*) FROM chunk").fetchone()[0],
                "vectors": conn.execute("SELECT count(*) FROM vector").fetchone()[0],
                "cases": results,
            }
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"skills": report["skills"], "chunks": report["chunks"],
                              "cases": [{k: r[k] for k in ("id", "top3_hit", "injected", "surfaced", "forbidden_surfaced")} for r in results]}, ensure_ascii=False, indent=2))
            if args.check or args.strict:
                failures = [r["id"] for r in results if r["forbidden_surfaced"] or (
                    r["acceptable"] == ["rec2postman"] and "rec2postman" not in r["surfaced"]
                ) or (args.strict and r["positive_surfaced"] is False)]
                if failures:
                    raise SystemExit("routing acceptance failed: " + ", ".join(failures))
        finally:
            conn.close()


if __name__ == "__main__":
    main()
