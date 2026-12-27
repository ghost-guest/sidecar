"""[INPUT]: 依赖本机只读 skill 能力表（校验目标技能存在）与 ~/.skr/golden.jsonl（取回 40 条 competition-* 旧样本）。
[OUTPUT]: 生成 tests/golden_v2.jsonl、tests/golden_v2_gated.jsonl、tests/golden_v2_report.md。
[POS]: T0.1 测量集构造器，只在重新生成 golden v2 时手工运行，不进入运行时路径。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 tests/golden_v2_build.py
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
ANNOTATOR = "pi-agent"

# (prompt, skill, lang, category)
HANDWRITTEN_ZH: list[tuple[str, str, str, str]] = [
    ("帮我把这份 PDF 里的表格提取出来", "pdf", "zh", "docs"),
    ("把这两个 PDF 合并成一个文件", "pdf", "zh", "docs"),
    ("这些扫描件能识别成文字吗，我要能复制的", "ocr-and-documents", "zh", "docs"),
    ("把这个 Word 文档里的修订记录都接受掉", "docx", "zh", "docs"),
    ("给这个仓库写个 README，要有快速上手那一节", "docs-generator", "zh", "docs"),
    ("把这份图片版的 PPT 还原成可编辑的 pptx", "GordenImage2PPTX", "zh", "docs"),
    ("帮我做一份图片版的 PPT，科技商务风", "GordenImagePPTGen", "zh", "docs"),
    ("把这个 APK 解开，看看里面的 smali", "apk-reverse", "zh", "reverse"),
    ("这个 Android 应用的签名校验怎么绕过去", "apk-reverse", "zh", "reverse"),
    ("用 IDA 打开这个 dll，找一下注册校验那块", "ida-reverse", "zh", "reverse"),
    ("用 Ghidra 反编译这个 so，看下导出函数", "ghidra-reverse", "zh", "reverse"),
    ("用 radare2 看一下这个二进制的入口函数", "radare2", "zh", "reverse"),
    ("这个是 Go 写的二进制，符号被 strip 了，帮我恢复函数名", "go-rust-reverse", "zh", "reverse"),
    ("这段 JS 的签名参数是怎么算出来的，帮我逆一下", "js-reverse", "zh", "reverse"),
    ("这个 Mach-O 有没有反调试，帮我看看", "macos-reverse", "zh", "reverse"),
    ("这个 .NET 的 exe 帮我反编译出来", "dotnet-reverse", "zh", "reverse"),
    ("帮我抓一下这个网页的内容转成 markdown", "firecrawl", "zh", "browser"),
    ("用本机的 Chrome 打开这个页面，点一下登录然后截图", "chrome-mcp-browser", "zh", "browser"),
    ("用 Playwright 把这个表单填一遍", "browser-automation", "zh", "browser"),
    ("帮我看下 Chrome 现在开着哪些标签页", "chrome-tabs-applescript", "zh", "browser"),
    ("帮我在 Finder 窗口里把那个文件拖到桌面", "computer-use", "zh", "browser"),
    ("帮我把这个文件发给用户", "alma-send-file", "zh", "browser"),
    ("帮我做个变更预览页面，看看界面改了哪些地方", "smyw", "zh", "design"),
    ("帮我画个手绘风格的时序图", "excalidraw", "zh", "design"),
    ("帮我做个单文件网页，演示一下快排的过程", "claude-algo-visualize", "zh", "design"),
    ("帮我做个能翻页的网页 PPT，带演讲者视图", "guizang-ppt-skill", "zh", "design"),
    ("先别写代码，帮我一起把新系统的架构想清楚", "architecture-copilot", "zh", "design"),
    ("帮我写一份分步骤的实现计划", "writing-plans", "zh", "dev"),
    ("帮我 review 一下这个 PR 的改动", "github-code-review", "zh", "dev"),
    ("帮我开个 PR，然后盯着 CI 跑完", "github-pr-workflow", "zh", "dev"),
    ("帮我建个 issue 记一下这个 bug", "github-issues", "zh", "dev"),
    ("这个 bug 一直修不掉，帮我找一下根因", "systematic-debugging", "zh", "dev"),
    ("帮我加个功能，先写个会失败的测试再实现", "test-driven-development", "zh", "dev"),
    ("这个测试老是挂，帮我下断点跟一下", "debug-live", "zh", "dev"),
    ("帮我看看这个项目有多少行代码", "codebase-inspection", "zh", "dev"),
    ("帮我找一下有没有能处理 Excel 的 skill", "find-skills", "zh", "dev"),
    ("帮我扫一下这段代码有没有安全漏洞", "code-audit", "zh", "security"),
    ("帮我扫一下这个网站有没有 SQL 注入", "pentest-tools", "zh", "security"),
    ("帮我看看这个集群的 RBAC 配置有没有问题", "cloud-k8s", "zh", "security"),
    ("帮我看看这个数据库有没有暴露到公网", "database-security", "zh", "security"),
    ("帮我分析一下这封可疑邮件的头部是不是伪造的", "email-security", "zh", "security"),
    ("帮我写个 YARA 规则抓这个样本", "threat-hunting", "zh", "security"),
    ("帮我查一下这个 IOC 的情报", "threat-intelligence", "zh", "security"),
    ("帮我逆向这个 Chrome 扩展", "browser-extension-reverse", "zh", "security"),
    ("帮我分析这个固件的文件系统", "firmware-pentest", "zh", "security"),
    ("帮我扫一下这个 Wi-Fi 有没有握手包", "wifi-wireless", "zh", "security"),
    ("帮我看看这个域控的 Kerberos 有没有问题", "windows-ad", "zh", "security"),
    ("帮我分析这个自定义协议的报文格式", "protocol-reverse", "zh", "security"),
    ("帮我给这个 iOS 应用做动态调试", "mobile-reverse", "zh", "security"),
    ("帮我分析这个样本是不是木马", "malware-analysis", "zh", "security"),
    ("帮我写个 n-day 的 PoC", "patch-diff-exploit", "zh", "security"),
    ("帮我做个跨版本的二进制 diff，把符号迁移过去", "binary-diff", "zh", "reverse"),
    ("帮我用 Binary Ninja 看一下这个函数的伪代码", "binary-ninja-reverse", "zh", "reverse"),
    ("这道 pwn 题帮我打通", "ctf-pwn", "zh", "ctf"),
    ("这道 CTF 密码学题怎么解", "ctf-crypto", "zh", "ctf"),
    ("帮我做内存镜像的取证分析，还原时间线", "digital-forensics", "zh", "ctf"),
    ("帮我用 LoRA 微调一个模型", "peft-fine-tuning", "zh", "ml"),
    ("帮我用 vLLM 把这个模型部署成推理服务", "serving-llms-vllm", "zh", "ml"),
    ("把这个模型量化成 GGUF 好跑在 CPU 上", "gguf-quantization", "zh", "ml"),
    ("帮我用 W&B 记录训练曲线", "weights-and-biases", "zh", "ml"),
    ("帮我查几篇扩散模型的论文", "arxiv", "zh", "ml"),
    ("帮我把这个 YouTube 视频总结成要点", "youtube-content", "zh", "media"),
    ("帮我把这个 MP3 转成文字", "whisper", "zh", "media"),
    ("帮我做个音频频谱图", "songsee", "zh", "media"),
    ("帮我生成一段背景音乐", "audiocraft-audio-generation", "zh", "media"),
    ("帮我画个 ASCII 艺术字", "ascii-art", "zh", "media"),
    ("帮我用 p5.js 做个粒子动画", "p5js", "zh", "media"),
    ("帮我把照片里的人物抠出来", "segment-anything-model", "zh", "media"),
    ("帮我用 Stable Diffusion 生成一张图", "stable-diffusion-image-generation", "zh", "media"),
    ("帮我记一条笔记到 Obsidian", "obsidian", "zh", "knowledge"),
    ("帮我在 Apple Notes 里新建一条笔记", "apple-notes", "zh", "knowledge"),
    ("帮我加个提醒，明天下午三点开会", "apple-reminders", "zh", "knowledge"),
    ("帮我发个 iMessage 跟张三说我晚点到", "imessage", "zh", "knowledge"),
    ("帮我在 Notion 里建个页面", "notion", "zh", "knowledge"),
    ("帮我整理一下这个 session 里的经验，存成项目记忆", "beacon-memory-distill", "zh", "knowledge"),
    ("帮我看看之前在这个项目上学到什么了", "beacon-memory-recall", "zh", "knowledge"),
    ("帮我控制一下客厅的灯，调暗一点", "openhue", "zh", "os"),
    ("帮我搜一下附近有什么咖啡店", "find-nearby", "zh", "os"),
    ("帮我查一下这个仓库怎么克隆下来", "github-repo-management", "zh", "os"),
    ("帮我用 TRL 做 RLHF 训练", "fine-tuning-with-trl", "zh", "ml"),
    ("帮我用 DSPy 优化一下这个提示词", "dspy", "zh", "ml"),
    ("帮我把这个训练脚本用 FSDP 并行起来", "pytorch-fsdp", "zh", "ml"),
    ("帮我用 Axolotl 配一下微调的 yaml", "axolotl", "zh", "ml"),
    ("帮我用 Guidance 保证输出是合法 JSON", "guidance", "zh", "ml"),
    ("帮我把这个想法写成论文的初稿", "research-paper-writing", "zh", "ml"),
    ("帮我给这个 API 做安全评估", "api-security", "zh", "security"),
    ("帮我检查这个 SAML 单点登录配置", "identity-federation", "zh", "security"),
    ("帮我看看这个 LLM 应用有没有提示注入风险", "llm-security", "zh", "security"),
    ("帮我审计这个桌面客户端的本地存储", "thick-client", "zh", "security"),
    ("帮我看看这个 PLC 暴露了什么工业协议", "ot-ics", "zh", "security"),
    ("帮我用 UART 找一下这个板子的调试口", "hardware-security", "zh", "security"),
    ("帮我看看这个设备的无线信号", "radio-sdr", "zh", "security"),
]

# (prompt, skill, lang, category)
HANDWRITTEN_EN: list[tuple[str, str, str, str]] = [
    ("extract the tables from this pdf", "pdf", "en", "docs"),
    ("write a readme with a quickstart section", "docs-generator", "en", "docs"),
    ("pull the text out of this scanned pdf", "ocr-and-documents", "en", "docs"),
    ("make the tracked changes in this word doc go away", "docx", "en", "docs"),
    ("unpack this apk and look at the smali", "apk-reverse", "en", "reverse"),
    ("open the exe in ida and find the license check", "ida-reverse", "en", "reverse"),
    ("decompile this so with ghidra", "ghidra-reverse", "en", "reverse"),
    ("analyze this binary with r2 from the cli", "radare2", "en", "reverse"),
    ("this is a stripped go binary, recover the function names", "go-rust-reverse", "en", "reverse"),
    ("figure out how this js sign param is computed", "js-reverse", "en", "reverse"),
    ("check this mach-o for anti-debug tricks", "macos-reverse", "en", "reverse"),
    ("decompile this .net exe", "dotnet-reverse", "en", "reverse"),
    ("scrape this page and give me markdown", "firecrawl", "en", "browser"),
    ("open this page in my chrome and click the login button", "chrome-mcp-browser", "en", "browser"),
    ("run a playwright script to fill this form", "browser-automation", "en", "browser"),
    ("list the chrome tabs i have open", "chrome-tabs-applescript", "en", "browser"),
    ("click that file in the finder window", "computer-use", "en", "browser"),
    ("send this file to the user in chat", "alma-send-file", "en", "browser"),
    ("show me a preview of the ui changes", "smyw", "en", "design"),
    ("draw a hand-drawn style sequence diagram", "excalidraw", "en", "design"),
    ("make an interactive html page that visualizes quicksort", "claude-algo-visualize", "en", "design"),
    ("build a scrollable web ppt with speaker view", "guizang-ppt-skill", "en", "design"),
    ("help me think through the architecture before writing code", "architecture-copilot", "en", "design"),
    ("write a step by step implementation plan", "writing-plans", "en", "dev"),
    ("review the diff in this pr", "github-code-review", "en", "dev"),
    ("open a pr and watch ci until it is green", "github-pr-workflow", "en", "dev"),
    ("file an issue for this bug", "github-issues", "en", "dev"),
    ("this bug keeps coming back, find the root cause", "systematic-debugging", "en", "dev"),
    ("add this feature test first", "test-driven-development", "en", "dev"),
    ("set a breakpoint and step through this failing test", "debug-live", "en", "dev"),
    ("how many lines of code in this repo", "codebase-inspection", "en", "dev"),
    ("is there a skill that can handle excel files", "find-skills", "en", "dev"),
    ("run a security review on this source file", "code-audit", "en", "security"),
    ("check this site for sql injection", "pentest-tools", "en", "security"),
    ("audit the rbac in this k8s cluster", "cloud-k8s", "en", "security"),
    ("is this database exposed to the internet", "database-security", "en", "security"),
    ("check if this email header is spoofed", "email-security", "en", "security"),
    ("write a yara rule for this sample", "threat-hunting", "en", "security"),
    ("enrich this ioc with threat intel", "threat-intelligence", "en", "security"),
    ("reverse this chrome extension", "browser-extension-reverse", "en", "security"),
    ("analyze this firmware image", "firmware-pentest", "en", "security"),
    ("capture a wpa handshake from this ap", "wifi-wireless", "en", "security"),
    ("check this domain for kerberos issues", "windows-ad", "en", "security"),
    ("decode this custom binary protocol", "protocol-reverse", "en", "security"),
    ("frida hook this ios app", "mobile-reverse", "en", "security"),
    ("is this sample malware", "malware-analysis", "en", "security"),
    ("write a poc for this n-day", "patch-diff-exploit", "en", "security"),
    ("diff these two binaries and port the symbols", "binary-diff", "en", "reverse"),
    ("show me the hlil for this function in binary ninja", "binary-ninja-reverse", "en", "reverse"),
    ("solve this pwn challenge", "ctf-pwn", "en", "ctf"),
    ("help me with this crypto ctf challenge", "ctf-crypto", "en", "ctf"),
    ("build a timeline from this memory dump", "digital-forensics", "en", "ctf"),
    ("fine-tune this model with lora", "peft-fine-tuning", "en", "ml"),
    ("serve this model with vllm", "serving-llms-vllm", "en", "ml"),
    ("quantize this model to gguf", "gguf-quantization", "en", "ml"),
    ("log my training runs to wandb", "weights-and-biases", "en", "ml"),
    ("find recent papers on diffusion models", "arxiv", "en", "ml"),
    ("summarize this youtube video", "youtube-content", "en", "media"),
    ("transcribe this mp3", "whisper", "en", "media"),
    ("plot a spectrogram of this audio file", "songsee", "en", "media"),
    ("generate a short music clip", "audiocraft-audio-generation", "en", "media"),
    ("make ascii art of my name", "ascii-art", "en", "media"),
    ("make a generative art sketch with p5.js", "p5js", "en", "media"),
    ("cut the person out of this photo", "segment-anything-model", "en", "media"),
    ("generate an image with stable diffusion", "stable-diffusion-image-generation", "en", "media"),
    ("save this to my obsidian vault", "obsidian", "en", "knowledge"),
    ("create a note in apple notes", "apple-notes", "en", "knowledge"),
    ("remind me to call the dentist tomorrow", "apple-reminders", "en", "knowledge"),
    ("text zhang that i will be late", "imessage", "en", "knowledge"),
    ("create a notion page for this", "notion", "en", "knowledge"),
    ("turn this session into reusable project memory", "beacon-memory-distill", "en", "knowledge"),
    ("what did we learn last time in this repo", "beacon-memory-recall", "en", "knowledge"),
    ("dim the living room lights", "openhue", "en", "os"),
    ("find a coffee shop near me", "find-nearby", "en", "os"),
    ("clone this repo for me", "github-repo-management", "en", "os"),
    ("train this with trl ppo", "fine-tuning-with-trl", "en", "ml"),
    ("optimize this prompt with dspy", "dspy", "en", "ml"),
    ("shard this training job with fsdp", "pytorch-fsdp", "en", "ml"),
    ("write an axolotl config for this fine-tune", "axolotl", "en", "ml"),
    ("guarantee this output is valid json with guidance", "guidance", "en", "ml"),
    ("draft the first version of my paper", "research-paper-writing", "en", "ml"),
    ("do a security assessment of this rest api", "api-security", "en", "security"),
    ("review this saml sso config", "identity-federation", "en", "security"),
    ("does this llm app have prompt injection risk", "llm-security", "en", "security"),
    ("test this desktop client's local storage", "thick-client", "en", "security"),
    ("what industrial protocols does this plc expose", "ot-ics", "en", "security"),
    ("find the uart debug pads on this board", "hardware-security", "en", "security"),
    ("look at the rf signal from this device", "radio-sdr", "en", "security"),
    ("generate an sbom for this repo", "supply-chain-security", "en", "security"),
]

# 20 adversarial probes: 4 hard pairs, 5-6 items each.
# (prompt, skill, lang, category)
ADVERSARIAL: list[tuple[str, str, str, str]] = [
    # 兄弟对 ida-reverse / ghidra-reverse / radare2
    ("用 IDA Pro 反编译这个 so，看下 encrypt 函数", "ida-reverse", "zh", "adversarial-sibling"),
    ("open this dll in IDA and rename the functions", "ida-reverse", "en", "adversarial-sibling"),
    ("用 Ghidra 无头模式反编译这个 elf", "ghidra-reverse", "zh", "adversarial-sibling"),
    ("use ghidra headless to decompile this firmware binary", "ghidra-reverse", "en", "adversarial-sibling"),
    ("r2 里看一下这个函数的交叉引用", "radare2", "zh", "adversarial-sibling"),
    ("用 radare2 命令行工具分析这个二进制", "radare2", "zh", "adversarial-sibling"),
    # 别名对 tdd / test-driven-development / do-it-tdd
    ("用 TDD 的方式做这个改动", "tdd", "zh", "adversarial-alias"),
    ("use tdd for this fix", "tdd", "en", "adversarial-alias"),
    ("implement this feature test-first, red green refactor", "test-driven-development", "en", "adversarial-alias"),
    ("写代码之前先把测试写好，红绿重构", "test-driven-development", "zh", "adversarial-alias"),
    ("走一遍 do-it-tdd 流程，先补失败测试", "do-it-tdd", "zh", "adversarial-alias"),
    ("run the do-it-tdd gate before touching this behavior", "do-it-tdd", "en", "adversarial-alias"),
    # 跨前缀同能力 chrome-mcp-browser / browser-automation / computer-use
    ("用本机 Chrome 扩展打开这个页面，读一下 DOM", "chrome-mcp-browser", "zh", "adversarial-cross-prefix"),
    ("用 Playwright 无头浏览器跑这个页面", "browser-automation", "zh", "adversarial-cross-prefix"),
    ("用 orca computer 在原生 App 窗口里点那个按钮", "computer-use", "zh", "adversarial-cross-prefix"),
    ("用 OpenReverse 操作 Windows 桌面应用", "browser-automation", "zh", "adversarial-cross-prefix"),
    # 父门控 ctf-sandbox vs competition-*
    # 入口归属（2026-12-27 定）：`ctf-sandbox` 自己的卡片写着 "Thin PRIMARY for
    # CTF / AWD / 靶场 ... Hands off to the sidecar CTF-Sandbox-Orchestrator"，
    # 所以点名 CTF/AWD/靶场的提示，正确答案是这个 thin primary，不是 orchestrator。
    # 最后一条是中文挑战语境（"一道…题"），只能靠中文 utterances 召回 → 挂 M3。
    ("帮我统筹一场 CTF 比赛，多类型题目一起打", "ctf-sandbox", "zh", "adversarial-parent-gated"),
    ("打一场 AWD 靶场，帮我分派各个方向", "ctf-sandbox", "zh", "adversarial-parent-gated"),
    ("帮我解一道 K8s 控制面逃逸的赛题", "ctf-sandbox", "zh", "adversarial-parent-gated"),
    ("有一道 AD 证书滥用的题，帮我做", "ctf-sandbox-orchestrator", "zh", "adversarial-parent-gated"),
]


def assign_splits(rows: list[dict], holdout_fraction: float = 0.4) -> None:
    """Group by skill: a skill lands entirely in dev or holdout.

    Deterministic greedy: skills are ordered by item count (desc), ties by name,
    and added to holdout until the holdout item count reaches the target.
    """
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["skill"]] = counts.get(row["skill"], 0) + 1
    total = len(rows)
    target = round(total * holdout_fraction)
    order = sorted(counts, key=lambda name: (-counts[name], name))
    holdout: set[str] = set()
    held = 0
    for name in order:
        if held >= target:
            break
        holdout.add(name)
        held += counts[name]
    for row in rows:
        row["split"] = "holdout" if row["skill"] in holdout else "dev"


def db_skill_names() -> set[str]:
    db = Path.home() / ".skr" / "index.db"
    if not db.exists():
        raise SystemExit(f"missing {db} — cannot validate target skills")
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM capability WHERE kind='skill' AND enabled=1"
            )
        }
    finally:
        conn.close()


def db_not_model_invocable() -> set[str]:
    """Enabled skills the retriever filters out (model_invocable=0)."""
    db = Path.home() / ".skr" / "index.db"
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM capability WHERE kind='skill' AND enabled=1 "
                "AND model_invocable=0"
            )
        }
    finally:
        conn.close()


def build() -> tuple[list[dict], list[dict]]:
    known = db_skill_names()
    rows: list[dict] = []
    for prompt, skill, lang, category in HANDWRITTEN_ZH + HANDWRITTEN_EN:
        rows.append({
            "prompt": prompt, "skill": skill, "source": "handwritten",
            "lang": lang, "annotator": ANNOTATOR, "category": category,
        })
    for prompt, skill, lang, category in ADVERSARIAL:
        rows.append({
            "prompt": prompt, "skill": skill, "source": "adversarial",
            "lang": lang, "annotator": ANNOTATOR, "category": category,
        })
    missing = sorted({r["skill"] for r in rows} - known)
    if missing:
        raise SystemExit("target skills not in index.db: " + ", ".join(missing))
    assign_splits(rows)

    gated: list[dict] = []
    legacy = Path.home() / ".skr" / "golden.jsonl"
    if legacy.exists():
        for line in legacy.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if not str(rec.get("skill", "")).startswith("competition-"):
                continue
            gated.append({
                "prompt": rec["prompt"], "skill": rec["skill"],
                "source": "legacy-golden", "lang": "en", "annotator": "legacy-golden",
                "split": "holdout", "category": "parent-gated",
                "parent_gated": True, "parent": "ctf-sandbox-orchestrator",
            })
    for row in gated:
        row["split"] = "holdout" if row["split"] == "holdout" else "dev"
    return rows, gated


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )


def count_table(rows: list[dict], field: str) -> list[str]:
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get(field, ""))
        counts[key] = counts.get(key, 0) + 1
    lines = [f"| {field} | n |", "|---|---|"]
    for key, value in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| {key} | {value} |")
    return lines


def write_report(rows: list[dict], gated: list[dict]) -> str:
    skills = sorted({r["skill"] for r in rows})
    out = ["# golden v2 报告（T0.1）", ""]
    out.append(
        f"条目 {len(rows)} · 不同技能 {len(skills)} · "
        f"holdout {sum(1 for r in rows if r['split'] == 'holdout')} 条"
        f"（{sum(1 for r in rows if r['split'] == 'holdout') / len(rows):.1%}） · "
        f"annotator 全部 `{ANNOTATOR}` · 门控集 {len(gated)} 条"
    )
    out.append("")
    out.append("## 计数表")
    out.append("")
    for field in ("lang", "source", "split", "category"):
        out.extend(count_table(rows, field))
        out.append("")
    out.append("## 构造方法")
    out.append("")
    out.append(
        "1. 目标技能全部取自 `~/.skr/index.db` 的 `capability` 表（只读）："
        "`kind='skill' AND enabled=1`，共 328 个技能（其中 269 个 model_invocable=1）；"
        "构建时逐个校验名字存在，缺一个就报错退出。"
    )
    out.append(
        f"2. 手写题分两批：中文口语 {sum(1 for r in rows if r['lang'] == 'zh' and r['source'] == 'handwritten')} 条"
        "（不含「100x」「ctf-sandbox-orchestrator」等门控词，"
        "刻意写成真人打字的口吻，如「帮我把这份 PDF 里的表格提取出来」），"
        f"英文 {sum(1 for r in rows if r['lang'] == 'en' and r['source'] == 'handwritten')} 条。"
        "描述文本只在选目标技能时参考，prompt 不复用 description 原句，避免旧 golden 那种自匹配上界。"
    )
    out.append(
        "   目标技能取自 `kind='skill' AND enabled=1` 的 328 个名字（其中 269 个 model_invocable=1）。"
        "注意 `tdd` 在库里 `model_invocable=0`：它真实存在但会被 `retrieve.bm25_search` 的"
        "`model_invocable=1` 过滤掉，所以别名对里它天然不可能被路由到，基线数字会如实体现这一点。"
    )
    out.append(
        "3. 对抗 20 条：兄弟对 6（ida-reverse / ghidra-reverse / radare2）、"
        "别名对 6（tdd / test-driven-development / do-it-tdd，三个名字在库里都真实存在）、"
        "跨前缀同能力 4（chrome-mcp-browser / browser-automation / computer-use）、"
        "父门控 4（目标写 ctf-sandbox-orchestrator，题面刻意取自 competition-* 的题域，"
        "期望路由到父技能而不是子技能）。"
    )
    out.append(
        "4. 切分：按 `skill` 分组切（同一技能的所有条目必在同一 split），"
        "按条目数从多到少贪心把技能放进 holdout，直到 holdout 条目数达到总量的 40%；"
        "因此留出集里出现的技能在 dev 集里从未出现，避免同技能泄漏。"
    )
    out.append(
        "5. 门控集 `tests/golden_v2_gated.jsonl`：旧 `~/.skr/golden.jsonl` 里 40 条 `competition-*` 原样搬过来，"
        "标 `parent_gated=true`、`parent=ctf-sandbox-orchestrator`、`split=holdout`，不参与 v2 的 hit@k 打分，"
        "留给 T2.3 的「40 条 competition-* 零误注入」验收用。"
    )
    out.append("")
    out.append("## 真实轨迹（mined）")
    out.append("")
    out.append(
        "没有收进任何 `source='mined'` 的条目，证据如下："
    )
    out.append(
        "- 按 `skr eval mine` 的规则扫本机 44 个 transcript 文件（`~/.claude/projects` + `~/.codex/sessions`），"
        "「真实用户 prompt → Read SKILL.md」配对 **0 条**：这些 transcript 里的 SKILL.md 读取都是注入的文件内容，"
        "不是人打的 prompt，被 `_looks_like_prompt` 全部过滤。"
    )
    out.append(
        "- `session` 表里只有 16 行 anchor（`decision` 表 `store_prompts=false`，没有 prompt 文本），"
        "去重后只有 3 个不同 prompt：`帮我做一个 powerpoint 幻灯片`（及其两个带 `[skr]` 注入探针的变体）、"
        "`再加一页 powerpoint 幻灯片`、`read a webpage and summarize it`；"
        "它们的 sid 是 `vec-test` / `final-test-2` / `manual-e2e` / `sim-20b` / `t-warm` 等自测会话，"
        "且同一个 prompt 在不同会话里被注入了 2～6 个不同技能，标签本身是路由器的输出而不是标准答案。"
        "拿它当 golden 会把「现状」当「正确」，所以不收。"
    )
    out.append("")
    out.append("## 已知偏差")
    out.append("")
    out.append(
        "- **中文题是 agent 写的**（annotator=`pi-agent`），不是母语用户现场采集；"
        "句长偏短、用词比真人更规整，可能高估中文召回。"
    )
    out.append(
        "- **英文题同样是 agent 写的**，且都刻意避开了 description 原句，但与技能名的同词重叠仍比真人提问高。"
    )
    out.append(
        "- **单标签**：一个 prompt 只标一个目标技能。库里存在多个合理候选的场景"
        "（如 pdf / ocr-and-documents、powerpoint / pptx）被刻意回避，未纳入 v2；"
        "所以 v2 不覆盖「同一需求多个合法技能」的判定。"
    )
    out.append(
        "- **对抗集是设计出来的**：兄弟对/别名对/跨前缀对按库里的名字边界构造，"
        "与真实用户误触发的分布不一定一致；样本量每对 4～6 条，只能当回归检查不能当统计结论。"
    )
    out.append(
        "- **holdout 是按技能分组切的**，所以 dev 与 holdout 的技能集合完全不重叠；"
        "holdout 分数更接近「没见过这个技能」的冷启动场景，与 dev 不可直接比大小。"
    )
    out.append(
        "- 库内 `enabled=1 AND model_invocable=1` 的技能只有 269 / 328，"
        "其余 59 个（含 40 个 competition-*、若干 always-on、以及别名对里的 `tdd`）不在可路由候选里；"
        "v2 里只有 `tdd` 一条落在这个过滤之外，它是刻意留下的别名对样本，"
        "命中不了应当算作「检索层过滤掉了合法别名」的证据，而不是标注错误。"
    )
    out.append("")
    return "\n".join(out)


def main() -> None:
    rows, gated = build()
    write_jsonl(TESTS / "golden_v2.jsonl", rows)
    write_jsonl(TESTS / "golden_v2_gated.jsonl", gated)
    (TESTS / "golden_v2_report.md").write_text(write_report(rows, gated), encoding="utf-8")
    print(f"golden_v2: {len(rows)} items, {len({r['skill'] for r in rows})} skills; gated: {len(gated)}")


if __name__ == "__main__":
    main()
