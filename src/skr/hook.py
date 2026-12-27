"""[INPUT]: 依赖 daemon、Router、indexer、paths 和宿主事件。
[OUTPUT]: 提供三类生命周期事件的 JSON 处理，并识别 Codex Shell 读取技能文件的反馈。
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


_SHELL_TOOLS = {"bash", "shell", "shell_command", "exec_command", "execcommand", "unified_exec", "local_shell"}
_READ_MARKERS = ("get-content", "cat ", "type ", "gc ", "more ", "less ", "head ", "tail ", "sed ", "awk ")


def _norm_cmd_text(s: str) -> str:
    text = s.replace("\\", "/")
    return text.casefold() if paths.IS_WIN else text


def _command_reads_skill(command: str) -> bool:
    low = command.lower()
    if "skill.md" not in low:
        return False
    return any(marker in low for marker in _READ_MARKERS)


def _post_tool(payload: dict, state, cfg: dict) -> dict:
    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(ti, dict):
        ti = {}
    tl = tool.lower()
    direct = ""
    command = ""
    if tl in ("read", "view", "read_file", "readfile"):
        direct = str(ti.get("file_path") or ti.get("path") or ti.get("filePath") or "")
    elif tl in _SHELL_TOOLS:
        raw_cmd = ti.get("command") or ti.get("cmd") or ""
        command = raw_cmd if isinstance(raw_cmd, str) else str(raw_cmd)
        if not _command_reads_skill(command):
            return {}
    else:
        return {}
    if not direct and not command:
        return {}
    sid = _sid(payload)
    try:
        with state.lock:
            rows = state.conn.execute(
                "SELECT id, paths FROM capability WHERE enabled=1 AND model_invocable=1"
            ).fetchall()
            target = os.path.normcase(os.path.realpath(direct)) if direct else ""
            cmd_norm = _norm_cmd_text(command) if command else ""
            for r in rows:
                try:
                    ps = json.loads(r["paths"] or "[]")
                except Exception:
                    ps = []
                matched = False
                for p in ps:
                    if target and target == os.path.normcase(os.path.realpath(p)):
                        matched = True
                        break
                    if cmd_norm and (
                        _norm_cmd_text(p) in cmd_norm
                        or _norm_cmd_text(os.path.realpath(p)) in cmd_norm
                    ):
                        matched = True
                        break
                if matched:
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


def run_cli(event: str = "auto", client: str | None = None) -> int:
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
    if client and not payload.get("client"):
        payload["client"] = client

    out: dict | None = None
    # fast path: ask the daemon (which already has a warm router)
    info = daemon.read_daemon_info()
    if info:
        out = daemon.http_json(
            f"http://127.0.0.1:{info['port']}/hook/claude",
            payload,
            token=info.get("token", ""),
            timeout=3.0,
        )
    if out is None:
        try:
            out = handle_payload(payload, state=None)
        except Exception:
            out = {}
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()
    return 0
