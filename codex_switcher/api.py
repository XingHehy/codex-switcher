import html
import hmac
import json
import os
import re
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import fingerprint, warmup
from .core import Store
from .login import Jobs
from .storage import Error, check


WEB = Path(__file__).with_name("web")
ASSETS = {
    "/static/app.css": (WEB / "app.css", "text/css"),
    "/static/app.js": (WEB / "app.js", "application/javascript"),
}
CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def _detect_cli_cmd():
    for name in ("codex_switcher", "codex-switcher"):
        if shutil.which(name):
            return name
    for directory in (Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        for name in ("codex_switcher", "codex-switcher"):
            candidate = directory / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return name
    return ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_error(self, code, *args):
        self.reply(code, {"ok": False, "error": "请求无效"})

    def reply(self, code, obj):
        body = (json.dumps(obj, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        self.send_body(code, "application/json", body)

    def send_body(self, code, mime, body):
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        if mime == "text/html":
            self.send_header("Content-Security-Policy", CSP)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        config = self.server.config
        host = self.headers.get("Host", "")
        port = self.server.server_port
        if host not in {f"{h}:{port}" for h in ("localhost", "127.0.0.1")} or (
                self.headers.get("Origin") not in (None, "http://" + host)):
            return self.send_error(403)
        if self.command == "GET":
            if self.path == "/":
                values = {"__PROJECT_DIR__": str(WEB.resolve().parent.parent),
                          "__PYTHON__": sys.executable,
                          "__CLI_CMD__": _detect_cli_cmd(),
                          "__AUTH_REQUIRED__": "1" if config.token else "0"}
                template = (WEB / "index.html").read_text(encoding="utf-8")
                page = re.sub(r"__PROJECT_DIR__|__PYTHON__|__CLI_CMD__|__AUTH_REQUIRED__",
                              lambda m: html.escape(values[m[0]]), template)
                return self.send_body(200, "text/html", page.encode("utf-8"))
            if self.path in ASSETS:
                path, mime = ASSETS[self.path]
                return self.send_body(200, mime, path.read_bytes())
        token = config.token
        if token and not hmac.compare_digest(
                self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()):
            return self.send_error(401)
        try:
            if self.command == "GET":
                if self.path == "/health":
                    result = {"healthy": True}
                elif self.path.startswith("/login/status/"):
                    result = self.server.jobs.get(self.path.removeprefix("/login/status/")).status()
                elif self.path in ("/status", "/profiles"):
                    result = Store(config).run("status")
                    if self.path == "/profiles":
                        # Keep the existing data array for older clients.
                        return self.reply(200, dict(ok=True, data=result["profiles"],
                                                    next_fingerprint_at=result["next_fingerprint_at"],
                                                    **{k: result[k] for k in fingerprint.DEFAULTS}))
                else:
                    return self.send_error(404)
            else:
                result = self.post(config)
            self.reply(200, dict(ok=True, data=result))
        except Error as exc:
            self.reply(400, dict(ok=False, error=str(exc)))
        except (ValueError, TypeError, RecursionError):
            self.send_error(400)
        except Exception:
            self.send_error(500)

    do_POST = do_DELETE = do_GET

    def post(self, config):
        size = int(self.headers.get("Content-Length", "0"))
        check(0 <= size <= 262144 and not self.headers.get("Transfer-Encoding"), "请求长度无效")
        check(not size or self.headers.get_content_type() == "application/json", "需要 JSON")
        args = json.loads(self.rfile.read(size)) if size else {}
        check(isinstance(args, dict), "需要 JSON 对象")
        routes = {
            "/profiles/import": ("import_profile", {"name", "auth"}),
            "/profiles/save": ("save", {"name"}),
            "/quota/refresh": ("probe", {"name"}),
            "/settings": ("settings", {"auto_switch", "refresh_minutes", "warmup_enabled", "warmup_times",
                                       *fingerprint.DEFAULTS}),
            "/fingerprint": ("fingerprint", {"name", "model", "effort", "force", "sync"}),
            "/warmup": ("warmup", {"name", "force", "sync"}),
            "/switch": ("switch", {"name", "auto", "allow_untracked", "force"}),
            "/sync": ("sync", set()),
            "/daemon/check": ("monitor", {"dry_run"}),
        }
        store = Store(config)
        if self.command == "DELETE":
            match = re.fullmatch(r"/profiles/([a-zA-Z0-9_-]{1,64})", self.path)
            check(match and not args, "删除请求无效")
            return store.run("remove", name=match[1])
        if self.path == "/login/start":
            check(args.keys() <= {"name", "device_auth", "note", "priority", "timeout"},
                  "登录参数无效")
            return self.server.jobs.start(**args)
        if self.path.startswith("/login/cancel/"):
            return self.server.jobs.get(self.path.removeprefix("/login/cancel/")).cancel()
        match = re.fullmatch(r"/profiles/([a-zA-Z0-9_-]{1,64})/(refresh|update)", self.path)
        if match:
            if match[2] == "refresh":
                command, fields = "refresh", {"force"}
            else:
                command, fields = "edit", {"rename", "note", "priority", "enabled", "warmup_enabled",
                                          "fingerprint_enabled"}
        else:
            check(self.path in routes, "未知接口")
            command, fields = routes[self.path]
        types = {"name": str, "rename": str, "note": str, "auth": dict, "priority": int,
                 "refresh_minutes": int, "warmup_times": list, "model": str, "effort": str,
                 **{k: type(v) for k, v in fingerprint.DEFAULTS.items()}}
        check(args.keys() <= fields and all(type(v) is types.get(k, bool) for k, v in args.items()),
              "参数无效")
        if command == "import_profile":
            check("auth" in args, "缺少档案参数")
        if match:
            args["name"] = match[1]
        if command in ("warmup", "fingerprint"):
            return store.run(command, background=not args.pop("sync", False), **args)
        result = store.run(command, **args)
        if command == "settings":
            if args.keys() & {"auto_switch", "refresh_minutes"}:
                self.server.wake_refresh()
            self.server.wake_warmup()
        if args.keys() & fingerprint.DEFAULTS.keys():
            self.server.wake_fingerprint()
        return result


class Server(ThreadingHTTPServer):
    # Finish in-flight token rotations before normal shutdown.
    daemon_threads = False

    def __init__(self, config):
        self.config = config
        self.jobs = Jobs(config)
        self._stop_refresh = threading.Event()
        self._wake_refresh = threading.Event()
        self._wake_warmup = threading.Event()
        self._warmup_thread = None
        self._refresh_thread = None
        super().__init__(("127.0.0.1", config.port), Handler)
        self._wake_fingerprint = threading.Event()
        self._fingerprint_thread = threading.Thread(target=self._fingerprint_loop, daemon=True)
        self._fingerprint_thread.start()
        if getattr(config, "usage_url", ""):
            self._refresh_thread = threading.Thread(target=self._refresh_loop, daemon=True)
            self._refresh_thread.start()
            self._warmup_thread = threading.Thread(target=self._warmup_loop, daemon=True)
            self._warmup_thread.start()

    def wake_fingerprint(self):
        self._wake_fingerprint.set()

    def _fingerprint_loop(self):
        while not self._stop_refresh.is_set():
            self._wake_fingerprint.clear()
            if self._stop_refresh.is_set():
                break
            try:
                if fingerprint.claim(self.config.home):
                    Store(self.config).run("fingerprint", scheduled=True, stop=self._stop_refresh)
            except Exception:
                print("定时测降智失败", file=sys.stderr)
            self._wake_fingerprint.wait(15)

    def _warmup_loop(self):
        while not self._stop_refresh.is_set():
            self._wake_warmup.clear()
            if self._stop_refresh.is_set():
                break
            try:
                slot = warmup.claim(self.config.home)
                if slot:
                    Store(self.config).run("warmup", slot=slot)
            except Exception:
                print("定时预热检查失败", file=sys.stderr)
            self._wake_warmup.wait(15)

    def wake_refresh(self):
        self._wake_refresh.set()

    def wake_warmup(self):
        self._wake_warmup.set()

    def _current_interval(self):
        try:
            st = Store(self.config).run("status")
            mins = st.get("refresh_minutes")
            if isinstance(mins, int) and mins >= 0:
                return mins * 60
        except Exception:
            pass
        return getattr(self.config, "refresh_interval", 1800)

    def _refresh_loop(self):
        while not self._stop_refresh.is_set():
            self._wake_refresh.clear()
            interval = self._current_interval()
            if not interval or interval <= 0:
                self._wake_refresh.wait()
                continue
            if self._wake_refresh.wait(interval):
                continue
            if self._stop_refresh.is_set():
                break
            try:
                Store(self.config).run("background_tick")
            except Exception:
                pass

    def server_close(self):
        self._stop_refresh.set()
        self._wake_refresh.set()
        self._wake_warmup.set()
        self.wake_fingerprint()
        self._fingerprint_thread.join()
        if self._warmup_thread:
            self._warmup_thread.join()
        super().server_close()
        self.jobs.close()

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(5)
        return sock, addr

    def handle_error(self, request, client_address):
        # Never log raw requests or exceptions.
        pass
