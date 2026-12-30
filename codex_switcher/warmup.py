"""Daily UTC+8 scheduling and one-shot isolated Codex calls."""
import os
import re
import signal
import subprocess
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .quota import TZ_CN
from .storage import Error, atomic, check, locked, read

DEFAULT_TIMES = ("05:29", "10:31", "15:33", "20:35")


def normalize(times):
    check(isinstance(times, list) and all(
        isinstance(t, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t)
        for t in times), "预热时间须为 HH:MM 格式的列表")
    return sorted(set(times))


def next_at(state, now):
    if not state.get("warmup_enabled", True):
        return None
    local = datetime.fromtimestamp(now, TZ_CN)
    times = state.get("warmup_times", DEFAULT_TIMES)
    for day in (local.date(), local.date() + timedelta(days=1)):
        for t in times:
            dt = datetime.fromisoformat(f"{day}T{t}+08:00")
            if dt > local and f"{day} {t}" not in state.get("warmup_slots", []):
                return dt.isoformat()
    return None


def claim(home):
    # Commit before dispatch, including across restarts and concurrent servers.
    with locked(home):
        path = home / "state.json"
        state = read(path) or {}
        now = datetime.fromtimestamp(time.time(), TZ_CN)
        minute = now.strftime("%H:%M")
        slot = f"{now.date()} {minute}"
        slots = state.get("warmup_slots", [])
        if (not state.get("warmup_enabled", True)
                or minute not in state.get("warmup_times", DEFAULT_TIMES) or slot in slots):
            return None
        state["warmup_slots"] = [s for s in slots if s.startswith(str(now.date()))] + [slot]
        atomic(path, state)
        return slot


def skip_reason(meta, now, force):
    w = meta["windows"]
    if meta["limit_reached"] or w.get("7d", {}).get("remaining_pct", 100) <= 0:
        return "quota_exhausted"
    five = w.get("5h")
    seven = w.get("7d")
    target = five or seven
    if not target:
        return "quota_unavailable"
    reset = target.get("resets_at")
    if not force and target["remaining_pct"] < 100 and (reset is None or reset > now):
        return "window_active" if five else "window_7d_active"
    return None


def _inject_system_proxies(env):
    """Populate proxy env vars from OS settings (e.g. macOS LaunchAgent lacks shell env)."""
    keys = {k.lower() for k in env}
    if {"http_proxy", "https_proxy", "all_proxy"} <= keys:
        return
    proxies = urllib.request.getproxies()
    if not any(proxies.get(k) for k in ("http", "https", "socks")):
        sysconf = getattr(urllib.request, "getproxies_macosx_sysconf", None)
        if sysconf:
            proxies = sysconf()
    mapping = (
        ("http_proxy", "HTTP_PROXY", proxies.get("http")),
        ("https_proxy", "HTTPS_PROXY", proxies.get("https")),
        ("all_proxy", "ALL_PROXY", proxies.get("socks") or proxies.get("https")),
    )
    for lower, upper, value in mapping:
        if value and lower not in keys:
            env[lower] = env[upper] = value


@contextmanager
def isolated(doc, prefix):
    from .login import _extra_path_entries

    with tempfile.TemporaryDirectory(prefix=prefix) as root:
        home = Path(root) / "codex"
        work = Path(root) / "empty"
        work.mkdir(mode=0o700)
        # Never let the child rotate a shared refresh token or use an API key.
        auth = dict(doc, OPENAI_API_KEY=None, tokens=dict(doc["tokens"], refresh_token=""))
        atomic(home / "auth.json", auth)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("CODEX_", "OPENAI_")) and k not in ("PWD", "OLDPWD")}
        env.update(HOME=root, CODEX_HOME=str(home),
                   PATH=os.pathsep.join([*os.get_exec_path(), *_extra_path_entries()]))
        _inject_system_proxies(env)
        yield work, env


def execute(doc):
    from .login import binary

    exe = binary()
    with isolated(doc, "codex-warmup-") as (work, env):
        cmd = [exe, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
               "--ignore-user-config", "-c", 'cli_auth_credentials_store="file"',
               "--web-search", "disabled", "--no-subagents", "--no-read-memories",
               "--model", "gpt-6-luna", "--effort", "low", "Reply only ok. Do not use tools."]
        # The npm launcher spawns a native worker. Stop both before removing credentials.
        with subprocess.Popen(cmd, cwd=work, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                code = proc.wait(timeout=40)
            finally:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            check(code == 0, "预热调用失败")


def invoke(executor, doc):
    try:
        executor(doc)
    except subprocess.TimeoutExpired:
        return "failed", "timeout"
    except (Error, OSError, subprocess.SubprocessError):
        return "failed", "exec_failed"
    return "success", None
