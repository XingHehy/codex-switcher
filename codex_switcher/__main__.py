import argparse
import json
import math
import os
import plistlib
import sys
import time
from pathlib import Path

from . import fingerprint, oauth, quota
from .api import Server
from .core import Store
from .login import Job
from .storage import Error, check, valid_name


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "参数错误，请使用 --help 查看用法\n")


def path(value):
    return Path(value).expanduser().absolute()


def valid_name_or_error(value):
    valid_name(value)
    return value


def parse(argv=None):
    parser = Parser(prog="codex-switcher", allow_abbrev=False)
    parser.add_argument("--home", type=path, default=os.getenv("CODEX_SWITCHER_HOME") or "~/.codex-switcher")
    parser.add_argument("--auth", type=path, default="~/.codex/auth.json")
    parser.add_argument("--quota", type=path, default="~/.vantage/token-quota.json")
    env_usage = os.getenv("CODEX_SWITCHER_USAGE_URL")
    parser.add_argument("--usage-url", default=quota.USAGE_URL if env_usage is None else env_usage)
    parser.add_argument("--quota-ttl", type=float, default=60)
    parser.add_argument("--issuer", default=oauth.ISSUER)
    parser.add_argument("--encoding", choices=["form", "json"], default="form")
    policy = Parser(add_help=False)
    policy.add_argument("--threshold-5h", type=float, default=0)
    policy.add_argument("--threshold-7d", type=float, default=0)
    policy.add_argument("--priority", default="", help="逗号分隔的档案名")
    policy.add_argument("--min-interval", type=float, default=60)
    loop = Parser(add_help=False)
    loop.add_argument("--interval", type=float, default=30)
    subs = parser.add_subparsers(dest="command", required=True)
    p = subs.add_parser("login")
    p.add_argument("name", nargs="?")
    p.add_argument("--device-auth", action="store_true")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--note", default="")
    p.add_argument("--priority", dest="rank", type=int, default=100)
    for cmd in ("save", "remove", "refresh", "edit", "enable", "disable"):
        p = subs.add_parser(cmd)
        p.add_argument("name", nargs="?" if cmd == "save" else None)
        if cmd == "edit":
            p.add_argument("--note")
            p.add_argument("--rename")
            p.add_argument("--priority", dest="rank", type=int)
        if cmd == "refresh":
            p.add_argument("--force", action="store_true")
    for cmd in ("list", "status", "sync"):
        p = subs.add_parser(cmd, parents=[policy])
        if cmd in ("list", "status"):
            p.add_argument("--full", action="store_true")
    p = subs.add_parser("probe", parents=[policy])
    p.add_argument("name", nargs="?")
    p.add_argument("--full", action="store_true")
    p = subs.add_parser("warmup", allow_abbrev=False)
    p.add_argument("name", nargs="?", type=valid_name_or_error)
    p.add_argument("--force", action="store_true")
    p = subs.add_parser("fingerprint", allow_abbrev=False)
    p.add_argument("name", nargs="?", type=valid_name_or_error)
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--force", action="store_true")
    p = subs.add_parser("switch", parents=[policy])
    p.add_argument("name", nargs="?")
    p.add_argument("--auto", action="store_true")
    p.add_argument("--allow-untracked", action="store_true")
    p.add_argument("--force", action="store_true")
    server = Parser(add_help=False)
    server.add_argument("--port", type=int, default=18765)
    server.add_argument("--refresh-interval", type=float, default=1800)
    p = subs.add_parser("serve", parents=[policy, server])
    p.add_argument("--token", default=os.getenv("CODEX_SWITCHER_API_TOKEN"))
    p = subs.add_parser("daemon", parents=[policy, loop])
    p.add_argument("--once", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p = subs.add_parser("launchd-plist", parents=[policy, loop, server])
    p.add_argument("--mode", choices=["serve", "daemon"], default="serve")
    parser.set_defaults(threshold_5h=0, threshold_7d=0, priority="", min_interval=60, interval=30,
                        refresh_interval=1800)
    c = parser.parse_args(argv)
    check(0 <= c.threshold_5h <= 100 and 0 <= c.threshold_7d <= 100
          and 0 < c.interval < math.inf and 0 <= c.min_interval < math.inf
          and 0 <= c.quota_ttl < math.inf and 0 <= c.refresh_interval < math.inf, "阈值或间隔无效")
    if c.command == "fingerprint":
        fingerprint.validate(c.model if c.model is not None else fingerprint.DEFAULTS["fingerprint_model"],
                             c.effort if c.effort is not None else fingerprint.DEFAULTS["fingerprint_effort"])
    c.priority = c.priority.split(",") if c.priority else []
    for name in c.priority:
        valid_name(name)
    return c


def plist(c):
    mode_args = (["serve", "--port", str(c.port), "--refresh-interval", str(c.refresh_interval)]
                 if c.mode == "serve" else ["daemon", "--interval", str(c.interval)])
    log = str(c.home / "server.log")
    args = [sys.executable, "-m", "codex_switcher", "--home", str(c.home),
            "--auth", str(c.auth), "--quota", str(c.quota),
            "--usage-url", str(c.usage_url), "--quota-ttl", str(c.quota_ttl),
            "--issuer", c.issuer, "--encoding", c.encoding,
            *mode_args, "--min-interval", str(c.min_interval),
            "--threshold-5h", str(c.threshold_5h), "--threshold-7d", str(c.threshold_7d),
            "--priority", ",".join(c.priority)]
    return plistlib.dumps(dict(Label="local.codex-switcher", ProgramArguments=args,
                                WorkingDirectory=str(Path(__file__).resolve().parent.parent),
                                StandardOutPath=log, StandardErrorPath=log,
                                RunAtLoad=True, KeepAlive=True)).decode()


def output(data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)


_COMPACT_PROFILE_KEYS = (
    "name", "active", "enabled", "priority", "plan_type", "masked_email",
    "windows", "limit_reached", "cooldown",
)
_COMPACT_OPTIONAL_KEYS = ("note", "quota_error")
_COMPACT_STATUS_KEYS = (
    "all_exhausted", "next_reset_at", "next_reset_iso", "retry_after_seconds", "message",
)
_PLAN_DESC = {
    "plus": "Plus",
    "prolite": "Pro Lite",
    "pro": "Pro",
    "promax": "Pro Max",
    "team": "Team Plus",
    "business": "Team Plus",
    "self_serve_business_prolite": "Team Pro Lite",
    "self_serve_business_pro": "Team Pro",
    "self_serve_business_usage_based": "Team Usage",
}


def _compact_profile(p):
    if not isinstance(p, dict):
        return p
    out = {}
    for k in _COMPACT_PROFILE_KEYS:
        if k == "plan_type":
            raw_plan = p.get("plan_type") or p.get("plan")
            if raw_plan:
                out["plan_type"] = raw_plan
                out["plan_type_desc"] = _PLAN_DESC.get(str(raw_plan).lower(), str(raw_plan))
        elif k in p:
            out[k] = p[k]
    for k in _COMPACT_OPTIONAL_KEYS:
        if p.get(k):
            out[k] = p[k]
    return out


def _compact_cli(command, data):
    if command == "list":
        return [_compact_profile(p) for p in data]
    if command == "probe":
        return [_compact_profile(p) for p in data] if isinstance(data, list) else _compact_profile(data)
    if command == "status" and isinstance(data, dict):
        out = {"active": _compact_profile(data.get("active"))}
        for k in _COMPACT_STATUS_KEYS:
            if k in data:
                out[k] = data[k]
        out["profiles"] = [_compact_profile(p) for p in data.get("profiles", [])]
        return out
    return data


def main(argv=None):
    try:
        c = parse(argv)
        if c.command == "launchd-plist":
            print(plist(c), end="")
        elif c.command == "login":
            job = Job(c, c.name, c.device_auth, c.note, c.rank, c.timeout)
            job.thread.start()
            previous = None
            try:
                while True:
                    status = job.status()
                    if status != previous:
                        output(status)
                        previous = status
                    if status["status"] != "running":
                        return 0 if status["status"] == "success" else 1
                    time.sleep(0.15)
            finally:
                job.cancel()
        elif c.command == "serve":
            with Server(c) as server:
                server.serve_forever()
        elif c.command in ("enable", "disable"):
            output(Store(c).run("edit", name=c.name, enabled=c.command == "enable"))
        elif c.command == "edit":
            output(Store(c).run("edit", name=c.name, note=c.note, rename=c.rename, priority=c.rank))
        elif c.command == "daemon":
            while True:
                try:
                    output(Store(c).run("monitor", dry_run=c.dry_run))
                except Exception:
                    if c.once:
                        raise
                    output({"error": "检查失败，请核对权限与数据格式"})
                if c.once:
                    break
                time.sleep(c.interval)
        else:
            params = {k: v for k, v in vars(c).items()
                      if k in ("name", "force", "auto", "allow_untracked", "model", "effort")}
            result = Store(c).run(c.command, **params)
            if c.command in ("list", "status", "probe") and not getattr(c, "full", False):
                result = _compact_cli(c.command, result)
            output(result)
        return 0
    except KeyboardInterrupt:
        return 130
    except Error as exc:
        output({"error": str(exc)})
    except Exception:
        output({"error": "操作失败，请核对路径、权限与数据格式"})
    return 1


if __name__ == "__main__":
    sys.exit(main())
