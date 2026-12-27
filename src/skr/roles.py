"""[INPUT]: 依赖 textutil 的规范化、frontmatter 与正文 Other skills 引用。
[OUTPUT]: 提供技能角色、父技能、别名归一和互斥候选过滤。
[POS]: 编译期的确定性分类层，供 library 卡片与后续门控使用。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import re

from . import textutil

DIRECT = "direct"
PARENT_GATED = "parent-gated"
ALWAYS_ON = "always-on"
DISPATCHER = "dispatcher"
MCP_TOOL = "mcp-tool"
SUBCOMMAND = "subcommand-of:"

# 泛路由父技能：可以给方向，但不进入「只选一个」的互斥候选。
DISPATCHER_NAMES = frozenset({"reverse-engineering", "ctf-sandbox", "ctf-sandbox-orchestrator"})
COMPETITION_PARENT = "ctf-sandbox-orchestrator"
DO_IT_PARENT = "do-it-router"
PROTOTYPE_PARENT = "100x"

# 同一能力的三个名字先归一，后续门控再决定谁可注入。
ALIAS_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("tdd", ("tdd", "test-driven-development", "do-it-tdd")),
)
ALIAS_MAP: dict[str, list[str]] = {
    name: [other for other in group if other != name]
    for _canonical, group in ALIAS_GROUPS
    for name in group
}

OTHER_SKILLS_RE = re.compile(r"^\s*Other skills\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_NAME_SPLIT = re.compile(r"[,;，；、\s]+")


def normalize_name(name: str) -> str:
    value = textutil.norm(name or "").strip()
    value = re.sub(r"[\s_]+", "-", value)
    return re.sub(r"-{2,}", "-", value).strip("-")


def parse_other_skills(text: str) -> list[str]:
    """读取正文/描述里的 `Other skills:` 名单，按出现顺序去重。"""
    found: list[str] = []
    for match in OTHER_SKILLS_RE.finditer(text or ""):
        for item in _NAME_SPLIT.split(match.group(1)):
            item = normalize_name(item.strip("`*_ "))
            if item and item not in found:
                found.append(item)
    return found


def _frontmatter_aliases(frontmatter: dict | None) -> list[str]:
    value = (frontmatter or {}).get("aliases")
    if isinstance(value, list):
        items = [str(item) for item in value]
    elif value:
        items = _NAME_SPLIT.split(str(value))
    else:
        items = []
    out: list[str] = []
    for item in items:
        normalized = normalize_name(item.strip("`*_ "))
        if normalized and normalized not in out:
            out.append(normalized)
    return out


def classify(
    name: str,
    kind: str = "skill",
    frontmatter: dict | None = None,
    body: str = "",
    description: str = "",
) -> dict:
    """返回 {role, parent, aliases}；规则顺序固定，便于逐条测试。"""
    normalized = normalize_name(name)
    if kind == "mcp_tool":
        return {"role": MCP_TOOL, "parent": "", "aliases": []}

    frontmatter = frontmatter or {}
    aliases = _frontmatter_aliases(frontmatter)
    for alias in ALIAS_MAP.get(normalized, []):
        if alias not in aliases:
            aliases.append(alias)

    explicit_role = str(frontmatter.get("role") or "").strip().lower()
    explicit_parent = normalize_name(str(frontmatter.get("parent") or ""))
    if explicit_role in (DIRECT, PARENT_GATED, ALWAYS_ON, DISPATCHER) or explicit_role.startswith(SUBCOMMAND):
        if explicit_role == PARENT_GATED and not explicit_parent and normalized.startswith("competition-"):
            explicit_parent = COMPETITION_PARENT
        return {"role": explicit_role, "parent": explicit_parent, "aliases": aliases}

    if normalized in DISPATCHER_NAMES:
        return {"role": DISPATCHER, "parent": "", "aliases": aliases}
    if normalized.startswith("competition-"):
        return {"role": PARENT_GATED, "parent": COMPETITION_PARENT, "aliases": aliases}
    if normalized.startswith("principle-"):
        return {"role": ALWAYS_ON, "parent": "", "aliases": aliases}
    if normalized.startswith("100x-"):
        return {"role": SUBCOMMAND + PROTOTYPE_PARENT, "parent": PROTOTYPE_PARENT, "aliases": aliases}
    if normalized == DO_IT_PARENT:
        return {"role": DIRECT, "parent": "", "aliases": aliases}
    if normalized.startswith("do-it-"):
        return {"role": SUBCOMMAND + DO_IT_PARENT, "parent": DO_IT_PARENT, "aliases": aliases}

    # 正文 Other skills 里出现「本技能名前缀」的条目，视为该父技能的子命令。
    for reference in parse_other_skills((description or "") + "\n" + (body or "")):
        if reference != normalized and normalized.startswith(reference + "-"):
            return {"role": SUBCOMMAND + reference, "parent": reference, "aliases": aliases}

    return {"role": DIRECT, "parent": explicit_parent, "aliases": aliases}


def competes(role: str) -> bool:
    """能否作为「本轮只选一个」的互斥候选。"""
    return role not in (DISPATCHER, ALWAYS_ON)


def card_role(card) -> str:
    if isinstance(card, dict):
        return str(card.get("role") or DIRECT)
    return str(getattr(card, "role", DIRECT) or DIRECT)


def mutex_candidates(cards):
    """过滤掉 dispatcher / always-on；其余保持输入顺序。"""
    return [card for card in cards if competes(card_role(card))]


def is_dispatcher(card_or_name) -> bool:
    if isinstance(card_or_name, str):
        return card_or_name in DISPATCHER_NAMES
    role = card_role(card_or_name)
    if role == DISPATCHER:
        return True
    name = card_or_name.get("name", "") if isinstance(card_or_name, dict) else getattr(card_or_name, "name", "")
    return normalize_name(name) in DISPATCHER_NAMES
