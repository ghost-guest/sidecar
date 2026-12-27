"""[INPUT]: 依赖 SKILL.md、MCP 配置及标准库。
[OUTPUT]: 提供能力卡、完整 Skill 分块与 MCP 探测结果。
[POS]: 发现层，为 indexer 提供统一能力表示。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths, scope, textutil


@dataclass
class Card:
    id: str
    kind: str = "skill"
    name: str = ""
    summary: str = ""
    triggers: list[str] = field(default_factory=list)
    body_digest: str = ""
    load_spec: dict = field(default_factory=dict)
    source: str = ""
    paths: list[str] = field(default_factory=list)
    content_hash: str = ""
    tokens: int = 0
    agents: list[str] = field(default_factory=lambda: ["*"])
    model_invocable: int = 1
    priority: int = 0
    mtime: float = 0.0
    chunks: list[str] = field(default_factory=list)
    scope_contract: dict = field(default_factory=dict)
    # 编译层需要的原文与 MCP 字段；不参与评分，只用于生成卡片。
    description: str = ""
    body: str = ""
    raw: str = ""
    server: str = ""
    params_required: list[str] = field(default_factory=list)


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-", name.strip().lower()).strip("-")
    return s or "unnamed"


# --------------------------------------------------------------------------
# skills
# --------------------------------------------------------------------------

def iter_skill_files(roots: list[tuple[Path, int, str]], max_depth: int = 5):
    """Yield (SKILL.md path, priority, source).

    Follows symlinks (skill managers symlink every skill into the folder) with
    cycle protection, and skips disabled skills (`.disabled` suffix).
    """
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache"}
    found: list[tuple[Path, int, str]] = []
    for root, prio, source in roots:
        if not root.exists():
            continue
        root_depth = len(root.parts)
        visited: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
            real = os.path.realpath(dirpath)
            if real in visited:
                dirnames[:] = []
                continue
            visited.add(real)
            depth = len(Path(dirpath).parts) - root_depth
            dirnames[:] = [
                d for d in dirnames
                if d not in skip_dirs and not d.startswith(".") and not d.endswith(".disabled")
            ]
            if depth >= max_depth:
                dirnames[:] = []
            if "SKILL.md" in filenames:
                found.append((Path(dirpath) / "SKILL.md", prio, source))
    return found


def _first_sentence(text: str, limit: int = 160) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if len(t) <= limit:
        return t
    cut = re.split(r"(?<=[.!?。！？])\s", t, maxsplit=1)[0]
    if len(cut) <= limit:
        return cut
    return t[: limit - 1].rstrip() + "…"


def card_from_skill(path: Path, priority: int, source: str) -> Card | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None
    if not raw.strip():
        return None
    fm, body = textutil.split_frontmatter(raw)

    name = str(fm.get("name") or path.parent.name).strip()
    desc = str(fm.get("description") or "").strip()

    model_invocable = 1
    if fm.get("disable-model-invocation") is True or str(
        fm.get("disable-model-invocation")
    ).lower() in ("true", "yes", "1"):
        model_invocable = 0

    digest = textutil.body_digest(body)
    hs = textutil.headings(body)

    triggers: list[str] = []
    # name tokens + heading keywords + explicit tags
    for t in [name.replace("-", " "), desc[:200], " ".join(hs[:12])]:
        for tok in textutil.query_tokens(t):
            if tok not in triggers:
                triggers.append(tok)
    for tag in fm.get("tags") or []:
        triggers.append(str(tag))
    for extra in fm.get("triggers") or [] if isinstance(fm.get("triggers"), list) else []:
        triggers.append(str(extra))

    summary = _first_sentence(desc) or name

    # 第 0 块提供适用范围证据，正文完整分块保留。
    contract = scope.extract(desc, body, name)
    metadata = fm.get("metadata") or {}
    if isinstance(metadata, dict) and metadata.get("category") in {"framework", "platform", "language", "tool"}:
        technologies = re.findall(r"\b[A-Z][A-Za-z0-9]*(?:\.[A-Za-z]+)*\b", desc)
        technologies = [term for term in technologies if term not in {"Develops", "Builds", "Covers", "Use"}]
        if technologies:
            contract["requirements"].append({"kind": "technology", "any": technologies,
                                              "evidence": contract["evidence"][0]})
    chunks: list[str] = [f"{name}: {contract['positive']}".strip()]
    for c in textutil.chunk_body(body):
        chunks.append(f"{name} — {c}")
    frontmatter = raw[:-len(body)] if body else raw
    chunks.extend(textutil.chunk_body(frontmatter))

    load_spec = {
        "type": "read",
        "path": str(path),
        "hint": f"Read {path}",
        "client": "claude-code",
    }
    # codex/others read the same SKILL.md

    return Card(
        id="skill:" + slug(name),
        kind="skill",
        name=name,
        summary=summary,
        triggers=triggers[:60],
        body_digest=digest,
        load_spec=load_spec,
        source=source,
        paths=[str(path)],
        content_hash=textutil.sha1(raw),
        tokens=textutil.approx_tokens(body),
        agents=["*"],
        model_invocable=model_invocable,
        priority=priority,
        mtime=path.stat().st_mtime if path.exists() else 0.0,
        chunks=chunks,
        scope_contract=contract,
        description=desc,
        body=body,
        raw=raw,
    )


def scan_skills(roots: list[tuple[Path, int, str]]) -> list[Card]:
    """Scan all skill roots; higher priority source wins on name collision."""
    files = iter_skill_files(roots)
    files.sort(key=lambda f: (-f[1], str(f[0])))
    chosen: dict[str, Card] = {}
    for path, prio, source in files:
        card = card_from_skill(path, prio, source)
        if card is None:
            continue
        existing = chosen.get(card.id)
        if existing is None:
            chosen[card.id] = card
        else:
            # same skill name from a lower-priority source: keep as alternate path
            if card.content_hash != existing.content_hash:
                existing.paths.append(str(path))
                existing.paths.extend(card.paths)
                existing.paths = sorted(set(existing.paths))
    return list(chosen.values())


# --------------------------------------------------------------------------
# MCP
# --------------------------------------------------------------------------

def load_mcp_servers(config_paths: list[Path]) -> dict[str, dict]:
    """Read MCP server definitions from json configs.

    Returns {server_name: {"command":..., "args": [...], "env": {...},
                           "cwd":..., "key": config_path}}
    """
    servers: dict[str, dict] = {}
    for cp in config_paths:
        if not cp.exists():
            continue
        try:
            data = json.loads(cp.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        for name, entry in (data.get("mcpServers") or {}).items():
            if not isinstance(entry, dict):
                continue
            servers.setdefault(
                name,
                {
                    "command": entry.get("command", ""),
                    "args": entry.get("args", []) or [],
                    "env": entry.get("env", {}) or {},
                    "cwd": entry.get("cwd"),
                    "key": f"{cp}::{name}",
                },
            )
        # project-scoped servers in ~/.claude.json
        for proj in (data.get("projects") or {}).values():
            for name, entry in (proj.get("mcpServers") or {}).items():
                if isinstance(entry, dict):
                    servers.setdefault(
                        name,
                        {
                            "command": entry.get("command", ""),
                            "args": entry.get("args", []) or [],
                            "env": entry.get("env", {}) or {},
                            "cwd": entry.get("cwd"),
                            "key": f"{cp}::{name}",
                        },
                    )
    return servers


def probe_mcp_server(entry: dict, timeout: float = 3.0) -> tuple[bool, list[dict]]:
    """Minimal stdio JSON-RPC client: initialize -> tools/list."""
    cmd = entry.get("command") or ""
    if not cmd:
        return False, []
    argv = [cmd] + [str(a) for a in entry.get("args", [])]
    env = os.environ.copy()
    env.update({str(k): str(v) for k, v in (entry.get("env") or {}).items()})
    box: dict = {"tools": [], "ok": False}

    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
            cwd=entry.get("cwd") or None,
            **paths.no_window_flags(),
        )
    except Exception:
        return False, []

    def reader() -> None:
        try:
            def send(obj: dict) -> None:
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()

            send({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "skr", "version": "0.1"},
                },
            })
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("id") == 1:
                    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                    send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                elif msg.get("id") == 2:
                    tools = (msg.get("result") or {}).get("tools") or []
                    if isinstance(tools, list):
                        box["tools"] = tools
                        box["ok"] = True
                    break
        except Exception:
            pass

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    t.join(timeout)
    try:
        proc.kill()
    except Exception:
        pass
    return bool(box["ok"]), box["tools"]


def card_from_mcp_tool(server: str, tool: dict, priority: int = 20) -> Card | None:
    name = str(tool.get("name") or "").strip()
    if not name:
        return None
    desc = str(tool.get("description") or "").strip()
    schema = tool.get("inputSchema") or {}
    props = schema.get("properties") or {}
    required = schema.get("required") or []
    prop_bits = []
    for k, v in list(props.items())[:20]:
        if isinstance(v, dict):
            prop_bits.append(f"{k}({v.get('type','any')}): {str(v.get('description',''))[:80]}")
    schema_text = "params: " + "; ".join(prop_bits) if prop_bits else ""
    if required:
        schema_text += f" | required: {', '.join(map(str, required))}"

    full_name = f"{server}:{name}"
    summary = _first_sentence(desc) or full_name
    triggers = []
    for toks in (name.replace("_", " ").replace("-", " "), server, desc[:160]):
        for t in textutil.query_tokens(toks):
            if t not in triggers:
                triggers.append(t)

    chunk_text = f"{full_name} — {desc} — {schema_text}".strip()

    return Card(
        id="mcp:" + slug(server) + ":" + slug(name),
        kind="mcp_tool",
        name=full_name,
        summary=summary,
        triggers=triggers[:60],
        body_digest=(desc + " " + schema_text).strip()[:2500],
        load_spec={"type": "mcp", "server": server, "tool": name},
        source="mcp",
        paths=[],
        content_hash=textutil.sha1(chunk_text),
        tokens=textutil.approx_tokens(desc + schema_text),
        agents=["*"],
        model_invocable=1,
        priority=priority,
        mtime=time.time(),
        chunks=[chunk_text],
        description=desc,
        raw=json.dumps(tool, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        server=server,
        params_required=[str(item) for item in required],
    )


def scan_mcp(
    config_paths: list[Path], timeout: float = 3.0, cache: dict | None = None
) -> list[Card]:
    """Probe every configured MCP server and turn its tools into cards.

    cache: {key: {"tools": [...], "ok": bool, "updated": ts}} (optional, from db)
    """
    from concurrent.futures import ThreadPoolExecutor

    servers = load_mcp_servers(config_paths)
    cards: list[Card] = []
    now = time.time()
    todo: list[tuple[str, dict]] = []
    results: dict[str, list[dict]] = {}

    for server, entry in servers.items():
        cached = (cache or {}).get(entry["key"])
        if cached and cached.get("ok") and now - cached.get("updated", 0) < 3600:
            results[server] = cached.get("tools") or []
        else:
            todo.append((server, entry))

    if todo:
        # probe servers in parallel: one slow/broken server costs one timeout, not N
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(todo)))) as pool:
            futs = {pool.submit(probe_mcp_server, entry, timeout): (server, entry) for server, entry in todo}
            for fut, (server, entry) in futs.items():
                try:
                    ok, tools = fut.result(timeout=timeout + 1.5)
                except Exception:
                    ok, tools = False, []
                prev = (cache or {}).get(entry["key"]) or {}
                if not ok and prev.get("tools"):
                    tools = prev.get("tools") or []
                results[server] = tools
                if cache is not None:
                    cache[entry["key"]] = {
                        "tools": tools,
                        "ok": bool(ok and tools),
                        "updated": now,
                    }

    for server, tools in results.items():
        for tool in tools:
            c = card_from_mcp_tool(server, tool)
            if c:
                cards.append(c)
    return cards
