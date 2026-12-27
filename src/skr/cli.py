"""[INPUT]: 依赖配置、索引、Router、客户端适配器与 LLM 编译档。
[OUTPUT]: 提供 skr 命令行入口、route --explain 匹配证据、library compile 编译档、refresh 校验兜底与 status MCP 缓存诊断。
[POS]: 命令分发层，协调 Sidecar 各运行入口。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time

from . import adapters, config as cfgmod, daemon, db, hook, indexer, library, paths, router, scan
from . import eval as evalmod
from . import session as sessmod

VERSION = "0.1.0"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _cfg():
    return cfgmod.load()


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _short(s: str, n: int = 110) -> str:
    s = (s or "").replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_init(args) -> int:
    paths.ensure_dirs()
    p = cfgmod.init_config(force=args.force)
    conn = db.connect()
    db.init(conn)
    print(f"config: {p}")
    print(f"db:     {paths.db_path()}")
    print(f"tier:   {cfgmod.detect_tier(_cfg())} (ram {cfgmod.total_memory_gb():.1f} GB)")
    return 0


def cmd_index(args) -> int:
    cfg = _cfg()
    conn = db.connect()
    with_mcp = None if not args.no_mcp else False
    stats = indexer.build(conn, cfg, force=args.force, with_mcp=with_mcp)
    if args.json:
        _print_json(stats)
    else:
        if stats.get("changed"):
            print(
                f"indexed: {stats['skills']} skills, {stats['mcp_tools']} mcp tools, "
                f"{stats['changed_cards']} changed, gen {stats['generation']}, {stats['ms']} ms"
            )
        else:
            print(f"up to date (gen {stats['generation']})")
    if args.embed:
        from . import embed
        emb = embed.get_embedder(cfg)
        if emb is None:
            print("no vector model installed — run: skr models install", file=sys.stderr)
            return 1
        n = indexer._embed_cards(conn, emb, [r["id"] for r in conn.execute("SELECT id FROM capability WHERE enabled=1")])
        conn.commit()
        print(f"embedded {n} chunks")
    return 0


def _backup_db(src, dst) -> None:
    if dst.exists():
        dst.unlink()
    src_conn = sqlite3.connect(str(src), timeout=10)
    dst_conn = sqlite3.connect(str(dst), timeout=10)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _restore_db(dst, src) -> bool:
    if not src.exists():
        return False
    for _ in range(3):
        try:
            src_conn = sqlite3.connect(str(src), timeout=10)
            dst_conn = sqlite3.connect(str(dst), timeout=10)
            try:
                dst_conn.execute("PRAGMA busy_timeout=10000")
                src_conn.backup(dst_conn)
                dst_conn.commit()
                return True
            finally:
                dst_conn.close()
                src_conn.close()
        except Exception:
            time.sleep(0.3)
    return False


def cmd_refresh(args) -> int:
    """Force rebuild, verify generation/integrity, and restore on failure."""
    cfg = _cfg()
    paths.ensure_dirs()
    p = paths.db_path()
    backup = p.with_name(p.name + ".refresh-bak")
    had_db = p.exists()
    before = 0
    before_mcp = 0
    if had_db:
        try:
            _backup_db(p, backup)
            conn = db.connect()
            try:
                before = db.generation(conn)
                before_mcp = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM capability WHERE kind='mcp_tool' AND enabled=1"
                    ).fetchone()[0]
                )
            finally:
                conn.close()
        except Exception as exc:
            out = {"ok": False, "error": f"backup failed: {exc}", "restored": False}
            if args.json:
                _print_json(out)
            else:
                print(f"refresh failed: {out['error']}", file=sys.stderr)
            return 1

    t0 = time.time()
    try:
        conn = db.connect()
        try:
            stats = indexer.build(
                conn, cfg, force=True,
                with_mcp=False if getattr(args, "no_mcp", False) else None,
            )
        finally:
            conn.close()
        conn = db.connect()
        try:
            after = db.generation(conn)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            total = int(conn.execute("SELECT COUNT(*) FROM capability WHERE enabled=1").fetchone()[0])
            after_mcp = int(
                conn.execute(
                    "SELECT COUNT(*) FROM capability WHERE kind='mcp_tool' AND enabled=1"
                ).fetchone()[0]
            )
        finally:
            conn.close()
        errors = []
        if after <= before:
            errors.append(f"generation did not advance: {before} -> {after}")
        if int(stats.get("generation") or 0) != after:
            errors.append("generation mismatch between build result and database")
        if integrity != "ok":
            errors.append(f"integrity_check failed: {integrity}")
        if (
            before_mcp > 0
            and after_mcp == 0
            and not getattr(args, "no_mcp", False)
            and not getattr(args, "allow_mcp_drop", False)
        ):
            errors.append(f"MCP tools dropped to zero (before {before_mcp})")
        if not getattr(args, "allow_empty", False) and (
            int(stats.get("skills") or 0) <= 0 or total <= 0
        ):
            errors.append(f"index is empty (skills={stats.get('skills')}, capabilities={total})")
        if errors:
            raise RuntimeError("; ".join(errors))
    except Exception as exc:
        restored = _restore_db(p, backup) if had_db else False
        if restored:
            try:
                conn = db.connect()
                try:
                    restored = (
                        db.generation(conn) == before
                        and conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                    )
                finally:
                    conn.close()
            except Exception:
                restored = False
        out = {
            "ok": False,
            "error": str(exc),
            "before": before,
            "restored": restored,
            "backup": str(backup) if backup.exists() else None,
            "ms": int((time.time() - t0) * 1000),
        }
        if args.json:
            _print_json(out)
        else:
            print(f"refresh failed: {exc}", file=sys.stderr)
            if restored:
                print(f"restored previous index from {backup}")
            elif had_db:
                print(f"restore failed; backup kept at {backup}")
        return 1

    if backup.exists():
        try:
            backup.unlink()
        except OSError:
            pass
    out = {
        "ok": True,
        "before": before,
        "after": after,
        "skills": int(stats.get("skills") or 0),
        "mcp_tools": int(stats.get("mcp_tools") or 0),
        "mcp_before": before_mcp,
        "mcp_after": after_mcp,
        "changed_cards": int(stats.get("changed_cards") or 0),
        "total": total,
        "ms": int((time.time() - t0) * 1000),
    }
    if args.json:
        _print_json(out)
    else:
        print(
            f"refreshed: gen {before} -> {after}, {out['skills']} skills, "
            f"{total} capabilities, {out['changed_cards']} changed"
        )
    return 0


def cmd_library(args) -> int:
    conn = db.connect()
    db.init(conn)
    cfg = _cfg()
    try:
        if args.action == "build":
            index_stats = indexer.build(
                conn, cfg, force=args.force,
                with_mcp=False if args.no_mcp else None,
                return_cards=True,
            )
            cards = index_stats.pop("_cards", None)
            lib_stats = library.build(
                conn, cfg, cards=cards, only=args.only,
                write_disk=not args.no_disk,
                with_mcp=False if args.no_mcp else None,
            )
            out = {"index": index_stats, "library": lib_stats}
        elif args.action == "export":
            out = library.export_disk(conn)
        elif args.action == "stats":
            out = library.stats(conn)
        elif args.action == "compile":
            from . import compile_llm

            out = compile_llm.compile_cards(
                conn, cfg,
                only=args.only,
                limit=args.limit if args.limit else None,
                dry_run=args.dry_run,
                revert=args.revert,
                log=lambda msg: print(f"[skr] {msg}", file=sys.stderr),
            )
        else:
            print("usage: skr library build|export|stats|compile", file=sys.stderr)
            return 2
    finally:
        conn.close()
    if args.json:
        _print_json(out)
        return 0
    if args.action == "compile":
        if out.get("dry_run"):
            print(out["message"])
        elif out.get("status") == "unconfigured":
            print(out["message"])
        elif out.get("action") == "revert":
            print(
                f"reverted: {out['reverted']} cards -> rules "
                f"(snapshot {out['from_snapshot']}, recompiled {out['from_rules']}, {out['ms']} ms)"
            )
        else:
            print(
                f"llm compile: {out['compiled']} ok, {out['fallback']} fallback, "
                f"{out['skipped']} skipped of {out['cards']}/{out['candidates']} candidates "
                f"-> {out['endpoint_host'] or '-'} ({out['model'] or '-'}, {out['dialect'] or '-'}) "
                f"{out['ms']} ms"
            )
            if out.get("fallback_reasons"):
                print(f"fallbacks:   {out['fallback_reasons']}")
            if out.get("message"):
                print(out["message"])
    elif args.action == "build":
        lib = out["library"]
        print(
            f"library: {lib['cards']} cards, {lib['compiled']} compiled, "
            f"{lib['skipped']} skipped, {lib['deleted']} deleted ({lib['ms']} ms)"
        )
        disk = lib.get("disk")
        if disk:
            print(f"disk:    {disk['cards']} cards -> {disk['root']}")
    elif args.action == "export":
        print(f"exported {out['cards']} cards to {out['root']}")
    else:
        print(f"cards:        {out['cards']}  {out['by_kind']}")
        print(f"roles:        {out['by_role']}")
        print(f"card source:  llm={out['llm_ratio']:.1%} verified={out['verified_ratio']:.1%}")
        print(f"field fill:   {out['field_fill']}")
        print(f"zh pending:   {out['zh_pending_llm']}")
        if out.get("fallback_reasons"):
            print(f"fallbacks:    {out['fallback_reasons']}")
        print(f"version:      {out['library_version']}  schema {out['schema_version']}  "
              f"migration {out['migration_ms']} ms")
    return 0


def cmd_route(args) -> int:
    prompt = " ".join(args.prompt).strip()
    if not prompt:
        print("usage: skr route <prompt>", file=sys.stderr)
        return 2
    R = router.Router(_cfg())
    d = R.route(
        prompt,
        sid=args.sid or "cli",
        client=args.client,
        cwd=os.getcwd(),
        explain=args.explain,
    )

    if args.context_only:
        print(d.get("context") or "")
        return 0
    if args.json:
        _print_json(d)
        return 0

    print(f"tier: {d['tier']}   ({d['latency_ms']} ms)")
    for c in d.get("candidates", [])[:8]:
        print(f"  {c['score']:.3f}  {c['id']}")
    if args.explain:
        trace = d.get("trace") or {}
        print(
            f"\nexplain: source={trace.get('bm25_source', '?')} "
            f"active={','.join(trace.get('active') or []) or '-'}"
        )
        items = trace.get("candidates") or []
        if not items:
            print("  (no candidates)")
        for item in items:
            gates = item.get("gates") or []
            gate_text = ", ".join(
                f"{gate.get('name')}:{gate.get('reason')}"
                + ("~relaxed" if gate.get("effect") == "relaxed" else "")
                for gate in gates
            ) or "-"
            print(
                f"  {item.get('id')}  "
                f"S1={float(item.get('s1', 0.0)):.3f} "
                f"S2={float(item.get('s2', 0.0)):.3f} "
                f"S3={float(item.get('s3', 0.0)):.3f} "
                f"final={float(item.get('final', 0.0)):.3f} "
                f"injectable={bool(item.get('injectable', True))} "
                f"gate={gate_text}"
            )
    if d["context"]:
        print("\n" + d["context"])
    return 0


def cmd_serve(args) -> int:
    return daemon.serve(port=args.port)


def cmd_ensure(args) -> int:
    info = daemon.ensure_daemon()
    if info:
        print(f"daemon ok: pid {info['pid']} port {info['port']}")
        return 0
    print("daemon failed to start", file=sys.stderr)
    return 1


def cmd_stop(args) -> int:
    ok = daemon.stop_daemon()
    print("stopped" if ok else "no daemon running")
    return 0


def _mcp_cache_status(conn) -> dict:
    ok: set[str] = set()
    fallback: set[str] = set()
    failed: set[str] = set()
    for row in conn.execute("SELECT server, tools, ok FROM mcp_cache"):
        server = str(row["server"] or "").rsplit("::", 1)[-1] or "-"
        try:
            tools = json.loads(row["tools"] or "[]")
        except Exception:
            tools = []
        if row["ok"]:
            ok.add(server)
        elif tools:
            fallback.add(server)
        else:
            failed.add(server)
    return {
        "servers": len(ok | fallback | failed),
        "ok": sorted(ok),
        "fallback": sorted(fallback),
        "failed": sorted(failed),
    }


def cmd_status(args) -> int:
    info = daemon.read_daemon_info()
    health = daemon.daemon_health(info) if info else None
    conn = db.connect()
    db.init(conn)
    caps = conn.execute("SELECT COUNT(*) c FROM capability WHERE enabled=1").fetchone()["c"]
    hk = adapters.claude_hook_status()
    ck = adapters.codex_hook_status()
    ok = adapters.openbitfun_hook_status()
    hooks = adapters.hook_statuses()
    cfg = _cfg()
    out = {
        "daemon": health or {"running": False},
        "generation": db.generation(conn),
        "capabilities": caps,
        "tier": cfgmod.detect_tier(cfg),
        "llm_legacy_keys": cfgmod.legacy_llm_keys(cfg),
        "mcp_cache": _mcp_cache_status(conn),
        "hooks": hooks,
        "hook": hk,
        "codex_hook": ck,
        "openbitfun_hook": ok,
    }
    conn.close()
    if args.json:
        _print_json(out)
    else:
        if health:
            print(f"daemon: up  pid {health.get('pid')} port {(info or {}).get('port')}")
        else:
            print("daemon: down")
        print(f"index:  gen {out['generation']}, {caps} capabilities")
        print(f"tier:   {out['tier']}")
        legacy = out["llm_legacy_keys"]
        print(f"llm:    legacy keys {', '.join(legacy) if legacy else 'none'}")
        mcp = out["mcp_cache"]
        fallback = ", ".join(mcp["fallback"]) if mcp["fallback"] else "none"
        print(f"mcp:    ok {len(mcp['ok'])}, fallback {fallback}, failed {len(mcp['failed'])}")
        for client, item in hooks.items():
            state = "healthy" if item["healthy"] else ", ".join(item["issues"]) or "installed"
            print(f"{client:12} {', '.join(item['events']) or '-'} ({state})")
    return 0


def cmd_doctor(args) -> int:
    cfg = _cfg()
    conn = db.connect()
    db.init(conn)
    issues: list[str] = []

    py_ok = sys.version_info >= (3, 11)
    if not py_ok:
        issues.append("python < 3.11")

    caps = conn.execute("SELECT COUNT(*) c FROM capability WHERE enabled=1").fetchone()["c"]
    if caps == 0:
        issues.append("index is empty — run `skr index`")

    info = daemon.read_daemon_info()
    health = daemon.daemon_health(info, timeout=0.5) if info else None
    if not health:
        issues.append("daemon not running — run `skr ensure`")

    hk = adapters.claude_hook_status()
    ck = adapters.codex_hook_status()
    ok = adapters.openbitfun_hook_status()
    hooks = adapters.hook_statuses()
    if not hooks["claude-code"]["installed"]:
        issues.append("claude hook not installed — run `skr install claude`")
    if hooks["codex"]["installed"] and not hooks["codex"]["trusted"]:
        issues.append("codex hooks not trusted — rerun `skr install codex`")
    if hooks["openbitfun"]["config_exists"] and not hooks["openbitfun"]["installed"]:
        issues.append("openbitfun hook not installed — run `skr install openbitfun`")
    elif hooks["openbitfun"]["installed"] and (
        not hooks["openbitfun"]["wrapper_exists"] or hooks["openbitfun"]["needs_upgrade"]
    ):
        issues.append("openbitfun hook needs upgrade — rerun `skr install openbitfun`")

    from . import rerank as rerankmod
    rerank_state = (f"{rerankmod.rerank_mode(cfg)}:"
                    f"{'on' if rerankmod.enabled(cfg) else 'off'}"
                    f"{'' if rerankmod.installed('answerai-colbert-small-v1') else ' (model missing)'}")

    from . import llm as llmmod
    legacy = cfgmod.legacy_llm_keys(cfg)
    fixed: list[str] = []
    if legacy and getattr(args, "fix", False):
        try:
            res = cfgmod.migrate_legacy_llm()
            fixed = list(res.get("migrated") or [])
            cfg = _cfg()
            legacy = cfgmod.legacy_llm_keys(cfg)
        except Exception as exc:
            issues.append(f"config migration failed: {exc}")
    provider = llmmod.resolve(cfg)
    if provider.configured:
        llm_state = f"{provider.source}:{provider.host}/{provider.api}"
        if not provider.key:
            llm_state += " (no key)"
    else:
        llm_state = f"off ({provider.reason or provider.source})"
    if legacy:
        issues.append(
            f"{', '.join(legacy)} 已废弃 — 改成 [llm] endpoint/model/timeout_ms"
        )

    tier = cfgmod.detect_tier(cfg)
    checks = {
        "version": VERSION,
        "python": sys.version.split()[0],
        "platform": "windows" if paths.IS_WIN else ("macos" if paths.IS_MAC else "linux"),
        "skr_home": str(paths.skr_home()),
        "tier": tier,
        "ram_gb": round(cfgmod.total_memory_gb(), 1),
        "capabilities": caps,
        "generation": db.generation(conn),
        "daemon": bool(health),
        "hook_events": hk["events"],
        "wrapper": hk["wrapper_exists"],
        "rerank": rerank_state,
        "llm": llm_state,
        "llm_legacy_keys": legacy,
        "fixed": fixed,
        "hooks": hooks,
        "codex_hook_events": ck["events"],
        "codex_hook_trusted": ck["trusted"],
        "openbitfun_hook_events": ok["events"],
        "openbitfun_hook_wrapper": ok["wrapper_exists"],
        "issues": issues,
    }
    conn.close()
    if args.json:
        _print_json(checks)
    else:
        for k in ("version", "python", "platform", "skr_home", "tier", "ram_gb",
                  "capabilities", "generation", "daemon", "rerank", "llm"):
            print(f"{k:14} {checks[k]}")
        for client, item in hooks.items():
            state = "healthy" if item["healthy"] else ", ".join(item["issues"]) or "installed"
            print(f"{client:14} {', '.join(item['events']) or '-'} ({state})")
        if fixed:
            print(f"{'fixed':14} {', '.join(fixed)}")
        print(f"{'issues':14} {'; '.join(issues) if issues else 'none'}")
    return 0 if not issues else 1


def cmd_hook(args) -> int:
    event = args.event or "auto"
    target = args.target or "claude"
    client = "claude-code"
    if event in ("claude", "codex", "openbitfun"):
        client = event if event != "claude" else "claude-code"
        event = target if target != "claude" else "auto"
    events = {
        "auto": "auto",
        "user-prompt": "UserPromptSubmit",
        "session-start": "SessionStart",
        "post-tool": "PostToolUse",
    }
    return hook.run_cli(events.get(event, "auto"), client=client)


def cmd_install(args) -> int:
    target = args.target
    if target == "claude":
        res = adapters.install_claude()
        print(f"installed claude hooks: {', '.join(res['installed'])}")
        print(f"settings: {res['settings']}")
        print("run `skr doctor` to verify.")
        return 0
    if target == "codex":
        res = adapters.install_codex()
        print(f"installed codex hooks: {', '.join(res['installed'])}")
        print(f"hooks:   {res['hooks']}")
        print(f"trust:   {len(res['trusted'])} entries in {res['config']}")
        print(f"wrapper: {res['wrapper']}")
        print(f"usage:   {res['usage']}")
        return 0
    if target == "openbitfun":
        res = adapters.install_openbitfun()
        print(f"installed openbitfun hooks: {', '.join(res['installed'])}")
        print(f"hooks:   {res['hooks']}")
        print(f"wrapper: {res['wrapper']}")
        return 0
    print("unknown target", file=sys.stderr)
    return 2


def cmd_uninstall(args) -> int:
    if (args.target or "claude") == "codex":
        res = adapters.uninstall_codex()
        print(f"removed codex hooks: {', '.join(res['removed']) or 'none'}")
        print(f"removed trust entries: {len(res.get('removed_trust') or [])}")
        return 0
    if (args.target or "claude") == "openbitfun":
        res = adapters.uninstall_openbitfun()
        print(f"removed openbitfun hooks: {', '.join(res['removed']) or 'none'}")
        return 0
    res = adapters.uninstall_claude()
    print(f"removed claude hooks: {', '.join(res['removed']) or 'none'}")
    return 0


def cmd_load(args) -> int:
    R = router.Router(_cfg())
    R.mark_loaded(args.sid or "cli", args.cap_id)
    print(f"loaded {args.cap_id}")
    return 0


def cmd_nope(args) -> int:
    R = router.Router(_cfg())
    R.nope(args.cap_id)
    print(f"down-weighted {args.cap_id}")
    return 0


def cmd_stats(args) -> int:
    conn = db.connect()
    db.init(conn)
    by_kind = {r["kind"]: r["c"] for r in conn.execute(
        "SELECT kind, COUNT(*) c FROM capability WHERE enabled=1 GROUP BY kind")}
    by_source = {r["source"]: r["c"] for r in conn.execute(
        "SELECT source, COUNT(*) c FROM capability WHERE enabled=1 GROUP BY source")}
    decisions = conn.execute("SELECT tier, COUNT(*) c FROM decision GROUP BY tier").fetchall()
    recent = conn.execute(
        "SELECT cap_id, ema, n FROM prior ORDER BY ema DESC LIMIT 5").fetchall()
    top_inject = conn.execute(
        "SELECT id, name FROM capability WHERE enabled=1 ORDER BY priority DESC LIMIT 5").fetchall()
    out = {
        "capabilities": sum(by_kind.values()),
        "by_kind": by_kind,
        "by_source": by_source,
        "chunks": conn.execute("SELECT COUNT(*) c FROM chunk").fetchone()["c"],
        "vectors": conn.execute("SELECT COUNT(*) c FROM vector").fetchone()["c"],
        "decisions": {r["tier"]: r["c"] for r in decisions},
        "prior_top": {r["cap_id"]: round(r["ema"], 2) for r in recent},
        "size_mb": round(paths.db_path().stat().st_size / 1e6, 2) if paths.db_path().exists() else 0,
    }
    conn.close()
    if args.json:
        _print_json(out)
    else:
        print(f"capabilities: {out['capabilities']}  {out['by_kind']}")
        print(f"by source:    {out['by_source']}")
        print(f"chunks:       {out['chunks']}   vectors: {out['vectors']}")
        print(f"db size:      {out['size_mb']} MB")
        print(f"decisions:    {out['decisions'] or 'none yet'}")
        if out["prior_top"]:
            print(f"priors:       {out['prior_top']}")
    return 0


def cmd_setup_vector(args) -> int:
    """Create ~/.skr/venv with numpy + onnxruntime + tokenizers (optional tier)."""
    import shutil as _shutil
    venv = paths.skr_home() / "venv"
    paths.ensure_dirs()
    if not venv.exists():
        uv = _shutil.which("uv")
        if uv:
            rc = subprocess.call([uv, "venv", str(venv), "--python", sys.executable])
            if rc != 0:
                return rc
        else:
            import venv as _venv
            _venv.create(str(venv), with_pip=True)
    py = str(paths.venv_python()) if paths.venv_python() else (
        str(venv / ("Scripts/python.exe" if paths.IS_WIN else "bin/python")))
    uv = _shutil.which("uv")
    pkgs = ["numpy>=1.26,<3", "onnxruntime>=1.17,<2", "tokenizers>=0.19,<1"]
    if uv:
        rc = subprocess.call([uv, "pip", "install", "--python", py, *pkgs])
    else:
        rc = subprocess.call([py, "-m", "pip", "install", *pkgs])
    if rc != 0:
        print("dependency install failed", file=sys.stderr)
        return rc
    print(f"vector venv ready: {venv}")
    print("next: skr stop && skr ensure && skr models install && skr index --force --embed")
    return 0


def cmd_models(args) -> int:
    from . import embed, rerank
    if args.action == "list":
        for name, spec in embed.MODELS.items():
            inst = (paths.models_dir() / name.replace("/", "_") / "manifest.json").exists()
            print(f"{name:26} ~{spec['size_mb']} MB  embed   {'installed' if inst else 'not installed'}")
        for name, spec in rerank.MODELS.items():
            print(f"{name:26} ~{spec['size_mb']} MB  rerank  {'installed' if rerank.installed(name) else 'not installed'}")
        print(f"\nrerank mode: {rerank.rerank_mode(_cfg())} (route.rerank = auto | off | colbert | llm)")
        return 0
    if args.action == "install":
        if args.name in rerank.MODELS:
            d = rerank.install_model(args.name, log=print)
            print(f"installed rerank {args.name} -> {d}")
            print("no reindex needed; rerank starts on the next turn (route.rerank = auto)")
            return 0
        name = args.name or str(cfgmod.get(_cfg(), "route.embed_model", "multilingual-e5-small"))
        d = embed.install_model(name, log=print)
        print(f"installed {name} -> {d}")
        print("rebuild index with vectors: skr index --force --embed")
        return 0
    print("usage: skr models list | install [name]", file=sys.stderr)
    return 2


def cmd_eval(args) -> int:
    if args.action == "mine":
        n = evalmod.mine_golden(limit=args.limit, log=print)
        print(f"golden pairs: {n}")
        return 0
    res = evalmod.run_eval(log=None)
    _print_json(res)
    return 0


def cmd_wrap_codex(args) -> int:
    """Wrapper entry: route the prompt, then exec codex with context appended."""
    prompt = " ".join(args.prompt).strip()
    ctx = ""
    if prompt:
        try:
            R = router.Router(_cfg())
            d = R.route(prompt, sid=os.environ.get("SKR_SID") or "codex", client="codex", cwd=os.getcwd())
            ctx = d.get("context") or ""
        except Exception:
            ctx = ""
    final = prompt + ("\n\n" + ctx if ctx else "")
    cmd = ["codex"] + args.extra + ([final] if final else [])
    try:
        return subprocess.call(cmd)
    except FileNotFoundError:
        print(final or "", flush=True)
        return 0


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="skr", description="Skill Router Sidecar — local capability routing for AI agents")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="create ~/.skr and default config")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("index", help="scan skills + MCP and build the index")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--no-mcp", action="store_true")
    sp.add_argument("--embed", action="store_true", help="also compute embeddings (needs a model)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_index)

    sp = sub.add_parser("refresh", help="force rebuild index, verify generation, restore on failure")
    sp.add_argument("--no-mcp", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--allow-empty", action="store_true", help="allow an empty skill corpus")
    sp.add_argument("--allow-mcp-drop", action="store_true", help="allow MCP tools to drop to zero")
    sp.set_defaults(func=cmd_refresh)

    sp = sub.add_parser("library", help="compile skill/MCP cards into the library")
    sp.add_argument("action", nargs="?", default="build",
                    choices=["build", "export", "stats", "compile"])
    sp.add_argument("--only", choices=["changed", "all"], default="changed")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--no-mcp", action="store_true")
    sp.add_argument("--no-disk", action="store_true")
    sp.add_argument("--limit", type=int, default=0,
                    help="compile: 本次最多发多少张卡（默认 llm.max_cards_per_run）")
    sp.add_argument("--dry-run", action="store_true",
                    help="compile: 只打印将要发给谁，不调网")
    sp.add_argument("--revert", action="store_true",
                    help="compile: 把 LLM 卡退回规则卡")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_library)

    sp = sub.add_parser("route", help="route a prompt")
    sp.add_argument("prompt", nargs="+")
    sp.add_argument("--sid", default="")
    sp.add_argument("--client", default="cli")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--context-only", action="store_true")
    sp.add_argument("--explain", action="store_true", help="print match scores and gate reasons")
    sp.set_defaults(func=cmd_route)

    sp = sub.add_parser("serve", help="run the daemon in the foreground")
    sp.add_argument("--port", type=int, default=None)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("ensure", help="make sure the daemon is running")
    sp.set_defaults(func=cmd_ensure)

    sp = sub.add_parser("stop", help="stop the daemon")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("status", help="show daemon + index status")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("doctor", help="self-check")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--fix", action="store_true", help="migrate deprecated config keys")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("hook", help="hook entry point (reads stdin)")
    sp.add_argument("event", nargs="?", default="auto")
    sp.add_argument("target", nargs="?", default="claude")
    sp.set_defaults(func=cmd_hook)

    sp = sub.add_parser("install", help="install hook/wrapper for an agent")
    sp.add_argument("target", choices=["claude", "codex", "openbitfun"])
    sp.set_defaults(func=cmd_install)

    sp = sub.add_parser("uninstall", help="remove skr hooks")
    sp.add_argument("target", nargs="?", default="claude")
    sp.set_defaults(func=cmd_uninstall)

    sp = sub.add_parser("load", help="mark a capability as loaded (feedback)")
    sp.add_argument("cap_id")
    sp.add_argument("--sid", default="")
    sp.set_defaults(func=cmd_load)

    sp = sub.add_parser("nope", help="negative feedback for a capability")
    sp.add_argument("cap_id")
    sp.set_defaults(func=cmd_nope)

    sp = sub.add_parser("stats", help="index + usage statistics")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_stats)

    sp = sub.add_parser("setup-vector", help="create ~/.skr/venv with vector deps")
    sp.set_defaults(func=cmd_setup_vector)

    sp = sub.add_parser("models", help="manage optional embedding models")
    sp.add_argument("action", nargs="?", default="list")
    sp.add_argument("name", nargs="?", default=None)
    sp.set_defaults(func=cmd_models)

    sp = sub.add_parser("eval", help="golden-set evaluation")
    sp.add_argument("action", nargs="?", default="run")
    sp.add_argument("--limit", type=int, default=500)
    sp.set_defaults(func=cmd_eval)

    sp = sub.add_parser("wrap-codex", help=argparse.SUPPRESS)
    sp.add_argument("prompt", nargs="*")
    sp.add_argument("--", dest="sep", action="store_true")
    sp.set_defaults(func=cmd_wrap_codex, extra=[])

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
