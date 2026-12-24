"""[INPUT]: 依赖 paths 的宿主路径与 Python 入口。
[OUTPUT]: 提供客户端 Hook 安装和 UTF-8 wrapper 生成。
[POS]: 客户端安装层，生成 hook.py 的命令入口。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

from . import paths

MARKER = "skr-hook-claude"
SRC_ROOT = str(Path(__file__).resolve().parent.parent)


# --------------------------------------------------------------------------
# wrapper scripts (~/.skr/bin)
# --------------------------------------------------------------------------

def write_wrappers() -> list[Path]:
    paths.ensure_dirs()
    written: list[Path] = []
    py = paths.python_exe()

    if paths.IS_WIN:
        for name, sub in (("skr-hook-claude", "hook claude"), ("skr-codex", "wrap-codex")):
            p = paths.bin_dir() / (name + ".cmd")
            p.write_text(
                "@echo off\r\n"
                "setlocal\r\n"
                f'set "PYTHONPATH={SRC_ROOT};%PYTHONPATH%"\r\n'
                f'"{py}" -X utf8 -m skr {sub} %*\r\n',
                encoding="utf-8", newline="",
            )
            written.append(p)
    else:
        for name, sub in (("skr-hook-claude", "hook claude"), ("skr-codex", "wrap-codex")):
            p = paths.bin_dir() / name
            p.write_text(
                "#!/bin/sh\n"
                f'PYTHONPATH="{SRC_ROOT}${{PYTHONPATH:+:$PYTHONPATH}}" \\\n'
                f'  exec "{py}" -m skr {sub} "$@"\n',
                encoding="utf-8",
            )
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            written.append(p)
    return written


# --------------------------------------------------------------------------
# Claude Code
# --------------------------------------------------------------------------

def claude_settings_path() -> Path:
    override = os.environ.get("SKR_CLAUDE_SETTINGS")
    if override:
        return Path(override).expanduser()
    return paths.home() / ".claude" / "settings.json"


def _ours(entry: dict) -> bool:
    for h in entry.get("hooks", []) or []:
        if MARKER in str(h.get("command", "")):
            return True
    return False


def _load_settings(p: Path) -> dict:
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_settings(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    backup = p.with_name(p.name + ".skr-backup-" + time.strftime("%Y%m%d-%H%M%S"))
    if p.exists():
        shutil.copy2(p, backup)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def claude_hook_entries() -> dict[str, dict]:
    """Hook definitions to register in ~/.claude/settings.json."""
    if paths.IS_WIN:
        hook = str(paths.bin_dir() / "skr-hook-claude.cmd").replace("\\", "\\\\")
        cmd = lambda sub: f'"{hook}" {sub}'  # noqa: E731
    else:
        hook = str(paths.bin_dir() / "skr-hook-claude")
        cmd = lambda sub: f'"{hook}" {sub}'  # noqa: E731
    return {
        "UserPromptSubmit": {
            "hooks": [{"type": "command", "command": cmd("user-prompt")}],
        },
        "SessionStart": {
            "hooks": [{"type": "command", "command": cmd("session-start")}],
        },
        "PostToolUse": {
            "matcher": "Read",
            "hooks": [{"type": "command", "command": cmd("post-tool")}],
        },
    }


def install_claude() -> dict:
    write_wrappers()
    p = claude_settings_path()
    data = _load_settings(p)
    hooks = data.setdefault("hooks", {})
    entries = claude_hook_entries()
    added = []
    for event, entry in entries.items():
        lst = hooks.get(event) or []
        lst = [e for e in lst if not _ours(e)]
        lst.append(entry)
        hooks[event] = lst
        added.append(event)
    _save_settings(p, data)
    return {"installed": added, "settings": str(p)}


def uninstall_claude() -> dict:
    p = claude_settings_path()
    data = _load_settings(p)
    hooks = data.get("hooks") or {}
    removed = []
    for event in list(hooks.keys()):
        lst = hooks.get(event) or []
        new = [e for e in lst if not _ours(e)]
        if len(new) != len(lst):
            removed.append(event)
        if new:
            hooks[event] = new
        else:
            hooks.pop(event, None)
    _save_settings(p, data)
    return {"removed": removed, "settings": str(p)}


def claude_hook_status() -> dict:
    p = claude_settings_path()
    data = _load_settings(p)
    hooks = data.get("hooks") or {}
    present = []
    for event, lst in hooks.items():
        for e in lst or []:
            if _ours(e):
                present.append(event)
                break
    wrapper = paths.bin_dir() / ("skr-hook-claude.cmd" if paths.IS_WIN else "skr-hook-claude")
    return {"settings": str(p), "events": present, "wrapper_exists": wrapper.exists()}


# --------------------------------------------------------------------------
# Codex CLI (wrapper mode)
# --------------------------------------------------------------------------

def install_codex() -> dict:
    write_wrappers()
    wrapper = paths.bin_dir() / ("skr-codex.cmd" if paths.IS_WIN else "skr-codex")
    return {"wrapper": str(wrapper), "usage": f'"{wrapper}" "your prompt here"'}
