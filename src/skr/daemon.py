"""Local daemon: HTTP server (127.0.0.1) + index watcher + idle model unload.

[INPUT]: 依赖 config、db、indexer、paths、router、session 与 HTTP 标准库。
[OUTPUT]: 提供 daemon 生命周期、HTTP 路由、索引刷新与后台 watcher。
[POS]: 常驻进程边界，为 hook 与 CLI 提供低延迟本地路由服务。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as cfgmod
from . import db, indexer, paths, router, session as sessmod

VERSION = "0.1.0"


# --------------------------------------------------------------------------
# daemon info / client helpers
# --------------------------------------------------------------------------

def read_daemon_info() -> dict | None:
    p = paths.daemon_info_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if paths.IS_WIN:
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def http_json(url: str, payload: dict | None = None, token: str = "", timeout: float = 1.0) -> dict | None:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-Skr-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def daemon_health(info: dict | None = None, timeout: float = 0.6) -> dict | None:
    info = info or read_daemon_info()
    if not info:
        return None
    return http_json(f"http://127.0.0.1:{info['port']}/health", token=info.get("token", ""), timeout=timeout)


def ensure_daemon(wait: float = 1.5) -> dict | None:
    """Return daemon info, starting a detached daemon if needed."""
    info = read_daemon_info()
    if info and pid_alive(int(info.get("pid", 0)) or 0) and daemon_health(info, timeout=0.4):
        return info
    paths.ensure_dirs()
    paths.spawn_detached([paths.python_exe(), "-m", "skr", "serve"], env=_child_env())
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.05)
        info = read_daemon_info()
        if info and daemon_health(info, timeout=0.3):
            return info
    return None


def _child_env() -> dict:
    env = os.environ.copy()
    # make sure the child can import skr even when launched from a hook
    src_root = str(paths.Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = src_root + os.pathsep + env.get("PYTHONPATH", "")
    env.setdefault("SKR_HOME", str(paths.skr_home()))
    return env


def stop_daemon() -> bool:
    info = read_daemon_info()
    if not info:
        return False
    pid = int(info.get("pid", 0) or 0)
    if pid and pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except OSError:
            pass
    return False


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------

class State:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.conn = db.connect()
        db.init(self.conn)
        self.router = router.Router(cfg, self.conn)
        self.lock = threading.RLock()
        self.index_lock = threading.Lock()
        self.last_request = time.time()
        self.started = time.time()
        self.stop = threading.Event()
        self.index_stats: dict = {}


def refresh_index(state: State) -> dict:
    """Build the index on a dedicated connection, outside the request lock.

    Scanning skills and writing a new generation can take seconds. Route
    requests only need the last committed snapshot, so holding state.lock
    during index work would turn every hook into a timeout/fallback race.
    """
    with state.index_lock:
        conn = db.connect()
        try:
            stats = indexer.build(conn, state.cfg)
        finally:
            conn.close()
    with state.lock:
        state.index_stats = stats
        if stats.get("changed"):
            state.router.invalidate()
            state.router.reload_embedder()
    return stats


def _make_handler(state: State, token: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "skr/" + VERSION

        def log_message(self, fmt, *args):  # silence default stderr spam
            return

        def _send(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                return json.loads(raw or b"{}")
            except Exception:
                return {}

        def _auth(self) -> bool:
            if not token:
                return True
            return self.headers.get("X-Skr-Token", "") == token

        def do_GET(self):
            if self.path == "/health":
                with state.lock:
                    gen = db.generation(state.conn)
                return self._send(200, {
                    "ok": True, "version": VERSION, "pid": os.getpid(),
                    "generation": gen,
                    "uptime_s": round(time.time() - state.started, 1),
                })
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._auth():
                return self._send(401, {"error": "unauthorized"})
            state.last_request = time.time()
            body = self._body()

            if self.path == "/route":
                with state.lock:
                    d = state.router.route(
                        body.get("prompt", ""),
                        sid=body.get("sid") or "anon",
                        client=body.get("client") or "cli",
                        cwd=body.get("cwd") or "",
                    )
                return self._send(200, d)

            if self.path == "/hook/claude":
                from . import hook
                out = hook.handle_payload(body, state=state)
                return self._send(200, out)

            if self.path == "/load":
                with state.lock:
                    state.router.mark_loaded(body.get("sid") or "anon", body.get("cap_id", ""))
                return self._send(200, {"ok": True})

            if self.path == "/feedback":
                with state.lock:
                    cid = body.get("cap_id", "")
                    if body.get("sign", 1) >= 0:
                        state.router.mark_loaded(body.get("sid") or "anon", cid)
                    else:
                        state.router.nope(cid)
                return self._send(200, {"ok": True})

            if self.path == "/reindex":
                stats = refresh_index(state)
                return self._send(200, stats)

            self._send(404, {"error": "not found"})

    return Handler


def _watcher(state: State) -> None:
    """Poll sources for changes; keep the index fresh without user action."""
    poll = max(5, int(cfgmod.get(state.cfg, "daemon.poll_seconds", 60)))
    while not state.stop.wait(poll):
        try:
            refresh_index(state)
        except Exception:
            continue
        # idle unload: give memory back on low-spec machines
        idle_min = float(cfgmod.get(state.cfg, "daemon.idle_unload_min", 10))
        if idle_min > 0 and (time.time() - state.last_request) > idle_min * 60:
            try:
                from . import embed
                embed.unload_all()
                with state.lock:
                    state.router.reload_embedder()
            except Exception:
                pass


def serve(port: int | None = None, foreground: bool = True) -> int:
    paths.ensure_dirs()
    cfg = cfgmod.load()
    if port is None:
        port = int(cfgmod.get(cfg, "core.port", 47821))

    # reuse an existing live daemon
    info = read_daemon_info()
    if info and pid_alive(int(info.get("pid", 0) or 0)) and daemon_health(info, timeout=0.3):
        if info.get("pid") != os.getpid():
            print(f"[skr] daemon already running (pid {info['pid']}, port {info['port']})")
            return 0

    state = State(cfg)
    token = os.urandom(12).hex()

    # NOTE: index build happens in a background thread *after* we bind the
    # port, so daemon startup (and therefore the first hook call) is instant.
    server = None
    for attempt in range(20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port + attempt), _make_handler(state, token))
            port = port + attempt
            break
        except OSError:
            continue
    if server is None:
        print("[skr] cannot bind a local port", file=sys.stderr)
        return 1

    paths.daemon_info_path().write_text(json.dumps({
        "pid": os.getpid(), "port": port, "token": token,
        "started": time.time(), "version": VERSION,
    }), encoding="utf-8")

    def _initial_build():
        try:
            refresh_index(state)
        except Exception as exc:  # pragma: no cover
            print(f"[skr] initial index failed: {exc}", file=sys.stderr)

    threading.Thread(target=_initial_build, daemon=True).start()
    watcher = threading.Thread(target=_watcher, args=(state,), daemon=True)
    watcher.start()

    if foreground:
        print(f"[skr] serving on http://127.0.0.1:{port}  (pid {os.getpid()})")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        state.stop.set()
        server.server_close()
        try:
            paths.daemon_info_path().unlink()
        except OSError:
            pass
    return 0
