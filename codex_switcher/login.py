"""Isolated Codex login. Child output is private except for authorization prompts."""
import os
import re
import secrets
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .core import Store
from .storage import Error, check, private_dir, read, valid_name


def _extra_path_entries():
    home = Path.home()
    candidates = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(home / ".npm-global/bin"),
        str(home / ".local/bin"),
    ]
    nvm_dir = home / ".nvm/versions/node"
    if nvm_dir.is_dir():
        for ver in sorted(nvm_dir.iterdir(), reverse=True):
            candidates.append(str(ver / "bin"))
    return [p for p in candidates if os.path.isdir(p)]


def binary():
    override = os.getenv("CODEX_BIN")
    if override:
        exe = shutil.which(os.path.expanduser(override))
        check(exe, "未找到可执行的 codex，请安装或指定 CODEX_BIN")
        return os.path.abspath(exe)
    exe = shutil.which("codex")
    if exe:
        return os.path.abspath(exe)
    home = Path.home()
    candidates = [
        home / ".npm-global/lib/node_modules/@openai/codex/node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex",
        home / ".npm-global/lib/node_modules/@openai/codex/node_modules/@openai/codex-darwin-x64/vendor/x86_64-apple-darwin/bin/codex",
        home / ".npm-global/bin/codex",
        Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return os.path.abspath(str(cand))
    search_path = os.pathsep.join(_extra_path_entries())
    exe = shutil.which("codex", path=search_path) if search_path else None
    check(exe, "未找到可执行的 codex，请安装或指定 CODEX_BIN")
    return os.path.abspath(exe)


def prompt(text, device):
    text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", text)
    result = {}
    for url in re.findall(r'https://auth\.openai\.com/[^\s\x00-\x1f<>"]+', text):
        parts = urlsplit(url)
        if parts.path not in ("/oauth/authorize", "/codex/device") or parts.fragment:
            continue
        if any(k.lower() in ("access_token", "id_token", "refresh_token", "openai_api_key")
               for k, _ in parse_qsl(parts.query)):
            continue
        result["url"] = url
    if device:
        match = re.search(r"(?m)^\s*([A-Z0-9]{4}-[A-Z0-9]{4})\s*$", text)
        if match:
            result["device_code"] = match[1]
    return result


def stop(proc):
    if proc.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(timeout=1)
            return
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


class Job:
    def __init__(self, config, name=None, device_auth=False, note="", priority=100, timeout=300):
        if name not in (None, ""):
            valid_name(name)
        check(type(device_auth) is bool and type(timeout) is int and 1 <= timeout <= 1800,
              "登录方式或超时参数无效")
        check(isinstance(note, str) and len(note) <= 500 and type(priority) is int
              and 0 <= priority <= 9999, "备注或优先级无效")
        note.encode("utf-8")
        self.cmd = [binary(), "login"] + (["--device-auth"] if device_auth else [])
        self.config = config
        self.settings = dict(name=name, note=note, priority=priority)
        self.timeout = timeout
        self.device = device_auth
        self.id = secrets.token_hex(16)
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.data = dict(job_id=self.id, name=name, status="running")
        self.thread = threading.Thread(target=self.run)

    def status(self):
        with self.lock:
            return self.data.copy()

    def cancel(self):
        with self.lock:
            if self.data["status"] == "running":
                self.cancelled.set()
        self.thread.join()
        return self.status()

    def execute(self, directory):
        env = os.environ.copy()
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_SWITCHER_API_TOKEN",
                    "CODEX_AUTH_JSON", "CODEX_CONFIG"):
            env.pop(key, None)
        extra_paths = _extra_path_entries()
        if extra_paths:
            env["PATH"] = os.pathsep.join([p for p in [env.get("PATH", ""), *extra_paths] if p])
        env["CODEX_HOME"] = str(directory)
        (directory / "config.toml").write_text('cli_auth_credentials_store = "file"\n')
        deadline = time.monotonic() + self.timeout
        with subprocess.Popen(self.cmd, cwd=directory, env=env, start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as proc, selectors.DefaultSelector() as selector:
            try:
                selector.register(proc.stdout, selectors.EVENT_READ)
                buffer = ""
                while True:
                    if self.cancelled.is_set():
                        return "cancelled"
                    if time.monotonic() >= deadline:
                        return "timeout"
                    if selector.select(0.1):
                        chunk = os.read(proc.stdout.fileno(), 16384)
                        if chunk:
                            buffer = (buffer + chunk.decode(errors="replace"))[-65536:]
                            with self.lock:
                                self.data.update(prompt(buffer, self.device))
                        else:
                            selector.unregister(proc.stdout)
                    if proc.poll() is not None:
                        check(proc.returncode == 0, "Codex 登录失败，请重试或改用设备码")
                        return "success"
            finally:
                stop(proc)

    def run(self):
        result = {"status": "failed", "error": "登录失败，请核对 Codex 安装和权限"}
        try:
            private_dir(self.config.home)
            with tempfile.TemporaryDirectory(prefix=".login-", dir=self.config.home) as tmp:
                directory = Path(tmp)
                directory.chmod(0o700)
                status = self.execute(directory)
                if status == "success":
                    auth = read(directory / "auth.json")
            with self.lock:
                if self.cancelled.is_set():
                    status = "cancelled"
                elif status == "success":
                    profile = Store(self.config).run("archive_login", auth=auth, **self.settings)
                    self.settings["name"] = profile["name"]
                result = {"status": status}
        except Error as exc:
            result["error"] = str(exc)
        except Exception:
            pass
        finally:
            with self.lock:
                self.data = dict(job_id=self.id, name=self.settings["name"], **result)


class Jobs:
    def __init__(self, config):
        self.config = config
        self.jobs = {}
        self.lock = threading.Lock()

    def start(self, **params):
        with self.lock:
            check(not any(j.thread.is_alive() for j in self.jobs.values()), "已有登录正在进行")
            job = Job(self.config, **params)
            if len(self.jobs) >= 32:
                self.jobs.pop(next(iter(self.jobs)))
            self.jobs[job.id] = job
            job.thread.start()
            return job.status()

    def get(self, job_id):
        with self.lock:
            check(job_id in self.jobs, "登录任务不存在")
            return self.jobs[job_id]

    def close(self):
        for job in self.jobs.values():
            if job.thread.is_alive():
                job.cancel()
