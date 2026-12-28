"""[INPUT]: 依赖完整 SKILL.md 的 frontmatter、正文及 textutil 分词。
[OUTPUT]: 提供带行号的范围契约、入口意图、必要条件、中英概念词与名称/别名边界识别。
[POS]: 扫描阶段的范围提取层，检索消费其 SQLite 快照。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import re
from functools import lru_cache

from . import textutil

# ponytail: 小型可审计双语词表只覆盖常见开发概念，未覆盖语言保持词面检索。
# 词表按概念组织，双方使用同一编码，不含技能名称与平台品牌。
CONCEPTS = {
    "build": r"\b(?:builds?|building|develops?|development|implement\w*|creat\w*)\b|开发|实现|构建|制作|做成",
    "requirements": r"\b(?:requirements?|specs?|specifications?|acceptance criteria)\b|需求分析|需求|验收标准|规格",
    "architecture": r"\b(?:architect\w*|system design|design docs?)\b|架构|系统设计|技术选型",
    "agent": r"\b(?:agents?|llm applications?|rag|tool[- ]using|multi[- ]?agent)\b|智能体|大模型应用|检索增强|工具调用",
    "prototype_keep": (
        r"\bprototypes?\s+worth\s+keeping\b|\bworth[- ]keeping\s+prototypes?\b|\b(?:new|fresh)\s+prototypes?\b"
        r"|(?:值得保留|可保留|要保留|保留价值)[^。；，,\n]{0,24}原型|新(?:的)?原型|原型[^。；，,\n]{0,6}(?:值得保留|可保留)"
    ),
    "repair": r"\b(?:bugs?|fix\w*|repair\w*|regressions?|debug\w*|misbehavio\w*)\b|修复|故障|排错|调试|漏召回|误召回|最小修复",
    "failure": r"\b(?:bugs?|fail\w*|errors?|unexpected|wrong output)\b|失败|错误|异常|不一致|缺陷",
    "test": r"\b(?:tests?|testing|pytest|assertions?)\b|测试|断言|回归",
    "prototype": r"\b(?:prototypes?|demo|scenes?)\b|原型|演示|场景",
    "web": r"\b(?:web|pages?|frontend|front-end|html)\b|页面|网页|前端",
    "app": r"\b(?:applications?|apps?|components?)\b|应用|组件",
    "visual": r"\b(?:visuals?|animations?|3d|graphics)\b|视觉|动画|渐变|海浪",
    "modify": r"\b(?:edit\w*|modif\w*|chang\w*)\b|修改|改为|改成|调整|改(?:完|动|代码|一下|这|掉|进)",
    "refactor": r"\b(?:refactor\w*|restructur\w*|reorganiz\w*|clean\s*up|cleanup)\b|重构|整理代码",
    "simplify": r"\b(?:simplif\w*|simplest|concise|lean|minimal|smallest|less code|reduc\w+\s+(?:the\s+)?code|shorter|trim|deduplicat\w*|bloat|over-?engineer\w*)\b|精简|简化|简洁|减少.{0,8}(?:代码|实现|逻辑|重复)|最小改动|最小修改|瘦身|冗余|啰嗦",
    "reuse": r"\b(?:reus\w*|re-?use|duplicat\w*|reinvent\w*|don'?t repeat|dependenc(?:y|ies)|existing code|standard library|stdlib)\b|复用|重复造轮子|不要重复|重复实现|重复逻辑|已有代码|现成",
    "preserve": r"\b(?:preserv\w*|behaviou?r[- ]preserv\w*|unchanged|without breaking|backward\w*|compatib\w*|no regressions?)\b|保持原有|行为不变|不影响原有|原有功能|兼容|不破坏",
    "verify": r"\b(?:verif\w*|validat\w*|prove\w*|evidence|self-check|sanity check)\b|验证|自验证|校验|核验|证实",
    "audit": r"\b(?:audit\w*|find bloat|review\w*\s+(?:the\s+)?(?:whole\s+)?repo(?:sitory)?)\b|审计|全仓审查|仓库审查",
    "plan": r"\b(?:plans?|planning|roadmap)\b|(?<!任务)计划(?!执行|任务)|规划",
    "completion_check": (
        r"\b(?:claim\w*\s+(?:work|it|the task)?\s*is\s+complete|work\s+is\s+complete|"
        r"before\s+(?:claiming|completion|hand[\s-]?off)|about to claim|"
        r"ready\s+to\s+(?:commit|merge|publish|hand[\s-]?off))\b"
        r"|改完|改好后|完成后|做完后|交付前|收尾|宣称完成|完成前"
    ),
    "coding_task": (
        r"\b(?:coding|code|development|programming)\s+(?:task|change|work|modification)\b"
        r"|\b(?:refactor|simplify|review|verify|fix|modify|edit|change)\b[^.\n]{0,24}\b(?:code|repo|project)\b"
        r"|(?:修改|改|重构|精简|优化|审查|检查).{0,20}代码"
        r"|代码.{0,8}(?:修改|改动|重构|精简|简洁|审查|优化)"
        r"|修复.{0,12}(?:bug|缺陷|问题)"
        r"|自验证|减少.{0,8}(?:重复|代码)"
    ),
    "database": r"\b(?:database|databases|sqlite|sql)\b|数据库",
    "index": r"\b(?:index\w*|retriev\w*|search\w*)\b|索引|检索|召回",
    "context": r"\b(?:contexts?|sessions?|states?)\b|上下文|会话|状态",
    "performance": r"\b(?:performance|latency|memory)\b|性能|延迟|内存",
    "recording": r"\b(?:har|capture|recorder|recording)\b|录制|录一下",
    "convert": r"\b(?:convert\w*|transform\w*)\b|转成|转换|导入",
    "disable": r"\b(?:disable\w*|deactivat\w*)\b|停用|禁用",
    "publish": r"\b(?:publish\w*|push\w*|releas\w*)\b|推送|发布|上线",
    "history": r"\b(?:execution history|exechistoryid)\b|执行历史",
    "order": r"\b(?:permutation|reorder\w*|row order)\b|串行|顺序置换|行序错位|行顺序",
    "compare": r"\b(?:compar\w*|bake-off)\b|对比|比较|跨执行历史|多次执行|高频失败",
    "script_transform": (
        r"\b(?:getpathobj|filter syntax|script rewriting)\b"
        r"|\b(?:rewrit(?:e|ing)|transform\w*|convert\w*|refactor\w*)\s+(?:the\s+)?(?:post[\s-]?(?:js\s+)?)?(?:scripts?|assertions?)\b"
        # 改写意图必须带动作；后置断言/脚本只作为动作对象，不能凭失败症状触发。
        r"|(?:改写|重写|转换|改造|修复|修改|替换)[^。！？\n]{0,40}(?:后置\s*(?:js\s*)?(?:脚本断言|脚本|断言)|数组索引)"
        r"|(?:后置\s*(?:js\s*)?(?:脚本断言|脚本|断言)|数组索引)[^。！？\n]{0,40}(?:改写|重写|转换|改造|修复|修改|替换)"
        r"|改写\s*(?:js\s*)?脚本"
    ),
    "diagram": r"\b(?:diagrams?|mermaid|architecture\s+diagrams?|erd)\b|架构图|流程图|泳道图",
    "preview": r"\b(?:wireframes?|preview)\b|线框|变更预览|前后对比",
    "report": r"\b(?:reports?|summar\w*)\b|报告|汇总",
    "presentation": r"\b(?:presentations?|slides?|pptx|decks?)\b|幻灯片|演示文稿|汇报材料",
    "browser": r"\b(?:browser|scrap\w*)\b|浏览器|抓取网页",
    "review": r"\b(?:reviews?|reviewing|code-review)\b|代码评审|审查代码|审查变更",
    "unattended": r"\b(?:overnight|tonight|leaving|sleep)\b|通宵|离开|睡觉|无人值守",
    "canvas": r"\b(?:json canvas|\.canvas)\b|画布文件",
    "document": r"\b(?:documents?|docx|xlsx|pptx|word|powerpoint|excel|pdf)\b|办公文档|文档文件",
    "game": r"\b(?:games?|gameplay|engine)\b|游戏|引擎",
    "banner": r"\b(?:banners?|ads?|advertising)\b|横幅|广告",
    "notes": r"\b(?:obsidian|wikilinks?|notes?)\b|笔记|知识库",
    "orchestrate": r"\b(?:orchestrat\w*|pipeline)\b|编排平台|自动化测试编排",
    "skill_authoring": r"\b(?:creat\w*|writ\w*|edit\w*|design\w*|validat\w*)\s+(?:new\s+)?skills?\b|创建\s*skill|写\s*skill|检查\s*skill|技能编写|编写技能|校验\s*skill", 
}

CONCEPT_PATTERNS = {key: re.compile(pattern) for key, pattern in CONCEPTS.items()}
NEGATED_CONCEPTS = {key: re.compile(r"(?:不|不要|不再|无需|do not |don't |without )\s*(?:" + pattern + r")")
                    for key, pattern in CONCEPTS.items()}

# 技能名中的任务型概念表示入口意图，不把描述里的附带动作误当必要条件。
REQUIRED_NAME_INTENTS = ("audit", "build", "plan", "review", "verify", "refactor", "simplify")
BROAD_CODING = re.compile(
    r"use (?:on|for|in) any coding task|read this[^.]{0,60}before (?:a )?non-trivial task"
)

POSITIVE_HEADING = re.compile(r"^(?:scope|when to use|when .{0,30}use|usage|何时使用|适用范围|适用场景|一句话)(?:\s*[:：].*)?$", re.I)
NEGATIVE = re.compile(r"do not use when|don't use when|not covered|out of scope|不适用|不要使用|不用于", re.I)
RUNTIME_HEADING = re.compile(r"依赖|前置|compatibility|requirements|prerequisites|environment", re.I)
DOMAIN = re.compile(r"适用于\s*([^。\n]+)|(?:only for|specific to|designed for)\s+([^.!\n]+)", re.I)
DELIVERABLE = r"(?:prototypes?|demo|scenes?|web|pages?|applications?|apps?|presentations?|slides?|canvas|documents?|games?|banners?)"
CREATE_ACTION = re.compile(
    r"\b(?:build\w*|creat\w*|design\w*|implement\w*|ask(?:ed|s)?\s+for)\b"
    # 制作动作修饰交付物，不能跨过规范/示例等非交付物名词。
    r"(?:\s+(?!(?:guidelines?|standards?|principles?|rules?|specs?|specifications?|references?|templates?|examples?)\b)[\w-]+){0,2}\s+"
    + DELIVERABLE + r"\b|(?:开发|构建|制作|实现|做成)[^，。；]{0,8}"
    r"(?:原型|演示|场景|页面|网页|应用|动画|幻灯片|文档|游戏|横幅|画布)", re.I,
)


def concepts(text: str) -> set[str]:
    value = textutil.norm(text)
    return {key for key, pattern in CONCEPT_PATTERNS.items() if pattern.search(value)}


def tokens(text: str) -> set[str]:
    result = set(textutil.query_tokens(text))
    result.update("cx_" + item for item in concepts(text))
    return result


def indexed(text: str) -> str:
    return textutil.fts_tokens(text) + " " + " ".join("cx_" + item for item in sorted(concepts(text)))


@lru_cache(maxsize=512)
def _phrase_pattern(phrase: str):
    return re.compile(r"(?<![a-z0-9_])" + re.escape(phrase) + r"(?![a-z0-9_])")


def contains(text: str, phrase: str) -> bool:
    value, phrase = textutil.norm(text), textutil.norm(phrase)
    if phrase.isascii() and " " not in phrase:
        return bool(_phrase_pattern(phrase).search(value))
    return phrase in value


def invoked(text: str, name: str) -> bool:
    """技能名被显式调用时，不把 100x-status 当成 100x，也不被相邻中文吞掉。"""
    value, name = textutil.norm(text), textutil.norm(name)
    if not name:
        return False
    return bool(re.search(r"(?<![A-Za-z0-9_-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", value))


def extract(description: str, body: str, name: str = "") -> dict:
    """读取全部行，分类任务范围、排除条款和运行依赖，保留原文位置。"""
    evidence = [{"role": "positive", "line": 0, "section": "description", "text": description}]
    section = ""
    role = ""
    negative_level = 0
    fenced = False
    for number, raw in enumerate(body.splitlines(), 1):
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not line:
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)", line)
        if heading:
            level, section = len(heading[1]), heading[2]
            if level <= negative_level:
                negative_level = 0
            if NEGATIVE.search(section):
                negative_level = level
            role = ""
            if negative_level:
                role = "negative"
            else:
                if POSITIVE_HEADING.search(section):
                    role = "positive"
                if RUNTIME_HEADING.search(section):
                    role = "runtime"
            continue
        if NEGATIVE.search(line):
            role = "negative"
            evidence.append({"role": "negative", "line": number, "section": section, "text": line})
        elif role or re.search(r"\buse when\b|适用于|仅适用|只适用", line, re.I):
            evidence.append({"role": role or "positive", "line": number, "section": section, "text": line})

    positive = "\n".join(e["text"] for e in evidence if e["role"] == "positive")
    requirements = []
    # 平台边界从声明句抽取。离线任务输入是同一领域的另一种定位证据。
    for item in evidence:
        if item["role"] != "positive":
            continue
        if item["line"] and not POSITIVE_HEADING.search(item["section"]):
            continue
        for match in DOMAIN.finditer(item["text"]):
            clause = match[1] or match[2]
            names = re.findall(r"\b[A-Z][A-Za-z0-9]*(?:[.-][A-Za-z0-9]+)*\b|\b[a-z0-9]+(?:-[a-z0-9]+){2,}\b", clause)
            names.extend(re.findall(r"[\u4e00-\u9fff]{2,12}(?:云|平台|系统)", clause))
            names.extend(re.findall(r"\b[A-Z][a-z]+[A-Z][A-Za-z]+\b", re.split(r"[。\n]", description)[0]))
            if names:
                requirements.append({"kind": "domain", "any": list(dict.fromkeys(names)), "evidence": item})
    inputs = []
    input_section = False
    for line in body.splitlines():
        heading = re.match(r"^(#{1,6})\s+(.+)", line.strip())
        if heading:
            input_section = bool(re.fullmatch(r"输入|inputs?", heading[2], re.I))
        elif input_section and line.strip().startswith("|"):
            cells = [cell.strip(" *`") for cell in line.strip().strip("|").split("|")]
            if cells and re.search(r"历史|录制|capture|history|recording", cells[0], re.I) and re.search(
                r"离线|本地|offline|local", " ".join(cells), re.I
            ):
                inputs.append(cells[0])
    # 文档明确允许的离线输入整体替代领域定位，不满足单个领域别名。

    # A -> B 转换是双端条件，中文和英文共用格式提取。
    conversion = re.search(r"(?:把|将)(.+?)(?:转成|转为|转换成|转换为)([^。\n]+)", description)
    if conversion is None:
        conversion = re.search(r"\bconvert\s+(.+?)\s+(?:into|to)\s+([^\n]+)", description, re.I)
    if conversion:
        for kind, clause in zip(("source", "target"), conversion.groups()):
            # 目标括号里的部署平台和版本号不替代输出格式。
            if kind == "target":
                clause = re.sub(r"[（(][^）)]*[）)]", "", clause)
                clause = re.sub(r"\bv?\d+(?:\.\d+)+\b", "", clause)
            formats = re.findall(r"\b(?:[A-Za-z][A-Za-z0-9_-]*\.[a-z0-9]+|[A-Z][A-Za-z0-9]*(?:[.-][A-Za-z0-9]+)*)\b", clause)
            if kind == "source":
                formats.extend(re.findall(r"录制|录一下|recorder|capture|har", clause, re.I))
            if formats:
                requirements.append({"kind": kind, "any": list(dict.fromkeys(formats)), "evidence": evidence[0]})
    first = re.split(r"[。.!?](?:\s|$)|。", description, maxsplit=1)[0]
    if len(textutil.query_tokens(first)) < 4:
        first = description
    primary = concepts(first)
    # 只从正向入口提取概念必要条件，正文中的执行阶段不扩展入口意图。
    for concept in ("history", "disable", "recording", "compare", "diagram", "preview", "order",
                    "presentation", "browser", "review", "unattended", "canvas", "document", "game",
                    "banner", "notes", "orchestrate", "skill_authoring", "script_transform", "prototype_keep"):
        if concept in primary and not (concept == "browser" and "recording" in primary) and not (
            concept == "document" and any(word in textutil.norm(description) for word in ("spreadsheet", "csv", "table"))
        ) and not (
            concept == "document" and re.search(
                r"\b(?:plan|design|spec(?:ification)?|requirements?|architecture|roadmap)\s+documents?\b",
                description, re.I,
            )
        ):
            requirements.append({"kind": "intent", "concept": concept, "any": [], "evidence": evidence[0]})
    for concept in REQUIRED_NAME_INTENTS:
        if concept in concepts(name.replace("-", " ")) and not any(
            item.get("kind") == "intent" and item.get("concept") == concept for item in requirements
        ):
            requirements.append({"kind": "intent", "concept": concept, "any": [], "evidence": evidence[0]})
    creates_deliverable = bool(CREATE_ACTION.search(first))
    for item in evidence:
        if item["role"] == "negative":
            clause = re.split(r"——|—|\buse the\b|此场景|where|that is", item["text"], maxsplit=1, flags=re.I)[0]
            item["quoted"] = re.findall(r'["“]([^"”]+)["”]', clause)
            item["terms"] = textutil.query_tokens(clause)
    return {"name": name, "positive": positive, "primary": sorted(primary), "creates_deliverable": creates_deliverable,
            "offline_inputs": inputs, "requirements": requirements, "evidence": evidence,
            "broad_coding": bool(BROAD_CODING.search(textutil.norm(description)))}


def check(
    contract: dict,
    prompt: str,
    prompt_concepts: set[str] | None = None,
    prompt_terms: set[str] | None = None,
    explicit_names: list[str] | None = None,
) -> tuple[str | None, list[dict]]:
    """任务范围先验检查，不把运行时凭据误当作用户必须说出的路由词。"""
    discussed = bool(re.search(
        r"误召回|漏召回|不(?:能|要|应).*路由|路由.*(?:不对|错误)|这个.*(?:不对|适用于)|"
        r"wrong (?:skill|route)|false positive|do not (?:use|route)|"
        r"sidecar|自动显示触发|仅在显式|只在显式|scope\s*合同|概念映射|技能.{0,8}(?:触发|路由|范围)", prompt, re.I
    ))
    requirements = contract.get("requirements", [])
    if prompt_concepts is None:
        prompt_concepts = concepts(prompt)
    if prompt_terms is None:
        prompt_terms = set(textutil.query_tokens(prompt))
    offline_matched = [term for term in contract.get("offline_inputs", []) if contains(prompt, term)]
    explicit_name = invoked(prompt, contract.get("name", ""))
    if not explicit_name and explicit_names:
        explicit_name = any(invoked(prompt, name) for name in explicit_names if name)

    def matched_values(requirement: dict) -> list[str]:
        concept = requirement.get("concept")
        if concept:
            if concept in prompt_concepts:
                return [concept]
            return [concept] if requirement["kind"] == "intent" and explicit_name else []
        return [term for term in requirement["any"] if contains(prompt, term)]

    checks = [{"kind": r["kind"], "any": r["any"],
               "matched": matched_values(r),
               "offline_matched": offline_matched if r["kind"] == "domain" else [],
               "line": r["evidence"]["line"]} for r in requirements]
    if discussed and requirements:
        return "routing_feedback", checks
    if any(not item["matched"] and not item["offline_matched"] for item in checks):
        return "missing_required_scope", checks
    for requirement in requirements:
        concept = requirement.get("concept")
        if concept and NEGATED_CONCEPTS[concept].search(textutil.norm(prompt)):
            return "negated_required_intent", checks
    for item in contract.get("evidence", []):
        if item["role"] != "negative":
            continue
        if any(len(term) >= 4 and contains(prompt, term) for term in item.get("quoted", [])):
            return "excluded_scope", checks
        excluded = set(item.get("terms", []))
        overlap = excluded & prompt_terms
        if len(overlap) >= 4 and len(overlap) / max(1, len(excluded)) >= 0.7:
            return "excluded_scope", checks
    return None, checks
