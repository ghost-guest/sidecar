"""[INPUT]: 依赖标准库 urllib/json/tomllib、paths 宿主配置路径与 config 的 [llm] 段。
[OUTPUT]: 提供 provider 解析（endpoint/model/api/key/source）、openai/anthropic 方言 chat 与 key 脱敏。
[POS]: 传输层，只有 compile_llm 调用；不含任何路由或评分逻辑。
[PROTOCOL]: Update this header on change, then check AGENTS.md

key 只从环境变量（SKR_LLM_API_KEY 或宿主 ANTHROPIC_AUTH_TOKEN / OPENAI_API_KEY）读取，
永不写盘、入库、进卡片；所有日志与 trace 走 redact()。
"""
from __future__ import annotations

import json
import os
import re
import socket
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import config as cfgmod
from . import paths

# 解析来源，写进 Provider.source 与 compile_log 的 trace
SOURCE_ENV = "env"                  # SKR_LLM_ENDPOINT / MODEL / API
SOURCE_CONFIG = "config"            # [llm] endpoint/model/api
SOURCE_HOST_ANTHROPIC = "host:anthropic"
SOURCE_HOST_OPENAI = "host:openai"
SOURCE_CLAUDE_SETTINGS = "claude-settings"
SOURCE_CODEX = "codex"
SOURCE_OFF = "off"                  # llm.mode = "off"
SOURCE_NONE = "none"                # 解析不到任何端点

API_OPENAI = "openai"
API_ANTHROPIC = "anthropic"

KEY_ENV = "SKR_LLM_API_KEY"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 800
REDACT_MASK = "sk-…xxxx"

_SK_RE = re.compile(r"sk-[A-Za-z0-9_\-]{4,}")
_GHP_RE = re.compile(r"gh[pousr]_[A-Za-z0-9]{8,}")
_HEADER_KEY_RE = re.compile(
    r"(?i)(x-api-key\"?\s*[:=]\s*\"?)([^\s\"',}]+)"
)
_AUTH_RE = re.compile(
    r"(?i)(authorization\"?\s*[:=]\s*\"?(?:bearer\s+)?)([^\s\"',}]+)"
)

_NOT_CONFIGURED = (
    "未配置 LLM 端点（[llm] mode=custom 时请填 endpoint，"
    "或设置 SKR_LLM_ENDPOINT / ANTHROPIC_BASE_URL / OPENAI_BASE_URL）"
)


# --------------------------------------------------------------------------
# redaction
# --------------------------------------------------------------------------

def _known_secrets() -> list[str]:
    out: list[str] = []
    for name in (KEY_ENV, "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        value = os.environ.get(name) or ""
        if len(value) >= 6:
            out.append(value)
    return out


def redact(text) -> str:
    """把任何看起来像 key 的值替换成 sk-…xxxx。幂等。"""
    if not text:
        return ""
    out = str(text)
    for secret in _known_secrets():
        out = out.replace(secret, REDACT_MASK)
    out = _SK_RE.sub(REDACT_MASK, out)
    out = _GHP_RE.sub(REDACT_MASK, out)
    out = _HEADER_KEY_RE.sub(lambda m: m.group(1) + REDACT_MASK, out)
    out = _AUTH_RE.sub(lambda m: m.group(1) + REDACT_MASK, out)
    return out


# --------------------------------------------------------------------------
# provider
# --------------------------------------------------------------------------

class LLMError(RuntimeError):
    """传输层错误；message 已是可读中文，且过了一遍 redact()。"""

    def __init__(self, message: str, status: int | None = None, code: str = "error"):
        super().__init__(redact(message))
        self.status = status
        self.code = code


@dataclass
class Provider:
    endpoint: str = ""
    model: str = ""
    api: str = API_OPENAI         # 已解析的具体方言，不会留 "auto"
    key: str = field(default="", repr=False)   # 只来自环境变量；repr 不含
    source: str = SOURCE_NONE
    auto: bool = False            # api=auto：404/405 可切方言重试
    timeout_s: float = 20.0
    reason: str = ""              # 未配置时给出的人话原因

    @property
    def configured(self) -> bool:
        return bool(self.endpoint)

    @property
    def host(self) -> str:
        """只 host（+端口），不含 path/query —— 用于 compile_log 与 dry-run 提示。"""
        return host_of(self.endpoint)

    def url(self, api: str | None = None) -> str:
        return endpoint_url(self.endpoint, api or self.api)

    @property
    def other_api(self) -> str:
        return API_ANTHROPIC if self.api == API_OPENAI else API_OPENAI

    def describe(self) -> str:
        if not self.configured:
            return self.reason or _NOT_CONFIGURED
        return f"{self.host}（模型 {self.model or '未指定'}，{self.api}，来源 {self.source}）"


def host_of(endpoint: str) -> str:
    if not endpoint:
        return ""
    parsed = urllib.parse.urlsplit(endpoint if "//" in endpoint else "http://" + endpoint)
    host = parsed.hostname or ""
    if not host:
        return ""
    port = parsed.port
    return f"{host}:{port}" if port else host


def normalize_endpoint(endpoint: str) -> str:
    """去尾斜线；补 scheme；不重复拼 /v1。"""
    value = (endpoint or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "http://" + value
    return value.rstrip("/")


def endpoint_url(endpoint: str, api: str) -> str:
    """把 base 地址拼成具体路径；base 已带 /v1（或完整路径）时不重复拼。"""
    base = normalize_endpoint(endpoint)
    if not base:
        return ""
    path = urllib.parse.urlsplit(base).path.rstrip("/")
    if api == API_ANTHROPIC:
        if path.endswith("/messages"):
            return base
        if path.endswith("/v1"):
            return base + "/messages"
        return base + "/v1/messages"
    if path.endswith("/chat/completions"):
        return base
    if path.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def guess_api(endpoint: str, hint: str = "") -> str:
    """api=auto：按 endpoint 与来源猜方言。

    来自 ANTHROPIC_BASE_URL 的地址给的就是 Messages 方言，端口不固定
    （本机样例 http://127.0.0.1:3425）；只在猜错时 404/405 再切一次。
    """
    url = normalize_endpoint(endpoint).lower()
    if "/v1/messages" in url or "/messages" in url:
        return API_ANTHROPIC
    if "anthropic" in url:
        return API_ANTHROPIC
    if hint == API_ANTHROPIC:
        return API_ANTHROPIC
    return API_OPENAI


# --------------------------------------------------------------------------
# resolution
# --------------------------------------------------------------------------

def _claude_settings_env() -> dict[str, str]:
    """~/.claude/settings.json 的 env 块；文件不存在就静默跳过。"""
    path = paths.home() / ".claude" / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    env = data.get("env")
    if not isinstance(env, dict):
        return {}
    return {str(k): str(v) for k, v in env.items() if v is not None}


def _codex_provider() -> dict[str, str]:
    """~/.codex/config.toml 里当前 provider 的 base_url / env_key / model。"""
    path = paths.home() / ".codex" / "config.toml"
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    providers = data.get("model_providers")
    providers = providers if isinstance(providers, dict) else {}
    current = str(data.get("model_provider") or "")
    entry = providers.get(current) if current else None
    if not isinstance(entry, dict):
        # 没有明确 provider 时退回唯一一个带 base_url 的 provider
        entries = [v for v in providers.values() if isinstance(v, dict) and v.get("base_url")]
        entry = entries[0] if len(entries) == 1 else {}
    base = str(entry.get("base_url") or data.get("base_url") or "").strip()
    model = str(entry.get("model") or data.get("model") or "").strip()
    key = ""
    env_key = str(entry.get("env_key") or "").strip()
    if env_key:
        key = (os.environ.get(env_key) or "").strip()
    return {"endpoint": base, "model": model, "api": API_OPENAI, "key": key}


def _key_from_env(*names: str) -> str:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def resolve(cfg: dict | None = None) -> Provider:
    """解析编译档 provider。永不抛异常：找不到就返回未配置状态。"""
    cfg = cfg if cfg is not None else cfgmod.load()
    try:
        lcfg = cfgmod.llm_config(cfg)
    except Exception:
        lcfg = cfgmod.llm_config({})
    mode = lcfg["mode"]
    requested = lcfg["api"]
    timeout_s = max(0.5, lcfg["timeout_ms"] / 1000.0)

    if mode == "off":
        return Provider(source=SOURCE_OFF, timeout_s=timeout_s,
                        reason="LLM 编译档已关闭（[llm] mode=off）")

    def build(endpoint: str, model: str, key: str, source: str, hint: str = "") -> Provider:
        endpoint = normalize_endpoint(endpoint)
        api = requested if requested != "auto" else guess_api(endpoint, hint)
        return Provider(
            endpoint=endpoint,
            model=model,
            api=api,
            key=key,
            source=source,
            auto=requested == "auto",
            timeout_s=timeout_s,
        )

    # 1. 进程环境 SKR_LLM_*（显式，custom 模式也认）
    env_endpoint = (os.environ.get("SKR_LLM_ENDPOINT") or "").strip()
    env_model = (os.environ.get("SKR_LLM_MODEL") or "").strip()
    env_api = (os.environ.get("SKR_LLM_API") or "").strip().lower()
    if env_endpoint:
        provider = build(env_endpoint, env_model, _key_from_env(KEY_ENV), SOURCE_ENV)
        if env_api in (API_OPENAI, API_ANTHROPIC):
            provider.api, provider.auto = env_api, False
        return provider

    # 2. [llm] 配置
    if lcfg["endpoint"]:
        return build(lcfg["endpoint"], lcfg["model"], _key_from_env(KEY_ENV), SOURCE_CONFIG)

    if mode == "custom":
        return Provider(source=SOURCE_CONFIG, timeout_s=timeout_s,
                        reason="[llm] mode=custom 但没有配置 endpoint")

    # 3. 宿主环境：跟随主模型
    anthropic_base = (os.environ.get("ANTHROPIC_BASE_URL") or "").strip()
    anthropic_key = _key_from_env("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", KEY_ENV)
    if anthropic_base:
        provider = build(anthropic_base, env_model, anthropic_key,
                         SOURCE_HOST_ANTHROPIC, API_ANTHROPIC)
        if not provider.model:
            provider.model = (os.environ.get("ANTHROPIC_MODEL") or "").strip()
        return provider
    openai_base = (os.environ.get("OPENAI_BASE_URL") or "").strip()
    if openai_base:
        provider = build(openai_base, env_model, _key_from_env("OPENAI_API_KEY", KEY_ENV),
                         SOURCE_HOST_OPENAI, API_OPENAI)
        if not provider.model:
            provider.model = (os.environ.get("OPENAI_MODEL") or "").strip()
        return provider

    # 4. ~/.claude/settings.json 的 env 块
    host = _claude_settings_env()
    base = (host.get("ANTHROPIC_BASE_URL") or "").strip()
    if base:
        key = (host.get("ANTHROPIC_AUTH_TOKEN") or host.get("ANTHROPIC_API_KEY")
               or _key_from_env(KEY_ENV))
        provider = build(base, env_model or (host.get("ANTHROPIC_MODEL") or "").strip(),
                         key, SOURCE_CLAUDE_SETTINGS, API_ANTHROPIC)
        return provider
    base = (host.get("OPENAI_BASE_URL") or "").strip()
    if base:
        key = (host.get("OPENAI_API_KEY") or _key_from_env(KEY_ENV))
        provider = build(base, env_model or (host.get("OPENAI_MODEL") or "").strip(),
                         key, SOURCE_CLAUDE_SETTINGS, API_OPENAI)
        return provider

    # 5. ~/.codex/config.toml
    codex = _codex_provider()
    if codex.get("endpoint"):
        return build(codex["endpoint"], env_model or codex.get("model", ""),
                     codex.get("key") or _key_from_env(KEY_ENV), SOURCE_CODEX, API_OPENAI)

    # 6. 未配置
    return Provider(source=SOURCE_NONE, timeout_s=timeout_s, reason=_NOT_CONFIGURED)


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------

def _is_loopback(endpoint: str) -> bool:
    host = (host_of(endpoint) or "").split(":")[0]
    return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def _opener(endpoint: str):
    # 本机端点强制绕过代理（Windows 上的系统代理会把 127.0.0.1 也拦进去）。
    if _is_loopback(endpoint):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _payload(provider: Provider, api: str, system: str, user: str) -> tuple[dict, dict]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api == API_ANTHROPIC:
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if provider.key:
            headers["x-api-key"] = provider.key
        payload = {
            "model": provider.model or "claude-3-5-sonnet",
            "max_tokens": DEFAULT_MAX_TOKENS,
            "temperature": 0,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        return payload, headers
    if provider.key:
        headers["Authorization"] = f"Bearer {provider.key}"
    payload = {
        "model": provider.model or "gpt-4o-mini",
        "max_tokens": DEFAULT_MAX_TOKENS,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    return payload, headers


def _extract_text(api: str, body: dict) -> str:
    if api == API_ANTHROPIC:
        blocks = body.get("content") or []
        if isinstance(blocks, list):
            parts = [
                str(block.get("text") or "")
                for block in blocks
                if isinstance(block, dict) and block.get("type") in (None, "text")
            ]
            text = "".join(parts).strip()
            if text:
                return text
        return str(body.get("completion") or "").strip()
    choices = body.get("choices") or []
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):  # 少数网关返回分段内容
                return "".join(
                    str(part.get("text") or "") for part in content if isinstance(part, dict)
                ).strip()
            if content is not None:
                return str(content).strip()
        if isinstance(choices[0], dict) and choices[0].get("text"):
            return str(choices[0]["text"]).strip()
    if isinstance(body.get("output_text"), str):
        return body["output_text"].strip()
    return ""


def _post(provider: Provider, api: str, system: str, user: str, timeout: float) -> str:
    url = provider.url(api)
    if not url:
        raise LLMError(_NOT_CONFIGURED, code="unconfigured")
    payload, headers = _payload(provider, api, system, user)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with _opener(url).open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except Exception:
            detail = ""
        finally:
            exc.close()
        detail = re.sub(r"\s+", " ", detail).strip()
        if exc.code in (401, 403):
            message = f"端点拒绝了请求（HTTP {exc.code}）：API key 缺失或无效"
        elif exc.code in (404, 405):
            message = f"端点路径不存在（HTTP {exc.code}）：方言可能不对，检查 {provider.host}"
        elif exc.code == 429:
            message = "端点限流（HTTP 429）：稍后重试或降低 llm.max_cards_per_run"
        elif exc.code >= 500:
            message = f"端点内部错误（HTTP {exc.code}）：{detail or '无响应体'}"
        else:
            message = f"请求失败（HTTP {exc.code}）：{detail or '无响应体'}"
        raise LLMError(message, status=exc.code, code=f"http{exc.code}") from None
    except (socket.timeout, TimeoutError):
        raise LLMError(f"请求超时（{timeout:g}s）：{provider.host} 没有响应",
                       code="timeout") from None
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        if "timed out" in reason.lower():
            raise LLMError(f"请求超时（{timeout:g}s）：{provider.host} 没有响应",
                           code="timeout") from None
        raise LLMError(f"无法连接端点 {provider.host}：{reason}", code="network") from None
    except OSError as exc:
        raise LLMError(f"无法连接端点 {provider.host}：{exc}", code="network") from None

    try:
        body = json.loads(raw)
    except ValueError:
        snippet = re.sub(r"\s+", " ", raw)[:200]
        raise LLMError(f"端点返回的不是 JSON：{snippet}", code="bad_json") from None
    if isinstance(body, dict) and body.get("error"):
        error = body["error"]
        text = error.get("message") if isinstance(error, dict) else error
        raise LLMError(f"端点报错：{text}", code="api_error")
    text = _extract_text(api, body if isinstance(body, dict) else {})
    if not text:
        raise LLMError("端点返回了空内容", code="empty")
    return text


def chat(provider: Provider, system: str, user: str, timeout: float | None = None) -> str:
    """发一次补全请求。api=auto 时 404/405 自动切方言重试一次。"""
    if not provider.configured:
        raise LLMError(provider.reason or _NOT_CONFIGURED, code="unconfigured")
    seconds = float(timeout if timeout is not None else provider.timeout_s or 20.0)
    dialects = [provider.api]
    if provider.auto:
        dialects.append(provider.other_api)
    errors: list[str] = []
    for index, api in enumerate(dialects):
        try:
            return _post(provider, api, system, user, seconds)
        except LLMError as exc:
            errors.append(str(exc))
            if exc.status in (404, 405) and index + 1 < len(dialects):
                continue
            raise
    raise LLMError("；".join(errors) or "请求失败", code="error")


# --------------------------------------------------------------------------
# traces
# --------------------------------------------------------------------------

def trace(provider: Provider) -> dict[str, str]:
    """给 compile_log / --json 用的无害字段：不含 key，不含 path。"""
    return {
        "endpoint_host": provider.host,
        "model": provider.model,
        "dialect": provider.api,
        "source": provider.source,
    }
