import base64
import contextlib
import http.client
import fcntl
import io
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from codex_switcher.__main__ import main, parse
from codex_switcher.claims import parse_claims
from codex_switcher.api import Server
from codex_switcher.core import Store
from codex_switcher.storage import atomic, key, read


@contextlib.contextmanager
def running(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


class OAuth(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        mime = self.headers.get_content_type()
        data = json.loads(raw) if mime == "application/json" else {
            k: v[0] for k, v in parse_qs(raw.decode()).items()}
        self.server.requests.append((self.path, mime, data))
        self.send_response(self.server.code)
        self.end_headers()
        self.wfile.write(json.dumps(self.server.result).encode())


class TestSwitcher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.home = self.tmp_path / "data"
        self.auth = self.tmp_path / "auth.json"
        self.quota = self.tmp_path / "quota.json"
        self.state = self.home / "state.json"
        self.args = ["--home", str(self.home), "--auth", str(self.auth), "--quota", str(self.quota),
                     "--usage-url", ""]
        self.oauth = HTTPServer(("127.0.0.1", 0), OAuth)
        self.oauth.requests = []
        self.oauth.code = 200
        self.oauth.result = dict(access_token="SECRET-new", refresh_token="SECRET-next",
                                 id_token="SECRET-id2", account_id="ignore")
        port = self.enterContext(running(self.oauth))
        self.issuer = f"http://127.0.0.1:{port}"
        self.args += ["--issuer", self.issuer]
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.tmp_path),
                                                 "CODEX_SWITCHER_HOME": str(self.home)}))

    def cli(self, *args, fail=False):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(self.args + list(args))
        self.assertNotIn("SECRET", stream.getvalue())
        self.assertEqual(code, int(fail), stream.getvalue())
        return json.loads(stream.getvalue())

    def login(self, name, token="SECRET-old"):
        doc = dict(auth_mode="chatgpt", OPENAI_API_KEY="SECRET-api",
                   last_refresh="2026-01-01T00:00:00Z",
                   tokens=dict(account_id="id-" + name, access_token="SECRET-access",
                               refresh_token=token, id_token="SECRET-id", login_owner_id="owner",
                               oauth_provenance=dict(issuer=self.issuer, client_id="client")))
        self.auth.write_text(json.dumps(doc))
        return doc

    def profile(self, name):
        return self.home / "profiles" / (name + ".json")

    def setup_profiles(self, names="ba"):
        for n in names:
            self.login(n)
            self.cli("save", n)

    def observe(self, name="a", window="5h", pct=0, reset=600, fetched=None):
        win = dict(name=window, remaining_pct=pct, resets_at=time.time() + reset)
        gpt = dict(key=key("id-" + name), ok=True, windows=[win], plan="team",
                   fetched_at=fetched or time.time())
        self.quota.write_text(json.dumps({"providers": {"gpt": gpt}}))

    def once(self, *args):
        return self.cli("daemon", "--once", *args)

    def test_permissions_metadata(self):
        self.setup_profiles()
        for p in (self.home, self.home / "profiles", self.state, self.profile("a"),
                  self.home / "switch.lock"):
            self.assertEqual(p.stat().st_mode & 0o777, 0o700 if p.is_dir() else 0o600)
        self.assertEqual(self.cli("status", "--full")["active"]["account_key"], key("id-a"))
        self.assertNotIn("SECRET", self.state.read_text())
        self.assertEqual(len(self.cli("list")), 2)
        self.cli("save", "../x", fail=True)
        self.assertEqual(self.cli("save", "duplicate")["name"], "a")
        self.cli("remove", "a")
        self.assertFalse(self.profile("a").exists())
        self.assertIsNone(self.cli("status")["active"])

    def test_switch_sync_and_untracked(self):
        self.setup_profiles()
        latest = self.login("a", "SECRET-rotated")
        inode = self.auth.stat().st_ino
        self.cli("switch", "b")
        self.assertNotEqual(self.auth.stat().st_ino, inode)
        self.assertEqual(self.auth.stat().st_mode & 0o777, 0o600)
        self.assertEqual(read(self.profile("a")), latest)
        self.assertEqual(read(self.auth), read(self.profile("b")))
        updated = self.login("b", "SECRET-rotated")
        self.cli("sync")
        self.assertEqual(read(self.profile("b")), updated)
        unknown = self.login("z")
        self.cli("switch", "a", fail=True)
        self.cli("save", "a", fail=True)
        self.assertEqual(read(self.auth), unknown)
        self.cli("switch", "a", "--allow-untracked")
        self.assertEqual(read(self.auth), latest)
        self.assertEqual(len(read(self.state)["history"]), 2)

    def test_replace_failure(self):
        original = self.login("a")
        with patch("os.replace", side_effect=OSError("SECRET")):
            with self.assertRaises(OSError):
                atomic(self.auth, {})
        self.assertEqual(read(self.auth), original)
        self.assertFalse(list(self.tmp_path.glob(".pending-*")))

    def test_refresh(self):
        self.setup_profiles()
        original = self.login("a", "SECRET-current")
        self.cli("refresh", "a", fail=True)
        self.assertFalse(self.oauth.requests)
        self.cli("refresh", "b")
        self.assertEqual(self.oauth.requests[0], ("/oauth/token", "application/x-www-form-urlencoded",
                         dict(client_id="client", grant_type="refresh_token", refresh_token="SECRET-old")))
        b = read(self.profile("b"))
        self.assertEqual(b["tokens"]["refresh_token"], "SECRET-next")
        self.assertEqual(b["tokens"]["account_id"], "id-b")
        self.assertEqual(b["tokens"]["id_token"], "SECRET-id2")
        self.assertEqual(b["tokens"]["login_owner_id"], "owner")
        self.assertEqual(read(self.auth), original)
        self.oauth.result = dict(access_token="SECRET-only")
        self.cli("--encoding", "json", "refresh", "a", "--force")
        self.assertEqual(self.oauth.requests[-1][1], "application/json")
        self.assertEqual(self.oauth.requests[-1][2]["refresh_token"], "SECRET-current")
        self.assertEqual(read(self.auth), read(self.profile("a")))
        self.assertEqual(read(self.auth)["tokens"]["refresh_token"], "SECRET-current")
        self.assertEqual(read(self.auth)["tokens"]["access_token"], "SECRET-only")
        self.assertNotEqual(read(self.auth)["last_refresh"], original["last_refresh"])
        self.oauth.code = 400
        self.cli("refresh", "b", fail=True)
        self.assertEqual(b, read(self.profile("b")))

    def test_static_assets(self):
        config = parse(self.args + ["serve", "--port", "0", "--token", "SECRET-token"])
        with running(Server(config)) as port:
            def fetch(path, status, method="GET", headers=None):
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                    conn.request(method, path, headers=headers or {})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, status)
                    return resp.getheader("Content-Type"), resp.read().decode()

            mime, css = fetch("/static/app.css", 200)
            self.assertEqual(mime, "text/css; charset=utf-8")
            self.assertIn("#overview", css)
            mime, js = fetch("/static/app.js", 200)
            self.assertEqual(mime, "application/javascript; charset=utf-8")
            self.assertIn("localStorage", js)
            self.assertIn("/quota/refresh", js)
            fetch("/static/app.js", 403, headers={"Origin": "http://other.example"})
            fetch("/static/app.js", 401, "POST")
            fetch("/health", 401)
            for path in ("/static/../api.py", "/static/%2e%2e/api.py", "/static/index.html"):
                fetch(path, 404, headers={"Authorization": "Bearer SECRET-token"})

    def test_http(self):
        self.setup_profiles()
        c = parse(self.args + ["serve", "--port", "0", "--token", "SECRET-bearer"])
        with running(Server(c)) as port:
            def request(route, body=None, code=200, token="SECRET-bearer", method=None, origin=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
                if origin:
                    headers["Origin"] = origin
                conn.request(method or ("GET" if body is None else "POST"), route,
                             None if body is None else json.dumps(body), headers)
                response = conn.getresponse()
                raw = response.read()
                conn.close()
                self.assertNotIn(b"SECRET", raw)
                self.assertEqual(response.status, code)
                if route == "/" and code == 200:
                    self.assertIn("Codex Switcher", raw.decode())
                    self.assertIn("/static/app.js", raw.decode())
                    self.assertIn("/static/app.css", raw.decode())
                    self.assertNotIn("__PROJECT_DIR__", raw.decode())
                    self.assertNotIn("__PYTHON__", raw.decode())
                    csp = response.getheader("Content-Security-Policy")
                    self.assertIn("style-src 'self'", csp)
                    self.assertIn("script-src 'self'", csp)
                    self.assertNotIn("unsafe-inline", csp)
                    return
                self.assertEqual(json.loads(raw)["ok"], code == 200)
                return json.loads(raw).get("data")
            request("/", token="")
            request("/sync", {}, 403, origin="http://other.example")
            request("/health", code=401, token="wrong")
            request("/switch", {"name": "b"}, 401, "")
            request("/health")
            self.assertEqual(request("/status")["active"]["name"], "a")
            self.assertEqual(len(request("/profiles")), 2)
            self.assertEqual(request("/profiles/save", {})["name"], "a")
            request("/profiles/a/refresh", {"force": False}, 400)
            request("/profiles/a/refresh", {"force": "false"}, 400)
            request("/profiles/b/refresh", {})
            request("/sync", {})
            self.observe()
            self.assertEqual(request("/daemon/check", {"dry_run": True})["target"], "b")
            self.assertEqual(request("/switch", {"auto": True})["active"], "b")
            request("/switch", {"name": "a"})
            request("/switch", {"name": "SECRET-unknown"}, 400)

            active = read(self.auth)
            incoming = self.login("c")
            atomic(self.auth, active)
            payload = dict(name="third", auth=incoming)
            request("/profiles/import", payload, 401, "")
            request("/profiles/import", {**payload, "name": "../bad"}, 400)
            request("/profiles/import", {**payload, "auth": {"tokens": {"account_id": "bad"}}}, 400)
            self.assertFalse(self.profile("third").exists())
            request("/profiles/import", payload, origin=f"http://127.0.0.1:{port}")
            self.assertEqual(read(self.profile("third")), incoming)
            self.assertEqual(self.profile("third").stat().st_mode & 0o777, 0o600)
            self.assertEqual(read(self.auth), active)
            request("/profiles/import", payload, 400)
            request("/profiles/third/update", {"rename": "b"}, 400)
            request("/profiles/third/update", {"priority": True}, 400)
            request("/profiles/third/update", {"enabled": "false"}, 400)
            result = request("/profiles/third/update", {"rename": "team", "note": "研发",
                                                       "priority": 9, "enabled": False})
            self.assertEqual(result["note"], "研发")
            self.assertFalse(result["enabled"])
            self.assertEqual(read(self.profile("team")), incoming)
            request("/profiles/team", method="DELETE", code=401, token="")
            request("/profiles/team", method="DELETE")
            self.assertFalse(self.profile("team").exists())

    def test_edit_and_disabled(self):
        self.setup_profiles("cba")
        self.observe(pct=70)
        self.once()
        self.cli("edit", "a", "--rename", "main", "--note", "个人", "--priority", "0")
        active = self.cli("status")["active"]
        self.assertEqual((active["name"], active["note"], active["priority"]), ("main", "个人", 0))
        self.assertEqual(active["windows"]["5h"]["remaining_pct"], 70)
        self.cli("edit", "b", "--priority", "-1", fail=True)
        self.cli("edit", "c", "--priority", "1")
        self.observe()
        self.assertEqual(self.once("--dry-run")["target"], "c")
        self.cli("disable", "c")
        self.assertEqual(self.once("--dry-run")["target"], "b")
        self.cli("disable", "b")
        self.assertEqual(self.once()["reason"], "no_available_profile")
        self.cli("switch", "--auto", fail=True)
        self.cli("enable", "b")
        self.assertEqual(self.cli("switch", "--auto")["active"], "b")
        self.assertEqual(self.cli("switch", "c")["active"], "c")

    def test_cooldown(self):
        self.setup_profiles("cba")
        self.observe("b", "7d")
        self.assertEqual(self.once()["reason"], "inactive_key")
        self.observe()
        before = self.state.read_bytes()
        latest = self.login("a", "SECRET-rotated")
        self.assertEqual(self.once("--dry-run", "--priority", "b,c")["target"], "c")
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(read(self.auth), latest)
        self.assertEqual(self.once()["active"], "c")
        self.assertEqual(read(self.profile("a")), latest)
        self.observe("c", "7d")
        self.assertEqual(self.once()["reason"], "min_interval")
        self.assertEqual(self.once("--min-interval", "0")["reason"], "no_available_profile")
        self.assertEqual(self.cli("status")["active"]["name"], "c")

    def test_reset_and_priority(self):
        self.setup_profiles("dcba")
        self.observe("c", reset=-10)
        self.once()
        self.observe("d", pct=20)
        self.once()
        self.observe("a", "7d", pct=3)
        self.assertEqual(self.once()["reason"], "quota_available")
        choice = self.once("--threshold-7d", "3", "--priority", "b,c,d")
        self.assertEqual(choice["active"], "c")
        self.assertEqual(choice["triggered"], ["7d"])
        self.assertEqual(self.cli("status", "--full")["daemon"], choice)

    def test_stale_and_bad_quota(self):
        self.setup_profiles()
        self.quota.write_text("{")
        self.assertEqual(self.once()["reason"], "quota_unavailable")
        self.observe(reset=-1)
        self.assertEqual(self.once()["reason"], "quota_available")
        self.observe(fetched=1)
        self.assertEqual(self.once()["reason"], "older_observation")
        self.observe("unknown")
        self.assertEqual(self.once()["reason"], "unknown_or_ambiguous_key")

    def test_module_and_plist(self):
        args = [sys.executable, "-B", "-m", "codex_switcher", *self.args[2:]]
        self.login("a")
        result = subprocess.run(args + ["save", "a"], capture_output=True, check=True)
        self.assertNotIn(b"SECRET", result.stdout + result.stderr)
        self.assertTrue(self.profile("a").exists())

        def template(*options):
            xml = subprocess.check_output(args + ["launchd-plist", *options])
            plist = plistlib.loads(xml)
            self.assertTrue(plist["RunAtLoad"])
            self.assertTrue(plist["KeepAlive"])
            for stream in ("StandardOutPath", "StandardErrorPath"):
                self.assertEqual(plist[stream], str(self.home / "server.log"))
            argv = plist["ProgramArguments"][3:]
            self.assertNotIn("--token", argv)
            self.assertIn("--interval" if "daemon" in argv else "--refresh-interval", argv)
            if "serve" in argv:
                self.assertIn("--port", argv)
            return parse(argv)

        default = template()
        self.assertEqual(default.home, self.home)
        self.assertEqual((default.command, default.port, default.refresh_interval), ("serve", 18765, 1800))
        custom = template("--port", "19999", "--refresh-interval", "300", "--priority", "b,a")
        self.assertEqual((custom.port, custom.refresh_interval, custom.priority), (19999, 300, ["b", "a"]))
        legacy = template("--mode", "daemon", "--interval", "15")
        self.assertEqual((legacy.command, legacy.interval), ("daemon", 15))

    def test_cross_process_lock(self):
        self.setup_profiles()
        with (self.home / "switch.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            args = [sys.executable, "-B", "-m", "codex_switcher", *self.args, "switch", "b"]
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        proc.wait(timeout=0.4)
                    latest = self.login("a", "SECRET-mid-lock")
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0)
                self.assertNotIn(b"SECRET", out + err)
        self.assertEqual(read(self.profile("a")), latest)
        self.assertEqual(read(self.auth), read(self.profile("b")))

    def test_invalid_auth_and_untrusted_issuer(self):
        self.setup_profiles()
        doc = read(self.profile("b"))
        doc["tokens"]["oauth_provenance"]["issuer"] = self.issuer + "/unexpected"
        atomic(self.profile("b"), doc)
        self.cli("refresh", "b", fail=True)
        for invalid in ("null", "{SECRET"):
            self.auth.write_text(invalid)
            self.cli("switch", "b", fail=True)
            self.cli("refresh", "a", fail=True)
            self.assertEqual(self.auth.read_text(), invalid)
        self.assertFalse(self.oauth.requests)

    def jwt_login(self, name, email="alice@example.com", plan="team"):
        doc = self.login(name)
        payload = {"email": email, "name": "Alice", "https://api.openai.com/auth": {
            "chatgpt_plan_type": plan, "chatgpt_account_id": "untrusted-claim",
            "organizations": [{"title": "研发组", "role": "owner"}]}}
        middle = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        token = f"SECRET-header.{middle}.signature"
        doc["tokens"]["id_token"] = token
        atomic(self.auth, doc)
        return token

    def test_identification_and_deduplication(self):
        token = self.jwt_login("one")
        claims = parse_claims(token)
        self.assertEqual(claims["name"], "Alice")
        self.assertEqual(claims["chatgpt_account_id"], "untrusted-claim")
        self.assertEqual(claims["organizations"], [dict(title="研发组", role="owner")])
        first = self.cli("save")
        self.assertEqual(first["name"], "alice-team")
        self.assertEqual(first["masked_email"], "a***@example.com")
        self.assertEqual(first["plan_type"], "team")
        self.assertNotIn("alice@example.com", self.state.read_text())
        self.assertEqual(self.cli("status", "--full")["active"], first)
        self.assertEqual(self.cli("list", "--full"), [first])
        compact_list = self.cli("list")
        self.assertEqual(len(compact_list), 1)
        self.assertEqual(compact_list[0]["plan_type"], "team")
        self.assertEqual(compact_list[0]["plan_type_desc"], "Team Plus")
        self.assertNotIn("fingerprint_history", compact_list[0])
        self.assertNotIn("warmup_running", compact_list[0])
        compact_status = self.cli("status")
        self.assertNotIn("warmup_times", compact_status)
        self.assertNotIn("daemon", compact_status)
        self.assertEqual(compact_status["active"]["plan_type_desc"], "Team Plus")
        self.cli("disable", "alice-team")
        self.cli("edit", "alice-team", "--note", "old", "--priority", "2")
        new = self.jwt_login("one", plan="plus")
        updated = self.cli("save")
        self.assertEqual(updated["name"], "alice-team")
        self.assertEqual(updated["plan_type"], "plus")
        self.assertEqual((updated["note"], updated["priority"], updated["enabled"]), ("old", 2, False))
        self.assertEqual(read(self.profile("alice-team"))["tokens"]["id_token"], new)
        self.jwt_login("two")
        other = self.cli("save")
        self.assertEqual(other["name"], "alice-team-" + key("id-two")[:4])
        self.assertEqual(len(self.cli("list")), 2)

    def test_missing_email_and_invalid_jwt(self):
        self.jwt_login("third", None, "pro")
        self.assertEqual(self.cli("save")["name"], "pro-" + key("id-third")[:6])
        self.login("invalid")
        self.assertEqual(self.cli("save")["name"], "unknown-" + key("id-invalid")[:6])
        for token in (None, "a.b.c", "x.e30.y", "bad.@@@@.bad", 42):
            self.assertIsNone(parse_claims(token)["email"])


class UsageServer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        aid = self.headers.get("ChatGPT-Account-Id", "")
        self.server.requests.append((self.path, auth, aid,
                                     self.headers.get("Accept"), self.headers.get("User-Agent")))
        handler = self.server.handler
        code, payload, extra_headers = handler(aid, auth)
        self.send_response(code)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if payload is not None:
            self.wfile.write(json.dumps(payload).encode())


def usage_payload(used_5h=20, used_7d=10, limit_reached=False, allowed=True,
                  plan="team", reset_5h=3600, reset_7d=86400):
    now = int(time.time())
    return {
        "plan_type": plan,
        "rate_limit": {
            "allowed": allowed,
            "limit_reached": limit_reached,
            "primary_window": {
                "used_percent": used_5h,
                "limit_window_seconds": 18000,
                "reset_after_seconds": max(0, reset_5h),
                "reset_at": now + reset_5h,
            },
            "secondary_window": {
                "used_percent": used_7d,
                "limit_window_seconds": 604800,
                "reset_after_seconds": max(0, reset_7d),
                "reset_at": now + reset_7d,
            },
        },
    }


class TestLiveQuota(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("codex_switcher.warmup.claim", return_value=None))
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.home = self.tmp_path / "data"
        self.auth = self.tmp_path / "auth.json"
        self.quota = self.tmp_path / "quota.json"
        self.state = self.home / "state.json"

        self.oauth = HTTPServer(("127.0.0.1", 0), OAuth)
        self.oauth.requests = []
        self.oauth.code = 200
        self.oauth.result = dict(access_token="SECRET-refreshed", refresh_token="SECRET-next",
                                 id_token="SECRET-id2")
        oauth_port = self.enterContext(running(self.oauth))
        self.issuer = f"http://127.0.0.1:{oauth_port}"

        self.responses = {}
        self.usage = HTTPServer(("127.0.0.1", 0), UsageServer)
        self.usage.requests = []
        self.usage.handler = self._handle_usage
        usage_port = self.enterContext(running(self.usage))
        self.usage_url = f"http://127.0.0.1:{usage_port}/backend-api/wham/usage"

        self.args = ["--home", str(self.home), "--auth", str(self.auth), "--quota", str(self.quota),
                     "--issuer", self.issuer, "--usage-url", self.usage_url]
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.tmp_path),
                                                 "CODEX_SWITCHER_HOME": str(self.home)}))

    def _handle_usage(self, aid, auth):
        entry = self.responses.get(aid)
        if callable(entry):
            return entry(aid, auth)
        if entry is None:
            return 200, usage_payload(), {}
        return entry

    def cli(self, *args, fail=False):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(self.args + list(args))
        self.assertNotIn("SECRET", stream.getvalue())
        self.assertEqual(code, int(fail), stream.getvalue())
        return json.loads(stream.getvalue())

    def login(self, name, access="SECRET-access", refresh="SECRET-refresh"):
        doc = dict(auth_mode="chatgpt", OPENAI_API_KEY="SECRET-api",
                   last_refresh="2026-01-01T00:00:00Z",
                   tokens=dict(account_id="id-" + name, access_token=access,
                               refresh_token=refresh, id_token="SECRET-id",
                               oauth_provenance=dict(issuer=self.issuer, client_id="client")))
        self.auth.write_text(json.dumps(doc))
        return doc

    def setup_profiles(self, names="ba"):
        for n in names:
            self.login(n, access="SECRET-access-" + n, refresh="SECRET-refresh-" + n)
            self.cli("save", n)

    def test_probe_live_headers_and_parsing(self):
        self.setup_profiles("ba")
        self.responses["id-a"] = (200, usage_payload(used_5h=100, used_7d=16, limit_reached=True, allowed=False), {})
        self.responses["id-b"] = (200, usage_payload(used_5h=25.5, used_7d=40, plan="plus"), {})

        result = self.cli("probe", "--full")
        self.assertEqual(len(result), 2)
        by_name = {p["name"]: p for p in result}

        self.assertEqual(by_name["a"]["windows"]["5h"]["remaining_pct"], 0.0)
        self.assertEqual(by_name["a"]["windows"]["7d"]["remaining_pct"], 84.0)
        self.assertTrue(by_name["a"]["limit_reached"])
        self.assertEqual(by_name["a"]["plan"], "team")
        self.assertEqual(by_name["a"]["cooldown"], ["5h"])
        self.assertIsNone(by_name["a"]["quota_error"])

        self.assertEqual(by_name["b"]["windows"]["5h"]["remaining_pct"], 74.5)
        self.assertEqual(by_name["b"]["windows"]["7d"]["remaining_pct"], 60.0)
        self.assertFalse(by_name["b"]["limit_reached"])
        self.assertEqual(by_name["b"]["plan"], "plus")
        self.assertEqual(by_name["b"]["cooldown"], [])

        # Verify request headers
        self.assertEqual(len(self.usage.requests), 2)
        for path, auth, aid, accept, ua in self.usage.requests:
            self.assertEqual(path, "/backend-api/wham/usage")
            self.assertTrue(auth.startswith("Bearer SECRET-access-"))
            self.assertEqual(accept, "application/json")
            self.assertEqual(ua, "codex-cli")
        self.assertNotIn("SECRET", self.state.read_text())

        compact_probe = self.cli("probe")
        self.assertEqual(len(compact_probe), 2)
        self.assertNotIn("fingerprint_history", compact_probe[0])
        self.assertEqual({p["name"]: p["plan_type_desc"] for p in compact_probe},
                         {"a": "Team Plus", "b": "Plus"})

    def test_limit_reached_blocks_even_with_nonzero_pct(self):
        from codex_switcher import quota as q
        now = time.time()
        wins = {"5h": {"remaining_pct": 5.0, "resets_at": now + 600}}
        self.assertEqual(q.blocked(wins, {"5h": 0, "7d": 0}, now, limit_reached=True), ["limit_reached"])
        expired = {"5h": {"remaining_pct": 5.0, "resets_at": now - 10}}
        self.assertEqual(q.blocked(expired, {"5h": 0, "7d": 0}, now, limit_reached=True), [])

    def test_redirect_rejected_safely(self):
        self.setup_profiles("a")
        self.responses["id-a"] = (302, None, {"Location": "http://127.0.0.1/other"})
        res = self.cli("probe", "a")
        self.assertIsNotNone(res["quota_error"])
        self.assertNotIn("SECRET", res["quota_error"])

    def test_401_inactive_auto_refresh_and_retry(self):
        self.setup_profiles("ba")
        def b_handler(aid, auth):
            if auth == "Bearer SECRET-access-b":
                return 401, {"detail": "SECRET-expired"}, {}
            if auth == "Bearer SECRET-refreshed":
                return 200, usage_payload(used_5h=10, used_7d=5), {}
            return 500, {}, {}
        self.responses["id-b"] = b_handler

        res = self.cli("probe", "b")
        self.assertEqual(len(self.oauth.requests), 1)
        self.assertEqual(res["windows"]["5h"]["remaining_pct"], 90.0)
        self.assertIsNone(res.get("quota_error"))
        saved_b = read(self.home / "profiles" / "b.json")
        self.assertEqual(saved_b["tokens"]["access_token"], "SECRET-refreshed")
        self.assertEqual(saved_b["tokens"]["refresh_token"], "SECRET-next")

    def test_401_active_never_steals_refresh_token(self):
        self.setup_profiles("ba")
        self.responses["id-a"] = lambda aid, auth: (
            (200, usage_payload(used_5h=30, used_7d=20), {})
            if auth == "Bearer SECRET-codex-updated"
            else (401, {"detail": "unauthorized"}, {})
        )
        # First probe: auth.json still has old token -> must NOT call oauth.refresh
        res1 = self.cli("probe", "a")
        self.assertEqual(len(self.oauth.requests), 0)
        self.assertIsNotNone(res1["quota_error"])

        # Simulate Codex updating auth.json externally mid-flight on 401 retry:
        # Write old token into profile, but write new token into auth.json BEFORE probe reads it,
        # OR update auth.json during the first 401 response!
        calls = {"n": 0}
        def active_race(aid, auth):
            calls["n"] += 1
            if calls["n"] == 1:
                self.login("a", access="SECRET-codex-updated", refresh="SECRET-refresh-a")
                return 401, {"detail": "expired"}, {}
            if auth == "Bearer SECRET-codex-updated":
                return 200, usage_payload(used_5h=30, used_7d=20), {}
            return 401, {}, {}
        self.responses["id-a"] = active_race
        res2 = self.cli("probe", "a")
        self.assertEqual(len(self.oauth.requests), 0)
        self.assertIsNone(res2.get("quota_error"))
        self.assertEqual(res2["windows"]["5h"]["remaining_pct"], 70.0)

    def test_auto_switch_skips_exhausted_and_failed_candidates(self):
        self.setup_profiles("edcba")
        # a is active and exhausted
        self.responses["id-a"] = (200, usage_payload(used_5h=100, used_7d=20, limit_reached=True, allowed=False), {})
        # b is exhausted (even though it would be alphabetically first!)
        self.responses["id-b"] = (200, usage_payload(used_5h=100, used_7d=10, limit_reached=True, allowed=False), {})
        # c fails with 500
        self.responses["id-c"] = (500, {"error": "down"}, {})
        # d has 30% remaining on 5h
        self.responses["id-d"] = (200, usage_payload(used_5h=70, used_7d=10), {})
        # e has 85% remaining on 5h (best!)
        self.responses["id-e"] = (200, usage_payload(used_5h=15, used_7d=40), {})

        # Daemon dry-run should pick e, not b or c or d
        dry = self.cli("daemon", "--once", "--dry-run")
        self.assertEqual(dry["action"], "would_switch")
        self.assertEqual(dry["target"], "e")
        self.assertEqual(dry["triggered"], ["5h"])

        # Real daemon switch should switch to e
        switched = self.cli("daemon", "--once")
        self.assertEqual(switched["action"], "switch")
        self.assertEqual(switched["active"], "e")
        self.assertFalse(switched["all_exhausted"])
        self.assertIsNone(switched["next_reset_at"])

        # Now mark all profiles as failed/unknown reset -> must stay with no_available_profile
        for aid in ("id-a", "id-b", "id-c", "id-d", "id-e"):
            self.responses[aid] = (500, {"error": "down"}, {})
        stay = self.cli("--quota-ttl", "0", "switch", "--auto")
        self.assertEqual(stay["action"], "stay")
        self.assertEqual(stay["reason"], "no_available_profile")
        self.assertTrue(stay["all_exhausted"])
        self.assertEqual(self.cli("status")["active"]["name"], "e")

    def test_manual_switch_blocks_exhausted_and_allows_force(self):
        self.setup_profiles("ba")
        self.responses["id-a"] = (200, usage_payload(used_5h=10, used_7d=10), {})
        self.responses["id-b"] = (200, usage_payload(used_5h=100, used_7d=20, limit_reached=True,
                                                     allowed=False, reset_5h=1800), {})
        err = self.cli("switch", "b", fail=True)
        self.assertIn("--force", err["error"])
        self.assertIn("无可用额度", err["error"])
        self.assertEqual(self.cli("status")["active"]["name"], "a")

        forced = self.cli("switch", "b", "--force")
        self.assertEqual(forced["action"], "switch")
        self.assertEqual(forced["active"], "b")

    def test_auto_switch_stays_when_active_has_quota(self):
        self.setup_profiles("ba")
        self.responses["id-a"] = (200, usage_payload(used_5h=20, used_7d=10), {})
        self.responses["id-b"] = (200, usage_payload(used_5h=5, used_7d=5), {})
        stay = self.cli("switch", "--auto")
        self.assertEqual(stay["action"], "stay")
        self.assertEqual(stay["active"], "a")
        self.assertEqual(stay["reason"], "quota_available")
        self.assertFalse(stay["all_exhausted"])
        self.assertIn("仍有可用额度", stay["message"])

        forced = self.cli("switch", "--auto", "--force")
        self.assertEqual(forced["action"], "switch")
        self.assertEqual(forced["active"], "b")

    def test_all_exhausted_switches_to_earliest_recovery_and_agent_hints(self):
        self.setup_profiles("cba")
        # a (active): 5h exhausted, resets in 3600s
        self.responses["id-a"] = (200, usage_payload(used_5h=100, used_7d=20, limit_reached=True,
                                                     allowed=False, reset_5h=3600, reset_7d=86400), {})
        # b: BOTH 5h (600s) and 7d (10000s) exhausted -> real available_at is max = 10000s
        self.responses["id-b"] = (200, usage_payload(used_5h=100, used_7d=100, limit_reached=True,
                                                     allowed=False, reset_5h=600, reset_7d=10000), {})
        # c: 5h exhausted (1200s), 7d OK -> real available_at is 1200s (EARLIEST!)
        self.responses["id-c"] = (200, usage_payload(used_5h=100, used_7d=15, limit_reached=True,
                                                     allowed=False, reset_5h=1200, reset_7d=86400), {})

        # Dry-run daemon should propose switching to c (not b!)
        dry = self.cli("daemon", "--once", "--dry-run")
        self.assertEqual(dry["action"], "would_switch")
        self.assertEqual(dry["target"], "c")
        self.assertTrue(dry["all_exhausted"])
        self.assertIsNotNone(dry["next_reset_at"])
        self.assertTrue(dry["next_reset_at"].endswith("+08:00"))
        self.assertTrue(dry["next_reset_iso"].endswith("+08:00"))
        self.assertTrue(1100 <= dry["retry_after_seconds"] <= 1250)
        self.assertIn("c", dry["message"])

        # switch --auto should actually switch to c
        res = self.cli("switch", "--auto")
        self.assertEqual(res["action"], "switch")
        self.assertEqual(res["active"], "c")
        self.assertTrue(res["all_exhausted"])
        self.assertTrue(1100 <= res["retry_after_seconds"] <= 1250)
        self.assertIn("c", res["message"])

        # Running switch --auto again while c is active and earliest should stay on c
        stay = self.cli("switch", "--auto")
        self.assertEqual(stay["action"], "stay")
        self.assertEqual(stay["active"], "c")
        self.assertEqual(stay["reason"], "all_exhausted")
        self.assertTrue(stay["all_exhausted"])
        self.assertIsNotNone(stay["next_reset_at"])
        self.assertTrue(stay["next_reset_at"].endswith("+08:00"))
        self.assertTrue(stay["next_reset_iso"].endswith("+08:00"))
        self.assertTrue(1100 <= stay["retry_after_seconds"] <= 1250)
        self.assertIn("c", stay["message"])

        # status also exposes recovery hints for agents
        st = self.cli("status")
        self.assertTrue(st["all_exhausted"])
        self.assertIsNotNone(st["next_reset_at"])
        self.assertRegex(st["next_reset_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+08:00$")
        self.assertEqual(st["next_reset_at"], st["next_reset_iso"])
        self.assertTrue(st["next_reset_iso"].endswith("+08:00"))
        self.assertTrue(st["active"]["windows"]["5h"]["resets_at"].endswith("+08:00"))
        self.assertTrue(1100 <= st["retry_after_seconds"] <= 1250)
        self.assertIn("c", st["message"])

    def test_settings_and_background_tick(self):
        self.setup_profiles()
        self.responses["id-a"] = (200, usage_payload(used_5h=100), {})
        config = parse(self.args + ["serve", "--port", "0", "--refresh-interval", "300", "--token", "test"])
        server = Server(config)
        with running(server) as port:
            def settings(body, status=200):
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                    conn.request("POST", "/settings", json.dumps(body),
                                 {"Content-Type": "application/json", "Authorization": "Bearer test"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, status)
                    raw = resp.read()
                    self.assertNotIn(b"\\u", raw)
                    return json.loads(raw).get("data")

            self.assertEqual(server._current_interval(), 300)
            profiles = Store(config).run("background_tick")
            self.assertEqual([p["name"] for p in profiles if p["active"]], ["a"])
            self.assertEqual(len(self.usage.requests), 2)
            with patch.object(server, "wake_refresh", wraps=server.wake_refresh) as wake:
                for bad in ({"auto_switch": 1}, {"refresh_minutes": True}, {"refresh_minutes": 1441}):
                    settings(bad, 400)
                wake.assert_not_called()
                self.assertFalse(settings({"refresh_minutes": 0})["auto_switch"])
                wake.assert_called_once()
            self.assertEqual(server._current_interval(), 0)
            result = settings({"auto_switch": True, "refresh_minutes": 10})
            self.assertIn("已开启", result["message"])
            self.assertEqual(server._current_interval(), 600)
            self.assertTrue(Store(config).run("status")["auto_switch"])
            decision = Store(config).run("background_tick")
            self.assertEqual((decision["action"], decision["active"]), ("switch", "b"))
            self.assertEqual(decision["triggered"], ["5h"])
            self.assertEqual(Store(config).run("status")["active"]["name"], "b")

    def test_http_quota_refresh_endpoint(self):
        self.setup_profiles("cba")
        self.cli("disable", "c")
        self.responses["id-a"] = (200, usage_payload(used_5h=40, used_7d=10), {})
        self.responses["id-b"] = (200, usage_payload(used_5h=20, used_7d=5), {})
        self.responses["id-c"] = (200, usage_payload(used_5h=5, used_7d=5), {})

        c = parse(self.args + ["serve", "--port", "0", "--token", "SECRET-tok"])
        with running(Server(c)) as port:
            def req(route, body=None, code=200):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                headers = {"Authorization": "Bearer SECRET-tok", "Content-Type": "application/json"}
                conn.request("GET" if body is None else "POST", route,
                             None if body is None else json.dumps(body), headers)
                resp = conn.getresponse()
                raw = resp.read()
                conn.close()
                self.assertNotIn(b"SECRET", raw)
                self.assertEqual(resp.status, code)
                if route == "/":
                    return raw.decode()
                data = json.loads(raw)
                self.assertEqual(data["ok"], code == 200)
                return data.get("data")

            html = req("/")
            self.assertIn("刷新额度", html)
            self.assertIn("/static/app.js", html)

            # Refresh all enabled (a and b, skips disabled c)
            all_res = req("/quota/refresh", {})
            by_name = {p["name"]: p for p in all_res}
            self.assertEqual(by_name["a"]["windows"]["5h"]["remaining_pct"], 60.0)
            self.assertEqual(by_name["b"]["windows"]["5h"]["remaining_pct"], 80.0)
            self.assertEqual(by_name["c"]["windows"], {})

            # Refresh specific disabled profile c
            single = req("/quota/refresh", {"name": "c"})
            self.assertEqual(single["name"], "c")
            self.assertEqual(single["windows"]["5h"]["remaining_pct"], 95.0)

            # Manual HTTP switch to exhausted profile rejected unless force=True
            self.responses["id-b"] = (200, usage_payload(used_5h=100, limit_reached=True,
                                                         allowed=False, reset_5h=900), {})
            req("/quota/refresh", {"name": "b"})
            req("/switch", {"name": "b"}, code=400)
            forced = req("/switch", {"name": "b", "force": True})
            self.assertEqual(forced["active"], "b")

    def test_warmup_injects_system_proxies_without_overriding(self):
        from codex_switcher.warmup import _inject_system_proxies

        fake_proxies = {
            "http": "http://127.0.0.1:7897",
            "https": "http://127.0.0.1:7897",
            "socks": "http://127.0.0.1:7897",
        }
        with patch("urllib.request.getproxies", return_value=fake_proxies):
            env = {"PATH": "/usr/bin"}
            _inject_system_proxies(env)
            self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:7897")
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7897")
            self.assertEqual(env["ALL_PROXY"], "http://127.0.0.1:7897")

            custom = {"HTTPS_PROXY": "http://10.0.0.1:8080"}
            _inject_system_proxies(custom)
            self.assertEqual(custom["HTTPS_PROXY"], "http://10.0.0.1:8080")
            self.assertEqual(custom["HTTP_PROXY"], "http://127.0.0.1:7897")

