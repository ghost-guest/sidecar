"""[INPUT]: 依赖 paths 的宿主路径与 Python 入口；依赖 hashlib/json/tomllib 处理 Codex 信任哈希与 TOML。
[OUTPUT]: 提供 Claude Code、Codex 与 OpenBitFun Hook 安装、卸载、状态检查、统一 hook_statuses schema 与 UTF-8 wrapper 生成。
[POS]: 客户端安装层，生成 hook.py 的命令入口并记录宿主 Hook 信任。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import time
import tomllib
from pathlib import Path

from . import paths

MARKER = "skr-hook-claude"
CODEX_MARKER = "skr-hook-codex"
OPENBITFUN_MARKER = "skr-hook-openbitfun"
CODEX_EVENT_LABELS = {
    "SessionStart": "session_start",
    "UserPromptSubmit": "user_prompt_submit",
    "PreToolUse": "pre_tool_use",
    "PostToolUse": "post_tool_use",
}
SRC_ROOT = str(Path(__file__).resolve().parent.parent)


# --------------------------------------------------------------------------
# wrapper scripts (~/.skr/bin)
# --------------------------------------------------------------------------

def write_wrappers() -> list[Path]:
    paths.ensure_dirs()
    written: list[Path] = []
    py = paths.python_exe()

    wrappers = (
        ("skr-hook-claude", "hook claude"),
        ("skr-hook-codex", "hook codex"),
        ("skr-hook-openbitfun", "hook openbitfun"),
        ("skr-codex", "wrap-codex"),
    )
    if paths.IS_WIN:
        for name, sub in wrappers:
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
        for name, sub in wrappers:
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


def _load_settings(p: Path, strict: bool = False) -> dict:
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        if strict:
            raise ValueError(f"cannot parse JSON: {p}")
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
# OpenBitFun (user-level hooks)
# --------------------------------------------------------------------------

def openbitfun_config_dir() -> Path:
    override = os.environ.get("OPENBITFUN_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if paths.IS_WIN:
        base = os.environ.get("APPDATA")
        root = Path(base) / "openbitfun" if base else paths.home() / "AppData" / "Roaming" / "openbitfun"
    elif paths.IS_MAC:
        root = paths.home() / "Library" / "Application Support" / "openbitfun"
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
        root = (Path(base) if base else paths.home() / ".config") / "openbitfun"
    return root / "config"


def openbitfun_hooks_path() -> Path:
    return openbitfun_config_dir() / "hooks.json"


def _openbitfun_ours(entry: dict) -> bool:
    if not isinstance(entry, dict):
        return False
    return any(
        OPENBITFUN_MARKER in str(h.get("command", "")) or MARKER in str(h.get("command", ""))
        for h in (entry.get("hooks") or [])
        if isinstance(h, dict)
    )


def _openbitfun_legacy(entry: dict) -> bool:
    if not isinstance(entry, dict):
        return False
    return any(
        MARKER in str(h.get("command", "")) and OPENBITFUN_MARKER not in str(h.get("command", ""))
        for h in (entry.get("hooks") or [])
        if isinstance(h, dict)
    )


def openbitfun_hook_entries() -> dict[str, dict]:
    """Hook definitions for %APPDATA%/openbitfun/config/hooks.json."""
    hook = str(paths.hook_entry("openbitfun"))
    cmd = lambda sub: f'"{hook}" {sub}'  # noqa: E731
    return {
        "UserPromptSubmit": {
            "hooks": [{"type": "command", "command": cmd("user-prompt")}],
        },
        "SessionStart": {
            "hooks": [{"type": "command", "command": cmd("session-start")}],
        },
        # OpenBitFun exposes Read and ExecCommand; no matcher keeps both covered.
        "PostToolUse": {
            "hooks": [{"type": "command", "command": cmd("post-tool")}],
        },
    }


def install_openbitfun() -> dict:
    write_wrappers()
    p = openbitfun_hooks_path()
    data = _load_settings(p, strict=True)
    hooks = data.setdefault("hooks", {})
    entries = openbitfun_hook_entries()
    installed = []
    for event, entry in entries.items():
        lst = [e for e in (hooks.get(event) or []) if not _openbitfun_ours(e)]
        lst.append(entry)
        hooks[event] = lst
        installed.append(event)
    _save_settings(p, data)
    return {"installed": installed, "hooks": str(p), "wrapper": str(paths.hook_entry("openbitfun"))}


def uninstall_openbitfun() -> dict:
    p = openbitfun_hooks_path()
    data = _load_settings(p)
    hooks = data.get("hooks") or {}
    removed = []
    for event in list(hooks.keys()):
        lst = hooks.get(event) or []
        new = [e for e in lst if not _openbitfun_ours(e)]
        if len(new) != len(lst):
            removed.append(event)
        if new:
            hooks[event] = new
        else:
            hooks.pop(event, None)
    if removed:
        _save_settings(p, data)
    return {"removed": removed, "hooks": str(p)}


def openbitfun_hook_status() -> dict:
    p = openbitfun_hooks_path()
    data = _load_settings(p)
    hooks = data.get("hooks") or {}
    present = []
    legacy = False
    for event, lst in hooks.items():
        for e in lst or []:
            if _openbitfun_ours(e):
                present.append(event)
                legacy = legacy or _openbitfun_legacy(e)
                break
    wrapper = paths.hook_entry("openbitfun")
    return {
        "hooks": str(p),
        "config_exists": p.exists(),
        "events": present,
        "legacy_claude_wrapper": legacy,
        "wrapper_exists": wrapper.exists(),
    }

# --------------------------------------------------------------------------
# Codex CLI / OpenBitFun acp:codex (hooks + wrapper)
# --------------------------------------------------------------------------

def codex_home() -> Path:
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser()
    return paths.home() / ".codex"


def codex_hooks_path() -> Path:
    return codex_home() / "hooks.json"


def codex_config_path() -> Path:
    return codex_home() / "config.toml"


def _codex_ours(entry: dict) -> bool:
    if not isinstance(entry, dict):
        return False
    return any(
        CODEX_MARKER in str(h.get("command", ""))
        for h in (entry.get("hooks") or [])
        if isinstance(h, dict)
    )


def codex_hook_entries() -> dict[str, dict]:
    """Hook definitions to append after existing ~/.codex/hooks.json entries."""
    hook = str(paths.hook_entry("codex"))
    cmd = lambda sub: f'"{hook}" {sub}'  # noqa: E731

    def _hook(sub: str) -> list[dict]:
        return [{"type": "command", "command": cmd(sub), "timeout": 15}]

    return {
        "UserPromptSubmit": {"hooks": _hook("user-prompt")},
        "SessionStart": {
            "matcher": "startup|resume|clear|compact",
            "hooks": _hook("session-start"),
        },
        "PostToolUse": {"matcher": "*", "hooks": _hook("post-tool")},
    }


def _codex_trust_hash(label: str, matcher, hook: dict) -> str:
    """Reproduce codex-rs config fingerprint version_for_toml."""
    obj = {
        "event_name": label,
        "hooks": [{
            "type": hook.get("type", "command"),
            "command": hook.get("command", ""),
            "timeout": hook.get("timeout", 600),
            "async": bool(hook.get("async", False)),
        }],
    }
    if matcher is not None:
        obj["matcher"] = matcher
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _codex_our_hooks(data: dict, hooks_path: str) -> list[dict]:
    out: list[dict] = []
    for event, groups in (data.get("hooks") or {}).items():
        label = CODEX_EVENT_LABELS.get(event)
        if not label:
            continue
        for gi, entry in enumerate(groups or []):
            if not isinstance(entry, dict):
                continue
            matcher = entry.get("matcher")
            for hi, hook in enumerate(entry.get("hooks") or []):
                if isinstance(hook, dict) and CODEX_MARKER in str(hook.get("command", "")):
                    out.append({
                        "event": event,
                        "key": f"{hooks_path}:{label}:{gi}:{hi}",
                        "trusted_hash": _codex_trust_hash(label, matcher, hook),
                    })
    return out


def _backup_file(p: Path) -> None:
    backup = p.with_name(p.name + ".skr-backup-" + time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(p, backup)


def _set_toml_section_value(text: str, section: str, key: str, value: str) -> str:
    header = f"[{section}]"
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        if text.strip():
            if not text.endswith("\n"):
                text += "\n"
            text += "\n"
        return text + f"{header}\n{key} = {value}\n"
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            end = i
            break
    replaced = False
    for i in range(start + 1, end):
        if lines[i].strip().startswith(key + " ") or lines[i].strip().startswith(key + "="):
            lines[i] = f"{key} = {value}"
            replaced = True
            break
    if not replaced:
        lines.insert(start + 1, f"{key} = {value}")
    out = "\n".join(lines)
    return out if out.endswith("\n") else out + "\n"


def _remove_toml_sections(text: str, keys: list[str]) -> str:
    headers = {f"[hooks.state.'{key}']" for key in keys}
    lines = text.split("\n")
    out: list[str] = []
    skip = False
    for line in lines:
        if line.strip().startswith("["):
            skip = line.strip() in headers
        if not skip:
            out.append(line)
    return "\n".join(out)


def _write_codex_trust(config_path: Path, updates: dict[str, str]) -> list[str]:
    old = config_path.read_bytes().decode("utf-8") if config_path.exists() else ""
    nl = "\r\n" if "\r\n" in old else "\n"
    text = old.replace("\r\n", "\n")
    for key, trusted_hash in updates.items():
        text = _set_toml_section_value(text, f"hooks.state.'{key}'", "trusted_hash", f'"{trusted_hash}"')
    parsed = tomllib.loads(text)
    state = parsed.get("hooks", {}).get("state", {})
    for key, trusted_hash in updates.items():
        actual = state.get(key, {}).get("trusted_hash")
        if actual != trusted_hash:
            raise ValueError(f"codex trust hash write failed for {key}")
    if config_path.exists():
        _backup_file(config_path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_name(config_path.name + ".skr.tmp")
    tmp.write_bytes(text.replace("\n", nl).encode("utf-8"))
    tmp.replace(config_path)
    return list(updates)


def _remove_codex_trust(config_path: Path, keys: list[str]) -> list[str]:
    if not keys or not config_path.exists():
        return []
    old = config_path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in old else "\n"
    text = old.replace("\r\n", "\n")
    new_text = _remove_toml_sections(text, keys)
    if new_text == text:
        return []
    tomllib.loads(new_text)
    _backup_file(config_path)
    tmp = config_path.with_name(config_path.name + ".skr.tmp")
    tmp.write_bytes(new_text.replace("\n", nl).encode("utf-8"))
    tmp.replace(config_path)
    return keys


def install_codex() -> dict:
    write_wrappers()
    hooks_p = codex_hooks_path()
    config_p = codex_config_path()
    data = _load_settings(hooks_p, strict=True)
    hooks = data.setdefault("hooks", {})
    entries = codex_hook_entries()
    installed = []
    for event, entry in entries.items():
        existing = list(hooks.get(event) or [])
        merged = []
        placed = False
        for item in existing:
            if _codex_ours(item):
                if not placed:
                    merged.append(entry)
                    placed = True
                continue
            merged.append(item)
        if not placed:
            merged.append(entry)
        hooks[event] = merged
        installed.append(event)
    our = _codex_our_hooks(data, str(hooks_p))
    trust_updates = {item["key"]: item["trusted_hash"] for item in our}
    _write_codex_trust(config_p, trust_updates)
    _save_settings(hooks_p, data)
    wrapper = paths.bin_dir() / ("skr-codex.cmd" if paths.IS_WIN else "skr-codex")
    return {
        "installed": installed,
        "hooks": str(hooks_p),
        "config": str(config_p),
        "trusted": sorted(trust_updates),
        "wrapper": str(wrapper),
        "usage": f'"{wrapper}" "your prompt here"',
    }


def uninstall_codex() -> dict:
    hooks_p = codex_hooks_path()
    config_p = codex_config_path()
    data = _load_settings(hooks_p, strict=True)
    before = _codex_our_hooks(data, str(hooks_p))
    hooks = data.get("hooks") or {}
    removed: list[str] = []
    for event in list(hooks.keys()):
        lst = hooks.get(event) or []
        new = [e for e in lst if not _codex_ours(e)]
        if len(new) != len(lst):
            removed.append(event)
        if new:
            hooks[event] = new
        else:
            hooks.pop(event, None)
    if removed:
        _save_settings(hooks_p, data)
    removed_trust = _remove_codex_trust(config_p, [item["key"] for item in before])
    return {
        "removed": removed,
        "removed_trust": removed_trust,
        "hooks": str(hooks_p),
        "config": str(config_p),
    }


def codex_hook_status() -> dict:
    hooks_p = codex_hooks_path()
    config_p = codex_config_path()
    data = _load_settings(hooks_p)
    our = _codex_our_hooks(data, str(hooks_p))
    events = []
    for item in our:
        if item["event"] not in events:
            events.append(item["event"])
    trust: dict[str, bool] = {}
    try:
        cfg = tomllib.loads(config_p.read_text(encoding="utf-8")) if config_p.exists() else {}
        state = cfg.get("hooks", {}).get("state", {})
        for item in our:
            stored = state.get(item["key"], {}).get("trusted_hash")
            trust[item["key"]] = stored == item["trusted_hash"]
    except Exception:
        trust = {item["key"]: False for item in our}
    wrapper = paths.hook_entry("codex")
    return {
        "hooks": str(hooks_p),
        "config": str(config_p),
        "events": events,
        "trusted": bool(our) and all(trust.values()),
        "trust": trust,
        "wrapper_exists": wrapper.exists(),
    }


def _normalized_hook_status(
    client: str,
    raw: dict,
    *,
    needs_upgrade: bool = False,
    trusted: bool | None = None,
) -> dict:
    path = str(raw.get("hooks") or raw.get("settings") or "")
    events = list(raw.get("events") or [])
    installed = bool(events)
    wrapper_exists = bool(raw.get("wrapper_exists"))
    config_exists = (
        bool(raw["config_exists"])
        if "config_exists" in raw
        else bool(path and Path(path).exists())
    )
    issues: list[str] = []
    if not installed:
        issues.append("not_installed")
    if installed and not wrapper_exists:
        issues.append("wrapper_missing")
    if needs_upgrade:
        issues.append("legacy_wrapper")
    if installed and trusted is False:
        issues.append("untrusted")
    return {
        "client": client,
        "hooks": path,
        "config": str(raw.get("config") or ""),
        "config_exists": config_exists,
        "events": events,
        "installed": installed,
        "wrapper_exists": wrapper_exists,
        "trusted": trusted,
        "needs_upgrade": bool(needs_upgrade),
        "healthy": installed and wrapper_exists and not needs_upgrade and trusted is not False,
        "issues": issues,
    }


def hook_statuses() -> dict[str, dict]:
    """One diagnostic schema for every user-level hook target."""
    claude = claude_hook_status()
    codex = codex_hook_status()
    openbitfun = openbitfun_hook_status()
    return {
        "claude-code": _normalized_hook_status("claude-code", claude),
        "codex": _normalized_hook_status(
            "codex",
            codex,
            trusted=bool(codex.get("trusted")) if codex.get("events") else None,
        ),
        "openbitfun": _normalized_hook_status(
            "openbitfun",
            openbitfun,
            needs_upgrade=bool(openbitfun.get("legacy_claude_wrapper")),
        ),
    }
