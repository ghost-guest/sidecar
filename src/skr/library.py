"""[INPUT]: 依赖 scan 能力卡、roles 分类、scope 词表、textutil 与 SQLite。
[OUTPUT]: 提供 skill/MCP 规则卡编译、增量落库、卡片快照/回写、fts_card 与磁盘目录视图。
[POS]: 编译层，把发现层的能力卡清洗成可检索的图书馆卡片。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import config as cfgmod
from . import db, paths, roles, scan, scope, textutil

LIBRARY_VERSION = "rules-v1"
PROMPT_VERSION = "rules-v1"
GLOSSARY_VERSION = "facet-v1"
CARD_SOURCE_RULES = "rules"
CARD_SOURCE_LLM = "llm"
PENDING_LLM = "pending_llm"
MCP_LARGE_SERVER = 50

ACTION_VOCAB = frozenset({
    "analyze", "audit", "browse", "build", "compare", "configure", "convert",
    "debug", "design", "diagram", "document", "exploit", "extract", "fix",
    "install", "manage", "monitor", "orchestrate", "plan", "present", "preview",
    "publish", "record", "refactor", "review", "route", "search", "simplify",
    "summarize", "test", "verify", "write",
})
OBJECT_VOCAB = frozenset({
    "agent-cli", "api", "audio", "binary", "browser", "challenge", "code",
    "commit", "config", "container", "credential", "database", "dataset",
    "diagram", "document", "file", "firmware", "game", "image", "issue",
    "malware", "memory", "network", "note", "pdf", "prompt", "prototype",
    "report", "repo", "session", "skill", "slides", "spreadsheet", "test",
    "video", "web-page",
})
TOOL_VOCAB = frozenset({
    "apktool", "bash", "binary-ninja", "blender", "cargo", "chrome", "claude-flow",
    "curl", "docker", "dotnet", "excel", "excalidraw", "ffmpeg", "figma", "frida",
    "gdb", "ghidra", "git", "github", "go", "google", "ida", "jadx", "jq",
    "jupyter", "kubernetes", "linear", "lldb", "manim", "mcp", "mermaid", "nmap",
    "node", "notion", "npm", "obsidian", "p5js", "pip", "playwright", "pnpm",
    "powershell", "pptx", "python", "radare2", "react", "rg", "rust", "slack",
    "sqlite", "ssh", "three-js", "typescript", "unity", "uv", "vscode",
    "wireshark", "xcode",
})

# scope.CONCEPTS 的动作概念映射到封闭 action 词表。
CONCEPT_ACTIONS = {
    "build": "build", "prototype": "build", "web": "build", "app": "build", "game": "build",
    "repair": "fix", "failure": "debug", "order": "fix",
    "test": "test", "plan": "plan", "requirements": "plan",
    "review": "review", "verify": "verify", "completion_check": "verify", "audit": "audit",
    "simplify": "simplify", "refactor": "refactor", "reuse": "refactor",
    "modify": "write", "convert": "convert", "script_transform": "convert",
    "publish": "publish", "orchestrate": "orchestrate", "agent": "orchestrate",
    "compare": "compare", "report": "summarize", "presentation": "present",
    "document": "document", "browser": "browse", "diagram": "diagram",
    "preview": "preview", "recording": "record", "notes": "write",
    "skill_authoring": "write", "performance": "analyze", "history": "analyze",
    "index": "search", "database": "manage", "disable": "manage",
    "unattended": "manage", "architecture": "design", "visual": "design",
    "canvas": "design", "banner": "design",
}

ACTION_PATTERNS = {
    "analyze": r"\b(?:analy[sz]\w*|inspect\w*|examin\w*)\b|分析|检查|排查",
    "audit": r"\b(?:audit\w*)\b|审计|审查",
    "browse": r"\b(?:brows\w*|scrap\w*|crawl\w*)\b|浏览|抓取",
    "build": r"\b(?:build\w*|creat\w*|implement\w*|develop\w*|scaffold\w*)\b|开发|实现|构建|制作|搭建",
    "compare": r"\b(?:compar\w*|diff\w*|versus|vs\.?)\b|对比|比较|差异",
    "configure": r"\b(?:configur\w*|settings?|setup|install\w*)\b|配置|设置|安装",
    "convert": r"\b(?:convert\w*|transform\w*|migrat\w*)\b|转换|转成|迁移",
    "debug": r"\b(?:debug\w*|diagnos\w*|troubleshoot\w*)\b|调试|诊断|排错",
    "design": r"\b(?:design\w*|wireframe\w*|prototyp\w*)\b|设计|界面|视觉",
    "diagram": r"\b(?:diagram\w*|mermaid|flowchart|erd)\b|图|架构图|流程图",
    "document": r"\b(?:document\w*|docs?)\b|文档|说明",
    "exploit": r"\b(?:exploit\w*|pwn\w*|bypass\w*|payloads?)\b|利用|绕过|攻击链",
    "extract": r"\b(?:extract\w*|pars\w*|ocr)\b|提取|解析|识别",
    "fix": r"\b(?:fix\w*|repair\w*|patch\w*|resolv\w*)\b|修复|修补|改正",
    "install": r"\b(?:install\w*|bootstrap\w*|deploy\w*)\b|安装|部署",
    "manage": r"\b(?:manag\w*|maintain\w*|organiz\w*)\b|管理|维护|整理",
    "monitor": r"\b(?:monitor\w*|watch\w*|trace\w*|observ\w*)\b|监控|追踪|观测",
    "orchestrate": r"\b(?:orchestrat\w*|coordinat\w*|multi[- ]?agent)\b|编排|协调",
    "plan": r"\b(?:plan\w*|roadmap\w*|slic\w*)\b|计划|规划|拆解",
    "present": r"\b(?:present\w*|slides?|deck)\b|演示|汇报",
    "preview": r"\b(?:preview\w*|wireframe\w*)\b|预览|线框",
    "publish": r"\b(?:publish\w*|releas\w*|push\w*)\b|发布|上线|推送",
    "record": r"\b(?:record\w*|captur\w*|recorder)\b|录制|捕获",
    "refactor": r"\b(?:refactor\w*|restructur\w*|reorganiz\w*)\b|重构|整理代码",
    "review": r"\b(?:review\w*|code[- ]review)\b|评审|审查变更",
    "route": r"\b(?:rout\w*|dispatch\w*|classif\w*)\b|路由|分发|分类",
    "search": r"\b(?:search\w*|find\w*|lookup|query\w*)\b|搜索|查找|检索",
    "simplify": r"\b(?:simplif\w*|minimal|smallest|less code)\b|精简|简化|最小改动",
    "summarize": r"\b(?:summar\w*|report\w*)\b|总结|汇总|报告",
    "test": r"\b(?:tests?|testing|pytest|tdd|assertions?)\b|测试|断言",
    "verify": r"\b(?:verif\w*|validat\w*|self[- ]check)\b|验证|校验|核验",
    "write": r"\b(?:writ\w*|author\w*|draft\w*|compose\w*)\b|编写|撰写|写作",
}

OBJECT_PATTERNS = {
    "agent-cli": r"\b(?:agents?|llm|claude|codex|gemini|copilot|mcp)\b|智能体|大模型|助手",
    "api": r"\b(?:api|rest|graphql|endpoint|webhook|grpc)\b|接口|端点",
    "audio": r"\b(?:audio|music|mp3|wav|whisper|song|sound)\b|音频|音乐|语音",
    "binary": r"\b(?:binar(?:y|ies)|elf|executable|apk|ipa|dll|so\b|firmware)\b|二进制|固件",
    "browser": r"\b(?:browser|chrome|playwright|web ?page|website|scrap\w*)\b|浏览器|网页|网站",
    "challenge": r"\b(?:ctf|challenge|pwn|crypto|forensic|stego|exploit)\b|靶场|题目|比赛",
    "code": r"\b(?:code|coding|source|repo(?:sitory)?)\b|代码|源码|仓库",
    "commit": r"\b(?:commit|git diff|staged|changelog)\b|提交|变更记录",
    "config": r"\b(?:config|toml|yaml|yml|settings?|env|dotfile)\b|配置|环境变量",
    "container": r"\b(?:docker|container|k8s|kubernetes|pod|image scan)\b|容器|镜像",
    "credential": r"\b(?:credential|password|secret|token|cookie|auth|login|ssh key)\b|凭据|密码|登录",
    "database": r"\b(?:database|sqlite|postgres|mysql|redis|sql)\b|数据库",
    "dataset": r"\b(?:dataset|data ?frame|csv|parquet|jsonl)\b|数据集|表格数据",
    "diagram": r"\b(?:diagram|mermaid|flowchart|erd)\b|图表|架构图",
    "document": r"\b(?:docx?|word|document|markdown|md file)\b|文档|说明书",
    "file": r"\b(?:file|directory|folder|filesystem|path)\b|文件|目录|路径",
    "firmware": r"\b(?:firmware|rom|u-boot|kernel|router)\b|固件|内核",
    "game": r"\b(?:game|gameplay|minecraft|puzzle)\b|游戏|玩",
    "image": r"\b(?:image|photo|png|jpe?g|svg|screenshot|icon)\b|图片|图像|截图",
    "issue": r"\b(?:issue|ticket|bug report|pull request|pr)\b|工单|问题单",
    "malware": r"\b(?:malware|ransomware|trojan|virus|sample)\b|恶意软件|样本",
    "memory": r"\b(?:memory|heap|dump|ram)\b|内存|转储",
    "network": r"\b(?:network|http|dns|tcp|udp|proxy|websocket|packet|pcap)\b|网络|抓包|流量",
    "note": r"\b(?:notes?|obsidian|wikilinks?|zettelkasten)\b|笔记|知识库",
    "pdf": r"\bpdf\b|PDF",
    "prompt": r"\b(?:prompt|system prompt|instruction)\b|提示词|指令",
    "prototype": r"\b(?:prototype|demo|scene)\b|原型|演示",
    "report": r"\b(?:report|summary|writeup|documentation)\b|报告|总结|文档",
    "repo": r"\b(?:repo|repository|git|monorepo)\b|仓库|代码库",
    "session": r"\b(?:session|context|conversation|memory of)\b|会话|上下文",
    "skill": r"\b(?:skill|plugin|agent skill|hook)\b|技能|插件|钩子",
    "slides": r"\b(?:pptx?|slides?|deck|presentation|powerpoint)\b|幻灯片|演示文稿",
    "spreadsheet": r"\b(?:xlsx?|excel|csv|spreadsheet|table)\b|表格|电子表格",
    "test": r"\b(?:test|pytest|assert|tdd|regression|coverage)\b|测试|断言|覆盖率",
    "video": r"\b(?:video|mp4|ffmpeg|movie|animation|manim)\b|视频|动画",
    "web-page": r"\b(?:web ?page|html|css|frontend|three\.js|react|vue|svelte)\b|网页|前端|页面",
}

TOOL_PATTERNS = {
    "apktool": r"\bapktool\b", "bash": r"\b(?:bash|shell|zsh)\b",
    "binary-ninja": r"\bbinary[- ]ninja\b", "blender": r"\bblender\b",
    "cargo": r"\bcargo\b", "chrome": r"\b(?:chrome|chromium)\b",
    "claude-flow": r"\bclaude[- ]flow\b", "curl": r"\bcurl\b",
    "docker": r"\bdocker\b", "dotnet": r"\b(?:dotnet|\.net|c#)\b",
    "excel": r"\b(?:excel|xlsx?)\b", "excalidraw": r"\bexcalidraw\b",
    "ffmpeg": r"\bffmpeg\b", "figma": r"\bfigma\b", "frida": r"\bfrida\b",
    "gdb": r"\bgdb\b", "ghidra": r"\bghidra\b", "git": r"\bgit\b",
    "github": r"\bgithub\b", "go": r"\b(?:golang|go build|go test)\b",
    "google": r"\b(?:google|gcp|gmail|sheets|docs api)\b", "ida": r"\bida\b",
    "jadx": r"\bjadx\b", "jq": r"\bjq\b", "jupyter": r"\b(?:jupyter|notebook)\b",
    "kubernetes": r"\b(?:kubernetes|k8s|kubectl|helm)\b", "linear": r"\blinear\b",
    "lldb": r"\blldb\b", "manim": r"\bmanim\b", "mcp": r"\bmcp\b",
    "mermaid": r"\bmermaid\b", "nmap": r"\bnmap\b", "node": r"\b(?:node|nodejs|npm)\b",
    "notion": r"\bnotion\b", "npm": r"\bnpm\b", "obsidian": r"\bobsidian\b",
    "p5js": r"\bp5\.?js\b", "pip": r"\b(?:pip|pypi)\b", "playwright": r"\bplaywright\b",
    "pnpm": r"\bpnpm\b", "powershell": r"\b(?:powershell|pwsh)\b",
    "pptx": r"\b(?:pptx?|powerpoint)\b", "python": r"\b(?:python|pytest)\b",
    "radare2": r"\b(?:radare2|r2)\b", "react": r"\breact\b", "rg": r"\b(?:ripgrep|rg)\b",
    "rust": r"\brust\b", "slack": r"\bslack\b", "sqlite": r"\bsqlite\b",
    "ssh": r"\bssh\b", "three-js": r"\bthree\.?js\b", "typescript": r"\b(?:typescript|tsx?)\b",
    "unity": r"\bunity\b", "uv": r"\buv\b", "vscode": r"\b(?:vscode|vs code)\b",
    "wireshark": r"\bwireshark\b", "xcode": r"\bxcode\b",
}

WHEN_HEADING = re.compile(
    r"^(?:when to use(?: this skill)?|when|usage|scope|适用范围|适用场景|何时使用|一句话)",
    re.IGNORECASE,
)
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


@dataclass
class Card:
    id: str
    kind: str = "skill"
    name: str = ""
    aliases: list[str] = field(default_factory=list)
    role: str = roles.DIRECT
    parent: str = ""
    capability_zh: str = ""
    capability_en: str = ""
    facets: dict[str, list[str]] = field(default_factory=lambda: {"action": [], "object": [], "tool": []})
    utterances_zh: list[str] = field(default_factory=list)
    utterances_en: list[str] = field(default_factory=list)
    negative: list[str] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    card_text: str = ""
    card_source: str = CARD_SOURCE_RULES
    card_hash: str = ""
    prompt_version: str = PROMPT_VERSION
    verified: int = 0
    server: str = ""
    params_required: list[str] = field(default_factory=list)
    source_type: str = "skill_md"
    path: str = ""


# --------------------------------------------------------------------------
# compile
# --------------------------------------------------------------------------

def compile_source(source) -> Card:
    """把一条源（scan.Card 或 dict）编译成规则卡。

    source 支持：
      {"source": "skill_md", "name": ..., "text": 原始 SKILL.md, "path": ...}
      {"source": "mcp_tool", "server": ..., "tool": {...}}
    scan.Card 直接透传（indexer 已扫描时使用，避免重复读盘）。
    """
    if isinstance(source, scan.Card):
        if source.kind == "mcp_tool":
            return _compile_mcp(
                name=source.name,
                server=source.server,
                description=source.description or source.body_digest,
                tool_json=source.raw,
                params_required=list(source.params_required),
                card_id=source.id,
            )
        return _compile_skill(
            name=source.name,
            raw=source.raw or _read_first(source.paths),
            path=source.paths[0] if source.paths else "",
            card_id=source.id,
        )

    if not isinstance(source, dict):
        raise TypeError("compile_source expects scan.Card or dict")

    kind = str(source.get("source") or source.get("type") or source.get("kind") or "skill_md")
    if kind in ("mcp_tool", "mcp"):
        tool = source.get("tool") or {}
        server = str(source.get("server") or tool.get("server") or "").strip()
        tool_name = str(tool.get("name") or source.get("tool_name") or source.get("name") or "").strip()
        description = str(tool.get("description") or source.get("description") or "")
        schema = tool.get("inputSchema") or {}
        params = schema.get("required") or source.get("params_required") or []
        tool_json = source.get("raw") or json.dumps(tool, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        card_id = source.get("id") or f"mcp:{scan.slug(server)}:{scan.slug(tool_name)}"
        return _compile_mcp(
            name=f"{server}:{tool_name}" if server else tool_name,
            server=server,
            description=description,
            tool_json=tool_json,
            params_required=[str(item) for item in params],
            card_id=card_id,
        )

    raw = str(source.get("text") or source.get("raw") or "")
    path = str(source.get("path") or "")
    name = str(source.get("name") or "").strip()
    return _compile_skill(
        name=name,
        raw=raw,
        path=path,
        card_id=source.get("id") or "",
    )


def _read_first(paths_list) -> str:
    if not paths_list:
        return ""
    try:
        return Path(paths_list[0]).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _compile_skill(name: str, raw: str, path: str = "", card_id: str = "") -> Card:
    frontmatter, body = textutil.split_frontmatter(raw)
    name = (name or str(frontmatter.get("name") or "")).strip()
    if not name and path:
        name = Path(path).parent.name
    name = name or "unnamed"
    description = str(frontmatter.get("description") or "").strip()
    when = _when_to_use(body)
    search_text = "\n".join(part for part in (name, description, when) if part)
    facets, facet_evidence = _facets(search_text)
    negative = _extract_negative(description, body, raw)
    role_info = roles.classify(name, "skill", frontmatter, body, description)
    capability_zh, capability_en = _capabilities(description)
    card = Card(
        id=card_id or "skill:" + scan.slug(name),
        kind="skill",
        name=name,
        aliases=role_info["aliases"],
        role=role_info["role"],
        parent=role_info["parent"],
        capability_zh=capability_zh,
        capability_en=capability_en,
        facets=facets,
        negative=[item[0] for item in negative],
        card_source=CARD_SOURCE_RULES,
        prompt_version=PROMPT_VERSION,
        source_type="skill_md",
        path=path,
    )
    card.evidence = {
        "capability": {"offset": _offset(raw, description), "text": description},
        "facets": facet_evidence,
        "negative": [
            {"offset": _offset(raw, text), "text": text, "source": source}
            for text, source in negative
        ],
    }
    card.card_text = _card_text(card)
    card.card_hash = textutil.sha1("\n".join([
        PROMPT_VERSION, GLOSSARY_VERSION, "skill_md", name, raw,
    ]))
    return card


def _compile_mcp(
    name: str,
    server: str,
    description: str,
    tool_json: str,
    params_required: list[str],
    card_id: str,
) -> Card:
    tool = name.split(":", 1)[1] if ":" in name else name
    facets, facet_evidence = _facets("\n".join(part for part in (name, server, description) if part))
    negative = _extract_negative(description, "", tool_json)
    capability_zh, capability_en = _capabilities(description)
    card = Card(
        id=card_id or f"mcp:{scan.slug(server)}:{scan.slug(tool)}",
        kind="mcp_tool",
        name=name,
        aliases=[],
        role=roles.MCP_TOOL,
        parent="",
        capability_zh=capability_zh,
        capability_en=capability_en,
        facets=facets,
        negative=[item[0] for item in negative],
        card_source=CARD_SOURCE_RULES,
        prompt_version=PROMPT_VERSION,
        server=server,
        params_required=params_required,
        source_type="mcp_tool",
    )
    card.evidence = {
        "capability": {"offset": 0, "text": description},
        "facets": facet_evidence,
        "negative": [
            {"offset": _offset(description, text), "text": text, "source": source}
            for text, source in negative
        ],
    }
    card.card_text = _card_text(card)
    card.card_hash = textutil.sha1("\n".join([
        PROMPT_VERSION, GLOSSARY_VERSION, "mcp_tool", name, tool_json,
    ]))
    return card


def _capabilities(description: str) -> tuple[str, str]:
    """描述原文；缺语言的半边标 pending_llm，交给后续 LLM 档补。"""
    description = (description or "").strip()
    if not description:
        return PENDING_LLM, PENDING_LLM
    has_cjk = bool(textutil.CJK_RE.search(description))
    has_latin = bool(re.search(r"[A-Za-z]", description))
    zh = description if has_cjk else PENDING_LLM
    en = description if has_latin and not has_cjk else PENDING_LLM
    return zh, en


def _when_to_use(body: str) -> str:
    lines: list[str] = []
    active = False
    level = 0
    for line in body.splitlines():
        heading = HEADING.match(line)
        if heading:
            current = len(heading.group(1))
            if WHEN_HEADING.match(heading.group(2).strip()):
                active = True
                level = current
            elif active and current <= level:
                active = False
            continue
        if active and line.strip():
            lines.append(line.strip())
    return "\n".join(lines)


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?。！？])(?:\s+|$)", text or "")
    return [part.strip() for part in parts if part.strip()]


def _extract_negative(description: str, body: str, raw: str) -> list[tuple[str, str]]:
    """只收原文排除句：描述里的排除句 + 正文排除标题下的行 + 行内排除句。"""
    found: list[tuple[str, str]] = []

    def add(text: str, source: str) -> None:
        cleaned = text.strip().strip("-*> ").strip()
        if cleaned and cleaned not in {item[0] for item in found}:
            found.append((cleaned, source))

    for sentence in _sentences(description):
        if scope.NEGATIVE.search(sentence):
            add(sentence, "description")

    active = False
    level = 0
    for line in body.splitlines():
        heading = HEADING.match(line)
        if heading:
            current = len(heading.group(1))
            title = heading.group(2)
            if scope.NEGATIVE.search(title):
                active = True
                level = current
            elif active and current <= level:
                active = False
            continue
        if not line.strip():
            continue
        if active or scope.NEGATIVE.search(line):
            add(line, "body")
    return found


def _facets(text: str) -> tuple[dict[str, list[str]], list[dict]]:
    values: dict[str, set[str]] = {"action": set(), "object": set(), "tool": set()}
    evidence: list[dict] = []
    for concept in scope.concepts(text):
        action = CONCEPT_ACTIONS.get(concept)
        if action:
            values["action"].add(action)

    for facet, patterns in (("action", ACTION_PATTERNS), ("object", OBJECT_PATTERNS), ("tool", TOOL_PATTERNS)):
        for value, pattern in patterns.items():
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue
            values[facet].add(value)
            evidence.append({
                "facet": facet,
                "value": value,
                "offset": match.start(),
                "text": match.group(0),
            })
    return {key: sorted(value) for key, value in values.items()}, evidence


def _card_text(card: Card) -> str:
    parts: list[str] = [card.name]
    if card.aliases:
        parts.append(" ".join(card.aliases))
    for capability in (card.capability_zh, card.capability_en):
        if capability and capability != PENDING_LLM:
            parts.append(capability)
    parts.extend(card.utterances_zh)
    parts.extend(card.utterances_en)
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        part = part.strip()
        if part and part not in seen:
            seen.add(part)
            out.append(part)
    return "\n".join(out)


def _offset(raw: str, needle: str):
    if not needle:
        return None
    index = raw.find(needle)
    if index >= 0:
        return index
    first_line = needle.splitlines()[0][:60]
    index = raw.find(first_line) if first_line else -1
    return index if index >= 0 else None


# --------------------------------------------------------------------------
# source scan
# --------------------------------------------------------------------------

def scan_sources(conn: sqlite3.Connection, cfg: dict, with_mcp: bool | None = None) -> list[scan.Card]:
    extra = list(cfgmod.get(cfg, "sources.skills", []) or [])
    cards = scan.scan_skills(paths.skill_roots(extra))
    enabled = cfgmod.get(cfg, "sources.mcp_enabled", True) if with_mcp is None else with_mcp
    if enabled:
        from . import indexer as indexermod  # 复用 MCP 缓存读写，避免复制协议细节

        mcp_paths = paths.mcp_config_paths(list(cfgmod.get(cfg, "sources.mcp_configs", []) or []))
        if mcp_paths:
            cache = indexermod.mcp_cache_load(conn)
            fingerprint = indexermod.mcp_fingerprint(mcp_paths)
            if db.meta_get(conn, "mcp_fingerprint") != fingerprint:
                cache = {}
            cards.extend(scan.scan_mcp(
                mcp_paths,
                timeout=float(cfgmod.get(cfg, "sources.mcp_timeout_s", 3)),
                cache=cache,
            ))
            indexermod.mcp_cache_save(conn, cache)
            db.meta_set(conn, "mcp_fingerprint", fingerprint)
    return cards


# --------------------------------------------------------------------------
# build / persist
# --------------------------------------------------------------------------

def build(
    conn: sqlite3.Connection,
    cfg: dict,
    cards: list | None = None,
    only: str = "changed",
    write_disk: bool = False,
    log=None,
    bump: bool = True,
    batch: str | None = None,
    ensure_schema: bool = True,
    with_mcp: bool | None = None,
) -> dict:
    """编译并落库。only=changed 时按 card_hash 跳过未变化的卡。"""
    if only not in ("changed", "all"):
        raise ValueError("only must be 'changed' or 'all'")
    started = time.perf_counter()
    if ensure_schema:
        db.init(conn)
    log = log or (lambda *args, **kwargs: None)

    if cards is None:
        cards = scan_sources(conn, cfg, with_mcp=with_mcp)
    forced = only == "all" or db.meta_get(conn, "library_version") != LIBRARY_VERSION

    existing = {
        row["id"]: row
        for row in conn.execute("SELECT id, card_hash, enabled FROM capability")
    }
    compiled = skipped = 0
    for source in cards:
        try:
            card = compile_source(source)
        except Exception as exc:
            log(f"library: skip {getattr(source, 'id', '?')}: {exc}")
            continue
        row = existing.get(card.id)
        has_card = _has_fts_card(conn, card.id)
        if not forced and row and row["card_hash"] == card.card_hash and row["enabled"] and has_card:
            skipped += 1
            continue
        _persist(conn, card)
        compiled += 1

    deleted = 0
    # 只清理已禁用/孤儿卡；MCP 探测超时等不完整扫描不能误删其余卡片。
    for row in conn.execute(
        "SELECT DISTINCT f.cap_id FROM fts_card f "
        "LEFT JOIN capability c ON c.id=f.cap_id "
        "WHERE c.id IS NULL OR c.enabled=0"
    ).fetchall():
        cap_id = row["cap_id"]
        conn.execute("DELETE FROM fts_card WHERE cap_id=?", (cap_id,))
        deleted += 1

    db.meta_set(conn, "library_version", LIBRARY_VERSION)
    db.meta_set(conn, "library_built_at", str(db.now()))
    if bump and (compiled or deleted):
        db.bump_generation(conn)

    elapsed_ms = (time.perf_counter() - started) * 1000
    batch = batch or f"rules-{int(time.time() * 1000)}"
    conn.execute(
        "INSERT INTO compile_log(ts, batch, model, endpoint_host, dialect, status, duration_ms, "
        "tokens, fallback_reason, response_hash, compiled, skipped, deleted) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (db.now(), batch, "", "", "rules", "ok", elapsed_ms, 0, "", "", compiled, skipped, deleted),
    )
    conn.commit()
    stats = {
        "cards": len(cards),
        "compiled": compiled,
        "skipped": skipped,
        "deleted": deleted,
        "forced": forced,
        "batch": batch,
        "library_version": LIBRARY_VERSION,
        "ms": round(elapsed_ms, 1),
    }
    if write_disk:
        stats["disk"] = export_disk(conn)
    return stats


def _has_fts_card(conn: sqlite3.Connection, cap_id: str) -> bool:
    return conn.execute("SELECT 1 FROM fts_card WHERE cap_id=? LIMIT 1", (cap_id,)).fetchone() is not None


def card_text(card: Card) -> str:
    """卡片检索文本（name/aliases/capability/utterances）。

    只进 fts_card：注入文本走 policy 的 name + 读取路径，永远不会带上 utterances。
    """
    return _card_text(card)


FACET_KEYS = ("action", "object", "tool")


def _field(value, default):
    """行里既可能是 JSON 文本（库），也可能是已解析对象（快照）。"""
    if isinstance(value, (list, dict)):
        return value
    return db.json_load(value, default)


def card_from_row(row) -> Card:
    """把库里的 capability 行（或卡片快照）还原成 Card。"""
    row = dict(row) if not isinstance(row, dict) else row
    facets = _field(row.get("facets"), {}) or {}
    facets = {key: list(facets.get(key) or []) for key in FACET_KEYS}
    paths_list = _field(row.get("paths"), []) or []
    return Card(
        id=str(row.get("id") or ""),
        kind=str(row.get("kind") or "skill"),
        name=str(row.get("name") or ""),
        aliases=[str(item) for item in (_field(row.get("aliases"), []) or [])],
        role=str(row.get("role") or roles.DIRECT),
        parent=str(row.get("parent") or ""),
        capability_zh=str(row.get("capability_zh") or ""),
        capability_en=str(row.get("capability_en") or ""),
        facets=facets,
        utterances_zh=[str(item) for item in (_field(row.get("utterances_zh"), []) or [])],
        utterances_en=[str(item) for item in (_field(row.get("utterances_en"), []) or [])],
        negative=[str(item) for item in (_field(row.get("negative"), []) or [])],
        evidence=_field(row.get("evidence"), {}) or {},
        card_text=str(row.get("card_text") or ""),
        card_source=str(row.get("card_source") or CARD_SOURCE_RULES),
        card_hash=str(row.get("card_hash") or ""),
        prompt_version=str(row.get("prompt_version") or PROMPT_VERSION),
        verified=int(row.get("verified") or 0),
        server=str(row.get("server") or ""),
        params_required=[str(item) for item in (_field(row.get("params_required"), []) or [])],
        source_type=str(row.get("kind") or "skill"),
        path=str(paths_list[0]) if paths_list else "",
    )


def store_card(conn: sqlite3.Connection, card: Card) -> None:
    """写入一张卡：capability 行 + card_text 重组 + 该条 fts_card 重建。"""
    card.card_text = _card_text(card)
    _persist(conn, card)


def snapshot_card(card: Card) -> dict:
    """卡片快照，用于 LLM 档回退（存 meta，不入 capability）。"""
    return {
        "id": card.id,
        "kind": card.kind,
        "name": card.name,
        "aliases": list(card.aliases),
        "role": card.role,
        "parent": card.parent,
        "capability_zh": card.capability_zh,
        "capability_en": card.capability_en,
        "facets": {key: list(card.facets.get(key) or []) for key in FACET_KEYS},
        "utterances_zh": list(card.utterances_zh),
        "utterances_en": list(card.utterances_en),
        "negative": list(card.negative),
        "evidence": dict(card.evidence),
        "card_source": card.card_source,
        "card_hash": card.card_hash,
        "prompt_version": card.prompt_version,
        "verified": int(card.verified),
        "server": card.server,
        "params_required": list(card.params_required),
        "path": card.path,
    }


def card_from_snapshot(snapshot: dict) -> Card:
    return card_from_row({**snapshot, "paths": [snapshot.get("path") or ""]})


def _persist(conn: sqlite3.Connection, card: Card) -> None:
    values = (
        json.dumps(card.aliases, ensure_ascii=False),
        card.role,
        card.parent,
        json.dumps(card.facets, ensure_ascii=False),
        json.dumps(card.utterances_zh, ensure_ascii=False),
        json.dumps(card.utterances_en, ensure_ascii=False),
        card.card_text,
        card.card_source,
        card.card_hash,
        card.prompt_version,
        int(bool(card.verified)),
        card.capability_zh,
        card.capability_en,
        json.dumps(card.negative, ensure_ascii=False),
        json.dumps(card.evidence, ensure_ascii=False),
        card.server,
        json.dumps(card.params_required, ensure_ascii=False),
        card.id,
    )
    updated = conn.execute(
        "UPDATE capability SET aliases=?, role=?, parent=?, facets=?, utterances_zh=?, "
        "utterances_en=?, card_text=?, card_source=?, card_hash=?, prompt_version=?, "
        "verified=?, capability_zh=?, capability_en=?, negative=?, evidence=?, server=?, "
        "params_required=? WHERE id=?",
        values,
    )
    if updated.rowcount == 0:
        summary = card.capability_zh if card.capability_zh != PENDING_LLM else card.capability_en
        conn.execute(
            "INSERT INTO capability(id, kind, name, summary, source, load_spec, paths, "
            "content_hash, enabled) VALUES(?,?,?,?,?,?,?,?,1)",
            (card.id, card.kind, card.name, summary or card.name, "library",
             json.dumps({}, ensure_ascii=False), json.dumps([card.path] if card.path else [], ensure_ascii=False),
             card.card_hash),
        )
        conn.execute(
            "UPDATE capability SET aliases=?, role=?, parent=?, facets=?, utterances_zh=?, "
            "utterances_en=?, card_text=?, card_source=?, card_hash=?, prompt_version=?, "
            "verified=?, capability_zh=?, capability_en=?, negative=?, evidence=?, server=?, "
            "params_required=? WHERE id=?",
            values,
        )
    conn.execute("DELETE FROM fts_card WHERE cap_id=?", (card.id,))
    if card.card_text.strip():
        conn.execute(
            "INSERT INTO fts_card(text, cap_id) VALUES(?,?)",
            (scope.indexed(card.card_text), card.id),
        )


# --------------------------------------------------------------------------
# MCP injection guard
# --------------------------------------------------------------------------

def server_tool_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        row["server"]: row["c"]
        for row in conn.execute(
            "SELECT server, COUNT(*) c FROM capability "
            "WHERE kind='mcp_tool' AND enabled=1 AND server != '' GROUP BY server"
        )
    }


def mcp_injection_text(
    conn: sqlite3.Connection,
    card: Card,
    threshold: int = MCP_LARGE_SERVER,
    max_tools: int = 3,
) -> str:
    """MCP 注入文案；大 server 只给 server + 最多 3 个工具名。"""
    server = card.server or (card.name.split(":", 1)[0] if ":" in card.name else "")
    tool = card.name.split(":", 1)[1] if ":" in card.name else card.name
    count = server_tool_counts(conn).get(server, 0)
    if count > threshold:
        names = [
            row["name"].split(":", 1)[-1]
            for row in conn.execute(
                "SELECT name FROM capability WHERE kind='mcp_tool' AND server=? AND enabled=1 "
                "ORDER BY name LIMIT ?",
                (server, max_tools),
            )
        ]
        return f"MCP：{server} 服务器（{count} 个工具），可考虑 {', '.join(names)} 等"
    purpose = card.capability_en if card.capability_en != PENDING_LLM else card.capability_zh
    purpose = "" if purpose in ("", PENDING_LLM) else purpose.strip()[:60]
    return f"MCP：{server} 的 {tool}（{purpose}）" if purpose else f"MCP：{server} 的 {tool}"


# --------------------------------------------------------------------------
# disk view (read-only, rebuildable)
# --------------------------------------------------------------------------

def export_disk(conn: sqlite3.Connection, root=None) -> dict:
    root_path = Path(root) if root else paths.skr_home() / "library"
    if root_path.exists():
        shutil.rmtree(root_path)

    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM capability WHERE enabled=1 AND card_source != '' ORDER BY kind, name"
        )
    ]
    shelf_of: dict[str, str] = {}
    for row in conn.execute(
        "SELECT m.cap_id, s.name FROM shelf_member m JOIN shelf s ON s.id=m.shelf_id"
    ):
        shelf_of.setdefault(row["cap_id"], row["name"])

    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        groups[shelf_of.get(row["id"]) or "inbox"].append(row)

    for shelf, items in sorted(groups.items()):
        shelf_dir = root_path / _safe_segment(shelf)
        shelf_dir.mkdir(parents=True, exist_ok=True)
        for row in items:
            card_dir = shelf_dir / _safe_segment(str(row["name"]).replace(":", "-"))
            card_dir.mkdir(parents=True, exist_ok=True)
            (card_dir / "CARD.md").write_text(_render_card(row), encoding="utf-8")
        (shelf_dir / "CATALOG.md").write_text(_render_catalog(shelf, items), encoding="utf-8")

    root_path.mkdir(parents=True, exist_ok=True)
    (root_path / "CATALOG.md").write_text(_render_global_catalog(groups), encoding="utf-8")
    return {"root": str(root_path), "cards": len(rows), "shelves": len(groups)}


def _safe_segment(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._一-鿿-]+", "-", value or "").strip("-")
    return cleaned or "card"


def _render_card(row: dict) -> str:
    aliases = db.json_load(row.get("aliases"), [])
    facets = db.json_load(row.get("facets"), {})
    utterances_zh = db.json_load(row.get("utterances_zh"), [])
    utterances_en = db.json_load(row.get("utterances_en"), [])
    negative = db.json_load(row.get("negative"), [])
    params = db.json_load(row.get("params_required"), [])
    evidence = db.json_load(row.get("evidence"), {})
    lines = [
        f"# {row.get('name')}",
        "",
        f"- id: `{row.get('id')}`",
        f"- kind: {row.get('kind')}",
        f"- role: {row.get('role')}",
        f"- parent: {row.get('parent') or '-'}",
        f"- aliases: {', '.join(aliases) or '-'}",
        f"- server: {row.get('server') or '-'}",
        f"- params_required: {', '.join(params) or '-'}",
        f"- card_source: {row.get('card_source')}",
        f"- prompt_version: {row.get('prompt_version')}",
        f"- verified: {bool(row.get('verified'))}",
        f"- card_hash: `{row.get('card_hash')}`",
        "",
        "## Capability (zh)",
        "",
        str(row.get("capability_zh") or "-"),
        "",
        "## Capability (en)",
        "",
        str(row.get("capability_en") or "-"),
        "",
        "## Facets",
        "",
    ]
    for facet in ("action", "object", "tool"):
        values = facets.get(facet) or []
        lines.append(f"- {facet}: {', '.join(values) or '-'}")
    lines += ["", "## Utterances (zh)", ""]
    lines += [f"- {item}" for item in utterances_zh] or ["-"]
    lines += ["", "## Utterances (en)", ""]
    lines += [f"- {item}" for item in utterances_en] or ["-"]
    lines += ["", "## Negative", ""]
    lines += [f"- {item}" for item in negative] or ["-"]
    lines += ["", "## Evidence", ""]
    capability = evidence.get("capability") or {}
    lines.append(f"- capability: offset {capability.get('offset')} · {_short(capability.get('text'))}")
    for item in (evidence.get("facets") or [])[:12]:
        lines.append(
            f"- facet {item.get('facet')}={item.get('value')}: offset {item.get('offset')} · {_short(item.get('text'))}"
        )
    for item in (evidence.get("negative") or [])[:8]:
        lines.append(f"- negative: offset {item.get('offset')} · {_short(item.get('text'))}")
    return "\n".join(lines).rstrip() + "\n"


def _render_catalog(shelf: str, rows: list[dict]) -> str:
    lines = [
        f"# {shelf} 目录",
        "",
        "| 名称 | 类型 | 角色 | 能力 |",
        "|---|---|---|---|",
    ]
    for row in rows:
        capability = row.get("capability_zh")
        if not capability or capability == PENDING_LLM:
            capability = row.get("capability_en") or ""
        lines.append(
            f"| `{row.get('name')}` | {row.get('kind')} | {row.get('role')} | {_short(capability, 90)} |"
        )
    return "\n".join(lines) + "\n"


def _render_global_catalog(groups: dict[str, list[dict]]) -> str:
    total = sum(len(items) for items in groups.values())
    lines = [
        "# 图书馆目录",
        "",
        f"共 {total} 张卡片，{len(groups)} 个书架/收件箱。",
        "",
        "| 书架 | 卡片数 |",
        "|---|---|",
    ]
    for shelf, items in sorted(groups.items()):
        lines.append(f"| {shelf} | {len(items)} |")
    return "\n".join(lines) + "\n"


def _short(value, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------
# stats
# --------------------------------------------------------------------------

def stats(conn: sqlite3.Connection) -> dict:
    rows = [dict(row) for row in conn.execute("SELECT * FROM capability WHERE enabled=1")]
    total = len(rows)
    by_role = Counter(str(row.get("role") or "") for row in rows)
    by_kind = Counter(str(row.get("kind") or "") for row in rows)
    by_source = Counter(str(row.get("source") or "") for row in rows)
    facets_filled = sum(1 for row in rows if any((db.json_load(row.get("facets"), {}) or {}).values()))
    negative_filled = sum(1 for row in rows if db.json_load(row.get("negative"), []))
    card_text_filled = sum(1 for row in rows if (row.get("card_text") or "").strip())
    utterances = sum(
        1 for row in rows
        if db.json_load(row.get("utterances_zh"), []) or db.json_load(row.get("utterances_en"), [])
    )
    llm = sum(1 for row in rows if row.get("card_source") == "llm")
    verified = sum(1 for row in rows if row.get("verified"))
    zh_ok = sum(1 for row in rows if row.get("capability_zh") not in ("", PENDING_LLM))
    zh_pending = sum(1 for row in rows if row.get("capability_zh") == PENDING_LLM)
    fallback: Counter = Counter()
    # LLM 档在 evidence.llm 里标 truncated；统计真实截断数而不是写死 0。
    truncated = sum(
        1 for row in rows
        if (db.json_load(row.get("evidence"), {}) or {}).get("llm", {}).get("truncated")
    )
    try:
        for row in conn.execute("SELECT fallback_reason, COUNT(*) c FROM compile_log GROUP BY fallback_reason"):
            if row["fallback_reason"]:
                fallback[row["fallback_reason"]] = row["c"]
    except sqlite3.OperationalError:
        pass
    return {
        "cards": total,
        "by_kind": dict(by_kind),
        "by_role": dict(by_role),
        "by_source": dict(by_source),
        "llm_ratio": round(llm / total, 4) if total else 0.0,
        "verified_ratio": round(verified / total, 4) if total else 0.0,
        "field_fill": {
            "card_text": card_text_filled,
            "facets": facets_filled,
            "negative": negative_filled,
            "utterances": utterances,
            "capability_zh": zh_ok,
        },
        "zh_pending_llm": zh_pending,
        "truncated": truncated,
        "fallback_reasons": dict(fallback),
        "library_version": db.meta_get(conn, "library_version", ""),
        "schema_version": db.meta_get(conn, "schema_version", ""),
        "migration_ms": db.meta_get(conn, "migration_ms", ""),
        "built_at": db.meta_get(conn, "library_built_at", ""),
    }
