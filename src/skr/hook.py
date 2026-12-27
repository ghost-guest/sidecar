"""[INPUT]: 依赖 daemon、Router、indexer 和宿主事件。
[OUTPUT]: 提供三类生命周期事件的 JSON 处理。
[POS]: Hook 边界，将真实读取反馈送入会话状态。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import os
import sys
import threading
import uuid

from . import config as cfgmod
from . import daemon, db, indexer, paths, router as routermod, textutil


class _LocalState:
    """Minimal stand-in for daemon.State when running in-process."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.conn = db.connect()
        db.init(self.conn)
        self.router = routermod.Router(cfg, self.conn)
        self.lock = threading.RLock()


def _sid(payload: dict) -> str:
    sid = payload.get("session_id") or payload.get("sessionId")
    if sid:
        return str(sid)
    # 宿主未提供会话标识时按独立请求处理，避免同目录会话串扰。
    return "stateless:" + uuid.uuid4().hex


def _user_prompt(payload: dict, state, cfg: dict) -> dict:
    prompt = payload.get("prompt") or payload.get("user_prompt") or ""
    if not prompt.strip():
        return {}
    sid = _sid(payload)
    cwd = payload.get("cwd") or ""
    client = payload.get("client") or "claude-code"
    with state.lock:
        d = state.router.route(prompt, sid=sid, client=client, cwd=cwd)
    ctx = d.get("context") or ""
    if not ctx:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": ctx,
        }
    }


def _session_start(payload: dict, state, cfg: dict) -> dict:
    # cheap incremental refresh; build() short-circuits when nothing changed
    try:
        with state.lock:
            stats = indexer.build(state.conn, cfg)
            if stats.get("changed"):
                state.router.invalidate()
    except Exception:
        pass
    return {}


def _post_tool(payload: dict, state, cfg: dict) -> dict:
    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    if tool.lower() not in ("read", "view", "read_file", "readfile"):
        return {}
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    path = ti.get("file_path") or ti.get("path") or ti.get("filePath") or ""
    if not path:
        return {}
    sid = _sid(payload)
    try:
        with state.lock:
            rows = state.conn.execute(
                "SELECT id, paths FROM capability WHERE enabled=1 AND model_invocable=1"
            ).fetchall()
            for r in rows:
                try:
                    ps = json.loads(r["paths"] or "[]")
                except Exception:
                    ps = []
                if os.path.normcase(os.path.realpath(path)) in {
                    os.path.normcase(os.path.realpath(p)) for p in ps
                }:
                    state.router.mark_loaded(sid, r["id"])
                    break
    except Exception:
        pass
    return {}


def handle_payload(payload: dict, state=None) -> dict:
    cfg = state.cfg if state is not None else cfgmod.load()
    if state is None:
        state = _LocalState(cfg)
    event = (
        payload.get("hook_event_name")
        or payload.get("hookEventName")
        or payload.get("event")
        or "UserPromptSubmit"
    )
    ev = str(event).lower()
    try:
        if ev in ("userpromptsubmit", "user_prompt_submit"):
            return _user_prompt(payload, state, cfg)
        if ev in ("sessionstart", "session_start"):
            return _session_start(payload, state, cfg)
        if ev in ("posttooluse", "post_tool_use"):
            return _post_tool(payload, state, cfg)
    except Exception as exc:  # never break the host agent
        print(f"[skr] hook error: {exc}", file=sys.stderr)
    return {}


def run_cli(event: str = "auto") -> int:
    # Windows consoles default to cp936/cp1252: the hook JSON is UTF-8 both ways
    # (the .cmd wrapper also passes -X utf8; this keeps direct calls safe).
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}
    if event and event != "auto":
        payload["hook_event_name"] = event

    out: dict | None = None
    # fast path: ask the daemon (which already has a warm router)
    info = daemon.read_daemon_info()
    if info:
        out = daemon.http_json(
            f"http://127.0.0.1:{info['port']}/hook/claude",
            payload,
            token=info.get("token", ""),
            timeout=0.8,
        )
    if out is None:
        try:
            out = handle_payload(payload, state=None)
        except Exception:
            out = {}
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()
    return 0
