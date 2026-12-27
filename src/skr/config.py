"""[INPUT]: 依赖 tomllib 与 paths 用户配置路径。
[OUTPUT]: 提供配置合并、资源档位、路由阈值、[llm] 编译档单一配置来源与旧 route.llm_* 迁移。
[POS]: 配置层，为索引、路由与 LLM 编译提供运行参数。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import copy
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

from . import paths

DEFAULTS: dict[str, Any] = {
    "core": {
        "port": 47821,
        "log_level": "info",
        "clients": ["claude-code", "codex", "openbitfun"],
    },
    "footprint": {
        "tier": "auto",          # auto | lean | standard | strong
        "threads": 2,
        "max_chunks": 4000,
    },
    "daemon": {
        "poll_seconds": 30,
        "idle_unload_min": 10,
        "request_timeout_ms": 250,
    },
    "route": {
        "embed_model": "multilingual-e5-small",
        "rerank": "off",          # off | auto(装了就用) | colbert | llm
        "rerank_margin": 0.02,    # 只有 top1/top2 分差小于此值才精排
        "rerank_topk": 10,
        "inject_threshold": 0.72,
        "hint_threshold": 0.55,
        "max_inject_skills": 2,
        "max_inject_tokens": 400,
        "drift_threshold": 0.35,
        "cache_ttl_min": 45,
        "cache_max": 2000,
        "bm25_calibration": 10.0,
        "sticky_reminder_every": 10,
    },
    # LLM 编译档的唯一配置来源。默认 inherit：跟随宿主主模型（ANTHROPIC_* /
    # OPENAI_* / ~/.claude/settings.json / ~/.codex/config.toml）。
    # key 永不落盘：只从环境变量 SKR_LLM_API_KEY（或宿主环境）读取。
    "llm": {
        "mode": "inherit",          # inherit | custom | off
        "endpoint": "",             # custom 必填；OpenAI 或 Anthropic 兼容地址
        "model": "",
        "api": "auto",              # auto | openai | anthropic
        "timeout_ms": 20000,
        "max_cards_per_run": 40,
        "prompt_version": "llm-card-v1",
    },
    "sources": {
        "skills": [],
        "mcp_configs": [],
        "mcp_enabled": True,
        "mcp_timeout_s": 3,
    },
    "privacy": {
        "store_prompts": False,
        "redact_patterns": ["sk-", "ghp_", "password", "token"],
    },
    "clients": {
        "claude-code": {"enabled": True, "tier_bias": 0.0},
        "codex": {"enabled": True, "mode": "wrapper"},
        "openbitfun": {"enabled": True, "tier_bias": 0.0},
        "cli": {"enabled": True, "tier_bias": 0.0},
    },
}


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load() -> dict[str, Any]:
    data: dict[str, Any] = {}
    p = paths.config_path()
    if p.exists():
        try:
            with open(p, "rb") as f:
                data = tomllib.load(f)
        except Exception as exc:  # broken config must never take the router down
            print(f"[skr] config parse error ({p}): {exc}", file=sys.stderr)
            data = {}
    cfg = _deep_merge(DEFAULTS, data)
    cfg["_path"] = str(p)
    return cfg


def get(cfg: dict, dotted: str, default: Any = None) -> Any:
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


# --------------------------------------------------------------------------
# [llm] — 编译档的单一配置来源
# --------------------------------------------------------------------------

LLM_MODES = ("inherit", "custom", "off")
LLM_APIS = ("auto", "openai", "anthropic")
# 旧旋钮：已废弃，仅用于 `skr doctor` 提示迁移；代码里不再有读取点。
LEGACY_LLM_KEYS = ("llm_endpoint", "llm_model", "llm_timeout_ms")


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def llm_config(cfg: dict) -> dict[str, Any]:
    """归一化后的 `[llm]` 段。全代码库只从这里读编译档配置。"""
    raw = (cfg or {}).get("llm") or {}
    mode = str(raw.get("mode") or "inherit").strip().lower()
    if mode not in LLM_MODES:
        mode = "inherit"
    api = str(raw.get("api") or "auto").strip().lower()
    if api not in LLM_APIS:
        api = "auto"
    return {
        "mode": mode,
        "endpoint": str(raw.get("endpoint") or "").strip(),
        "model": str(raw.get("model") or "").strip(),
        "api": api,
        "timeout_ms": _int(raw.get("timeout_ms"), 20000),
        "max_cards_per_run": _int(raw.get("max_cards_per_run"), 40),
        "prompt_version": str(raw.get("prompt_version") or "llm-card-v1"),
    }


def legacy_llm_keys(cfg: dict) -> list[str]:
    """用户 config.toml 里残留的旧 `route.llm_*` 键（只用于提示迁移）。"""
    route = (cfg or {}).get("route") or {}
    return [f"route.{key}" for key in LEGACY_LLM_KEYS if key in route]


LEGACY_LLM_TARGETS = {
    "llm_endpoint": "endpoint",
    "llm_model": "model",
    "llm_timeout_ms": "timeout_ms",
}


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def _migrate_llm_text(text: str, legacy: list[str], updates: dict[str, Any]) -> str:
    """Remove legacy route.llm_* lines and write updates into [llm]."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    section = ""
    for line in lines:
        m = re.match(r"^\s*\[([^\]]+)\]\s*(#.*)?$", line)
        if m:
            section = m.group(1).strip()
            kept.append(line)
            continue
        if section == "route":
            km = re.match(r"^\s*([A-Za-z0-9_]+)\s*=", line)
            if km and km.group(1) in legacy:
                continue
        if not section and re.match(
            r"^\s*route\.(llm_endpoint|llm_model|llm_timeout_ms)\s*=", line
        ):
            continue
        kept.append(line)
    if not updates:
        return "".join(kept)

    pending = dict(updates)
    out: list[str] = []
    section = ""
    llm_found = False
    for line in kept:
        m = re.match(r"^\s*\[([^\]]+)\]\s*(#.*)?$", line)
        if m:
            if section == "llm" and pending:
                if out and not out[-1].endswith(("\n", "\r")):
                    out[-1] += nl
                out.extend(f"{k} = {_toml(v)}{nl}" for k, v in pending.items())
                pending.clear()
            section = m.group(1).strip()
            if section == "llm":
                llm_found = True
            out.append(line)
            continue
        if section == "llm":
            km = re.match(r"^\s*([A-Za-z0-9_]+)\s*=", line)
            if km and km.group(1) in pending:
                key = km.group(1)
                ending = line[len(line.rstrip("\r\n")):] or nl
                out.append(f"{key} = {_toml(pending.pop(key))}{ending}")
                continue
        out.append(line)
    if not llm_found:
        if out and not out[-1].endswith(("\n", "\r")):
            out[-1] += nl
        if out and out[-1].strip():
            out.append(nl)
        out.append(f"[llm]{nl}")
        out.extend(f"{k} = {_toml(v)}{nl}" for k, v in pending.items())
    elif pending:
        if out and not out[-1].endswith(("\n", "\r")):
            out[-1] += nl
        out.extend(f"{k} = {_toml(v)}{nl}" for k, v in pending.items())
    return "".join(out)


def migrate_legacy_llm(path: Path | None = None) -> dict[str, Any]:
    """Migrate deprecated `route.llm_*` keys into `[llm]` in place."""
    p = path or paths.config_path()
    if not p.exists():
        return {"migrated": [], "updates": {}, "path": str(p)}
    try:
        with open(p, "rb") as f:
            raw = tomllib.load(f)
    except Exception as exc:
        raise ValueError(f"cannot parse config {p}: {exc}") from exc
    route = raw.get("route") or {}
    legacy = [key for key in LEGACY_LLM_KEYS if key in route]
    if not legacy:
        return {"migrated": [], "updates": {}, "path": str(p)}
    llm = raw.get("llm") or {}
    updates: dict[str, Any] = {}
    for key in legacy:
        target = LEGACY_LLM_TARGETS[key]
        value = route.get(key)
        if target in llm or value in ("", None):
            continue
        updates[target] = _int(value, 20000) if target == "timeout_ms" else str(value)
    if "mode" not in llm:
        if "endpoint" in updates or "model" in updates:
            updates["mode"] = "custom"
        elif not llm:
            updates["mode"] = "inherit"
    with open(p, "r", encoding="utf-8", newline="") as f:
        text = f.read()
    _atomic_write(p, _migrate_llm_text(text, legacy, updates))
    return {"migrated": [f"route.{k}" for k in legacy], "updates": updates, "path": str(p)}


# --------------------------------------------------------------------------
# footprint tiers
# --------------------------------------------------------------------------

def total_memory_gb() -> float:
    """Physical RAM in GB, cross-platform, best effort. 0.0 if unknown."""
    try:
        if sys.platform == "darwin":
            import subprocess
            out = subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2
            ).stdout.strip()
            return int(out) / (1024 ** 3)
        if os.name == "nt":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return stat.ullTotalPhys / (1024 ** 3)
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / (1024 ** 2)
    except Exception:
        pass
    return 0.0


def detect_tier(cfg: dict) -> str:
    """Resolve footprint.tier=auto against physical memory."""
    want = str(get(cfg, "footprint.tier", "auto") or "auto").lower()
    if want in ("lean", "standard", "strong"):
        return want
    gb = total_memory_gb()
    if gb <= 0:
        return "lean"  # unknown hardware: stay cheap
    # measured: standard tier (e5-small int8) peaks around 600 MB RSS, so we
    # only enable it on machines where that is comfortable.
    if gb < 12:
        return "lean"
    if gb <= 24:
        return "standard"
    return "strong"


def vector_enabled(cfg: dict) -> bool:
    """Vectors need the optional deps AND a downloaded model."""
    tier = detect_tier(cfg)
    if tier == "lean":
        return False
    name = str(get(cfg, "route.embed_model", "multilingual-e5-small"))
    return (paths.models_dir() / name.replace("/", "_") / "manifest.json").exists()


# --------------------------------------------------------------------------
# writing (used by `skr init`)
# --------------------------------------------------------------------------


def dumps(cfg: dict) -> str:
    lines: list[str] = []

    def emit(prefix: str, d: dict) -> None:
        scalars = {k: v for k, v in d.items() if not isinstance(v, dict)}
        tables = {k: v for k, v in d.items() if isinstance(v, dict)}
        if prefix:
            lines.append("")
            lines.append(f"[{prefix}]")
        for k, v in scalars.items():
            lines.append(f"{k} = {_toml(v)}")
        for k, v in tables.items():
            emit(f"{prefix}.{k}" if prefix else k, v)

    emit("", {k: v for k, v in cfg.items() if not k.startswith("_")})
    return "\n".join(lines) + "\n"


def _toml(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def init_config(force: bool = False) -> Path:
    paths.ensure_dirs()
    p = paths.config_path()
    if p.exists() and not force:
        return p
    cfg = copy.deepcopy(DEFAULTS)
    p.write_text(dumps(cfg), encoding="utf-8")
    return p
