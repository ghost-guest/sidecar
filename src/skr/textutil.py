"""Text utilities: frontmatter parsing, CJK-aware tokenization, chunking.

Everything here is dependency-free and deterministic so the lean tier works
with a bare Python install.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\u3040-\u30ff\uac00-\ud7af]"
)


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()


def norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").lower()


def approx_tokens(text: str) -> int:
    """Cheap token estimate: ~4 chars/token latin, ~1.6 chars/token CJK."""
    if not text:
        return 0
    cjk = len(CJK_RE.findall(text))
    other = max(0, len(text) - cjk)
    return max(1, int(cjk / 1.6 + other / 4.0))


# --------------------------------------------------------------------------
# tokenization for SQLite FTS5 (BM25)
# --------------------------------------------------------------------------

def fts_tokens(text: str) -> str:
    """Turn raw text into space-separated FTS tokens.

    CJK has no spaces, so FTS5's unicode61 tokenizer would treat a whole
    sentence as one token. We emit character bigrams instead, which gives
    usable BM25 behaviour for Chinese/Japanese/Korean without any dependency.
    """
    text = norm(text)
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if CJK_RE.match(ch):
            j = i
            while j < n and CJK_RE.match(text[j]):
                j += 1
            run = text[i:j]
            if len(run) == 1:
                out.append(run)
            else:
                out.extend(run[k:k + 2] for k in range(len(run) - 1))
            i = j
        else:
            j = i
            while j < n and not CJK_RE.match(text[j]):
                j += 1
            for word in re.findall(r"[a-z0-9_]{2,}", text[i:j]):
                out.append(word)
            i = j
    return " ".join(out)


# tokens that carry no routing signal; filtered out of queries
QUERY_STOP: set[str] = {
    # english
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "have", "has", "had", "not", "but", "you", "your", "our", "its", "can",
    "will", "would", "should", "could", "into", "about", "when", "what",
    "how", "why", "who", "use", "using", "used", "please", "help", "need",
    "want", "make", "get", "some", "any", "all", "one", "two", "is", "to",
    "of", "in", "on", "it", "be", "as", "at", "by", "or", "an", "a", "do",
    # chinese bigrams (CJK bigram tokenizer)
    "帮我", "我把", "把这", "这个", "一个", "可以", "怎么", "如何", "什么",
    "我的", "你的", "我们", "你们", "一下", "请帮", "需要", "现在", "然后",
    "就是", "还是", "如果", "因为", "所以", "但是", "以及", "进行", "用于",
    "上的", "的浏", "写一", "一个", "下吧", "帮我", "给我", "我要", "我想",
}


def query_tokens(prompt: str, keep_stop: bool = False) -> list[str]:
    toks = fts_tokens(prompt).split()
    seen: set[str] = set()
    out: list[str] = []
    for t in toks:
        if t in seen:
            continue
        if not keep_stop and t in QUERY_STOP:
            continue
        seen.add(t)
        out.append(t)
    return out


def match_query(prompt: str, max_terms: int = 32) -> str:
    """Build a safe FTS5 MATCH expression: OR of quoted tokens."""
    toks = query_tokens(prompt)[:max_terms]
    if not toks:  # everything was a stop word: fall back to raw tokens
        toks = query_tokens(prompt, keep_stop=True)[:max_terms]
    if not toks:
        return ""
    return " OR ".join('"' + t.replace('"', "") + '"' for t in toks)


# --------------------------------------------------------------------------
# YAML-subset frontmatter
# --------------------------------------------------------------------------

_FM_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.S)


def split_frontmatter(text: str) -> tuple[dict, str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    m = _FM_RE.match(text)
    if not m:
        return {}, text
    return parse_yaml_subset(m.group(1)), text[m.end():]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _scalar(raw: str):
    s = raw.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"') and len(s) > 1) or (
        s.startswith("'") and s.endswith("'") and len(s) > 1
    ):
        s = s[1:-1]
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    return s


def parse_yaml_subset(src: str) -> dict:
    """Parse the small YAML subset used by SKILL.md frontmatter."""
    root: dict = {}
    stack: list[tuple[int, dict]] = [(-1, root)]
    lines = src.split("\n")
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        ind = _indent(raw)
        line = raw.strip()
        while len(stack) > 1 and ind <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]

        if line.startswith("- "):
            continue  # top-level list items are not used by skr

        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()

        if val in ("|", ">", "|-", ">-", "|+", ">+"):
            buf: list[str] = []
            while i < len(lines):
                nl = lines[i]
                if not nl.strip():
                    buf.append("")
                    i += 1
                    continue
                if _indent(nl) <= ind:
                    break
                buf.append(nl)
                i += 1
            nonempty = [b for b in buf if b.strip()]
            cut = min((_indent(b) for b in nonempty), default=0)
            txt = "\n".join(b[cut:] if len(b) >= cut else b for b in buf).strip("\n")
            container[key] = txt if val.startswith("|") else " ".join(txt.split())
            continue

        if val == "":
            # nested block: list of scalars, or a nested mapping
            nxt_idx = i
            while nxt_idx < len(lines) and not lines[nxt_idx].strip():
                nxt_idx += 1
            nxt = lines[nxt_idx] if nxt_idx < len(lines) else ""
            if nxt and _indent(nxt) > ind and nxt.strip().startswith("- "):
                items: list[str] = []
                while i < len(lines):
                    nl = lines[i]
                    if not nl.strip():
                        i += 1
                        continue
                    if _indent(nl) <= ind:
                        break
                    if nl.strip().startswith("- "):
                        items.append(str(_scalar(nl.strip()[2:])))
                        i += 1
                    else:
                        break
                container[key] = items
            elif nxt and _indent(nxt) > ind:
                child: dict = {}
                container[key] = child
                stack.append((ind, child))
            else:
                container[key] = ""
            continue

        container[key] = _scalar(val)
    return root


# --------------------------------------------------------------------------
# body digest + chunking
# --------------------------------------------------------------------------

def headings(body: str, limit: int = 40) -> list[str]:
    out = []
    for line in body.split("\n"):
        m = re.match(r"^(#{1,4})\s+(.+?)\s*$", line)
        if m:
            out.append(m.group(2).strip())
            if len(out) >= limit:
                break
    return out


def body_digest(body: str, max_chars: int = 1400) -> str:
    """Headings (the strongest routing signal) + an opening excerpt."""
    hs = headings(body)
    head = " | ".join(hs)
    excerpt = re.sub(r"\s+", " ", body[:max_chars]).strip()
    if head:
        return (head + "\n" + excerpt)[: max_chars + 500]
    return excerpt


def chunk_body(body: str, max_chars: int = 2600) -> list[str]:
    """Split by `##` headings, then by paragraphs when a section is long."""
    sections: list[str] = []
    cur: list[str] = []
    for line in body.split("\n"):
        if re.match(r"^#{1,2}\s+", line) and cur:
            sections.append("\n".join(cur).strip())
            cur = [line]
        else:
            cur.append(line)
    if cur:
        sections.append("\n".join(cur).strip())

    out: list[str] = []
    for sec in sections:
        if not sec:
            continue
        if len(sec) <= max_chars:
            out.append(sec)
            continue
        paras = re.split(r"\n\s*\n", sec)
        buf = ""
        for p in paras:
            if len(buf) + len(p) + 2 <= max_chars:
                buf = (buf + "\n\n" + p).strip()
            else:
                if buf:
                    out.append(buf)
                while len(p) > max_chars:
                    out.append(p[:max_chars])
                    p = p[max_chars:]
                buf = p
        if buf:
            out.append(buf)
    return out


# --------------------------------------------------------------------------
# lexical similarity (used for drift detection when no vectors exist)
# --------------------------------------------------------------------------

_STOP = set("""
the a an and or of to in on for with is are was were be been it this that
用 把 的 了 和 与 在 是 我 你 他 她 请 帮 怎么 如何 一个 这 那
""".split())


def content_terms(text: str) -> set[str]:
    return {t for t in query_tokens(text) if t not in _STOP}


def lexical_similarity(a: str, b: str) -> float:
    ta, tb = content_terms(a), content_terms(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    return inter / max(1, min(len(ta), len(tb)))
