"""[INPUT]: 依赖已安装 wrapper、daemon、SQLite 及可选 psutil。
[OUTPUT]: 提供原始两轮回放、决策断言及资源 JSON 记录。
[POS]: 实机回归入口，写入独立测试会话。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python tests/verify_runtime.py
此检查写入独立测试会话及 decision 记录，不执行候选 Skill 或业务 MCP。
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from skr import config, daemon, db, paths, session
from evaluate_routing import CASES, SUNRISE, SUNSET


def main():
    health = daemon.daemon_health(timeout=5)
    assert health and health["ok"], "Sidecar daemon must be running"
    cfg = config.load()
    tier = config.detect_tier(cfg)
    assert tier in {"lean", "standard", "strong"}, f"unknown tier: {tier}"
    if os.environ.get("SKR_EXPECT_TIER"):
        assert tier == os.environ["SKR_EXPECT_TIER"], (
            f"tier {tier} != SKR_EXPECT_TIER={os.environ['SKR_EXPECT_TIER']}"
        )
    wrapper = paths.bin_dir() / ("skr-hook-claude.cmd" if paths.IS_WIN else "skr-hook-claude")
    sid = "routing-regression-" + uuid.uuid4().hex
    proto_sid = sid + "-proto"
    correction = next(case[2] for case in CASES if case[0] == "user-correction")
    prompts = [
        ("sunset", sid, SUNSET),
        ("sunrise", sid, SUNRISE),
        ("sunrise-isolated", sid + "-isolated", SUNRISE),
        ("development", sid + "-dev", "开发一个 React 页面并补齐测试"),
        ("prototype-keep", proto_sid, "开发一个值得保留的可运行网页原型，包含海边动画和太阳场景"),
        ("prototype-followup", proto_sid, SUNRISE),
        ("prototype-plain", sid + "-plain", "开发一个 Three.js 海边动画原型，做成可运行网页"),
        ("100x-explicit", sid + "-explicit", "100x 帮我做一个咖啡店网页原型"),
        ("100x-new-prototype", sid + "-new-proto", "做一个新原型，做一个咖啡店网页"),
        ("100x-routing-discussion", sid + "-meta", "100x 仅在显式 100x 或“可保留原型/新原型”时进入，不要自动显示触发"),
        ("greenfield-zh", sid + "-greenfield", "从零开始做一个新项目，开发一个智能体，需要架构设计和计划"),
        ("assertion", sid + "-assert", next(c[2] for c in CASES if c[0] == "reviewer-assert")),
        ("correction", sid + "-feedback", correction),
        ("capture", sid + "-capture", "把浏览器录制 capture.json 转成 Postman collection，导入 YonAPI"),
        ("serial", sid + "-serial", next(c[2] for c in CASES if c[0] == "serial-positive")),
        ("serial-mismatch", sid + "-mismatch", next(c[2] for c in CASES if c[0] == "serial-real-mismatch")),
        ("disable", sid + "-disable", next(c[2] for c in CASES if c[0] == "disable-positive")),
    ]
    turns = []
    for name, case_sid, prompt in prompts:
        payload = {"session_id": case_sid, "cwd": str(Path.cwd()), "prompt": prompt}
        start = time.perf_counter()
        result = subprocess.run(
            [str(wrapper), "user-prompt"], input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, encoding="utf-8", timeout=20,
        )
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        context = output.get("hookSpecificOutput", {}).get("additionalContext", "")
        assert ("rec2postman" in context) == (name == "capture"), (name, context)
        if name == "serial-mismatch":
            assert "yontest-transformer" not in context, context
            assert "serial-assert-fix" not in context, context
        if name in {"sunset", "sunrise", "prototype-plain", "100x-routing-discussion"}:
            assert "100x" not in context, (name, context)
        if name in {"prototype-keep", "100x-explicit", "100x-new-prototype"}:
            assert "100x" in context, (name, context)
        if name == "greenfield-zh":
            assert "writing-plans" in context and "planning" in context, context
        if name == "prototype-keep":
            # 回放已读取技能的宿主事件，验证 pending -> active 的真实持久化路径。
            check_conn = db.connect()
            try:
                spec = json.loads(check_conn.execute("SELECT load_spec FROM capability WHERE id='skill:100x'").fetchone()[0])
            finally:
                check_conn.close()
            loaded = subprocess.run([str(wrapper), "post-tool"], input=json.dumps({
                "session_id": proto_sid, "tool_name": "Read", "tool_input": {"file_path": spec["path"]}
            }), capture_output=True, encoding="utf-8", timeout=20)
            assert loaded.returncode == 0 and json.loads(loaded.stdout) == {}, loaded.stderr
        turns.append({"name": name, "sid": case_sid, "prompt": prompt, "output": output,
                      "stderr": result.stderr, "wrapper_ms": round((time.perf_counter() - start) * 1000, 2)})

    conn = db.connect()
    try:
        state = session.load(conn, sid)
        assert state["turn"] == 2 and state["context_mode"] == "followup", state
        proto_state = session.load(conn, proto_sid)
        assert proto_state["turn"] == 2 and proto_state["context_mode"] == "followup", proto_state
        assert proto_state["active"].get("skill:100x", {}).get("used", 0) > 0, proto_state
        assert session.load(conn, sid + "-isolated")["active"] == {}
        decisions = [dict(row) for row in conn.execute(
            "SELECT sid,tier,scores,latency_ms FROM decision WHERE sid LIKE ? ORDER BY id", (sid + "%",)
        )]
        assert len(decisions) == len(prompts), "Wrapper requests must reach the persisted decision path"
        expected = {"prototype-keep": "skill:100x", "prototype-followup": "skill:100x",
                    "100x-explicit": "skill:100x", "100x-new-prototype": "skill:100x",
                    "development": "skill:react",
                    "capture": "skill:rec2postman", "serial": "skill:serial-assert-fix", "disable": "skill:case-disable-and-push"}
        domain = {"skill:rec2postman", "skill:serial-assert-fix", "skill:case-disable-and-push", "skill:yontest-transformer"}
        for turn, row in zip(turns, decisions):
            scores = json.loads(row["scores"])
            shown = set(scores["inject"] + scores["hint"] + scores["sticky"])
            if turn["name"] in expected:
                assert expected[turn["name"]] in shown, (turn["name"], scores)
            if turn["name"] in {"sunset", "sunrise", "prototype-plain", "100x-routing-discussion"}:
                assert "skill:100x" not in shown, (turn["name"], scores)
            if turn["name"] == "greenfield-zh":
                assert {"skill:writing-plans", "skill:planning"} <= shown, scores
            if turn["name"] not in {"capture", "serial", "disable"}:
                assert not domain & shown, (turn["name"], scores)
            if turn["name"] == "prototype-followup":
                assert "skill:100x" in scores["sticky"], scores
        resources = {}
        try:
            import psutil
        except ImportError:
            resources["unavailable"] = "Install psutil separately to sample process resources"
        else:
            process = psutil.Process(health["pid"])
            time.sleep(2)
            resources = {
                "rss_mb": round(process.memory_info().rss / 1024 ** 2, 2),
                "system_memory_percent": psutil.virtual_memory().percent,
                "idle_cpu_percent_one_core": process.cpu_percent(interval=1),
            }
        report = {
            "test_type": "Installed wrapper replay, no Skill execution or business MCP invocation",
            "health": health, "tier": config.detect_tier(cfg), "rerank": cfg["route"]["rerank"],
            "vector_rows": conn.execute("SELECT count(*) FROM vector").fetchone()[0],
            "db_mb": round(paths.db_path().stat().st_size / 1024 ** 2, 2),
            "turns": turns, "state": state, "decisions": decisions, "resources": resources,
            "route_median_ms": round(statistics.median(row["latency_ms"] for row in decisions), 2),
        }
        output_path = Path(__file__).with_name("routing-runtime.json")
        output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({k: report[k] for k in (
            "test_type", "tier", "rerank", "vector_rows", "db_mb", "resources", "route_median_ms"
        )}, ensure_ascii=False, indent=2))
        print("Wrapper replay passed, saved " + str(output_path))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
