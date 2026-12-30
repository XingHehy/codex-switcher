import contextlib
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from codex_switcher import quota, warmup
from codex_switcher.__main__ import main, parse
from codex_switcher.api import Server, WEB
from codex_switcher.core import Store
from codex_switcher.storage import Error, atomic, read
from tests.test_switcher import running


def usage(five=100, seven=100, limited=False, reset=4000000000):
    return dict(plan=None, fetched_at=1, limit_reached=limited, windows={
        "5h": dict(remaining_pct=five, resets_at=reset),
        "7d": dict(remaining_pct=seven, resets_at=reset)})


class TestWarmup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), OPENAI_API_KEY="secret"))
        self.args = ["--home", str(self.root / "store"), "--usage-url", "https://unused.invalid"]
        self.config = parse(self.args + ["serve", "--port", "0", "--token", ""])
        self.store = Store(self.config)
        self.auth = self.root / ".codex/auth.json"
        atomic(self.auth, dict(tokens=dict(account_id="id-a", access_token="current", refresh_token="private")))
        self.before = self.auth.stat()
        self.store.run("save", name="a")
        self.fetch = self.enterContext(patch.object(quota, "fetch_live", return_value=usage()))
        self.execute = self.enterContext(patch.object(warmup, "execute"))

    def tearDown(self):
        self.assertEqual(self.auth.stat().st_ino, self.before.st_ino)
        self.assertEqual(self.auth.stat().st_mtime_ns, self.before.st_mtime_ns)
        self.assertEqual(read(self.auth)["tokens"]["refresh_token"], "private")

    def test_settings(self):
        st = self.store.run("status")
        self.assertTrue(st["warmup_enabled"] and st["profiles"][0]["warmup_enabled"])
        self.assertEqual(st["warmup_times"], ["05:29", "10:31", "15:33", "20:35"])
        for bad in ["01:00", [1], ["1:00"], ["24:00"], ["12:60"], [" 09:00"], ["０１:00"]]:
            with self.assertRaises(Error):
                self.store.run("settings", warmup_times=bad)
        self.store.run("settings", warmup_times=["23:59", "00:00", "23:59"])
        self.assertEqual(self.store.run("status")["warmup_times"], ["00:00", "23:59"])
        self.store.run("settings", warmup_times=[])
        self.assertIsNone(self.store.run("status")["next_warmup_at"])

    def test_slots(self):
        def claim(stamp):
            with patch("time.time", return_value=datetime.fromisoformat(stamp+"+08:00").timestamp()):
                return warmup.claim(self.config.home)
        self.assertIsNone(claim("2026-01-01T05:28:59"))
        self.assertEqual(claim("2026-01-01T05:29:00"), "2026-01-01 05:29")
        self.assertIsNone(claim("2026-01-01T05:29:59"))
        self.assertTrue(claim("2026-01-01T10:31:50"))
        self.assertIsNone(claim("2026-01-01T05:29:10"))
        self.assertIsNone(claim("2026-01-01T15:36:00"))
        self.assertTrue(claim("2026-01-02T05:29:20"))
        self.store.run("settings", warmup_enabled=False)
        self.assertIsNone(claim("2026-01-02T10:31:00"))
        self.assertIsNone(self.store.run("status")["next_warmup_at"])

    def test_quota(self):
        only_7d_active = dict(plan="self_serve_business_prolite", fetched_at=1, limit_reached=False,
                              windows={"7d": dict(remaining_pct=94, resets_at=4000000000)})
        only_7d_full = dict(plan="self_serve_business_prolite", fetched_at=1, limit_reached=False,
                            windows={"7d": dict(remaining_pct=100, resets_at=4000000000)})
        only_7d_expired = dict(plan="self_serve_business_prolite", fetched_at=1, limit_reached=False,
                               windows={"7d": dict(remaining_pct=94, resets_at=1)})
        empty_w = dict(plan=None, fetched_at=1, limit_reached=False, windows={})
        for response, force, reason in [
                (usage(99), False, "window_active"), (usage(99), True, None),
                (usage(80, 0), True, "quota_exhausted"), (usage(limited=True), True, "quota_exhausted"),
                (only_7d_active, False, "window_7d_active"), (only_7d_active, True, None),
                (only_7d_full, False, None), (only_7d_expired, False, None),
                (empty_w, False, "quota_unavailable"),
                (usage(80, reset=1), False, None), (usage(), False, None)]:
            self.fetch.return_value = response
            self.execute.reset_mock()
            result, = self.store.run("warmup", force=force)
            self.assertEqual(result["reason"], reason)
            self.assertEqual(result["status"], "skipped" if reason else "success")
            self.assertEqual(self.execute.call_count, int(not reason))
            self.assertEqual(self.store.run("status")["active"]["last_warmup_reason"], reason)
        self.fetch.side_effect = quota.UnauthorizedError("expired")
        self.execute.reset_mock()
        with patch("codex_switcher.oauth.refresh") as refresh:
            self.assertEqual(self.store.run("warmup", force=True)[0]["status"], "failed")
            refresh.assert_not_called()
            self.execute.assert_not_called()

    def test_in_progress_and_failure(self):
        def executor(doc):
            result, = Store(self.config).run("warmup", name="a", force=True)
            self.assertEqual(result["reason"], "in_progress")
            raise OSError("private")

        result, = self.store.run("warmup", executor=executor)
        self.assertEqual(result["reason"], "exec_failed")
        self.assertEqual(self.store.run("status")["active"]["last_warmup_status"], "failed")
        self.execute.assert_not_called()

    def test_backup_refresh_and_selection(self):
        atomic(self.config.home / "profiles/b.json", dict(tokens=dict(account_id="id-b", access_token="old")))
        self.store.run("edit", name="a", enabled=False)
        self.fetch.side_effect = [quota.UnauthorizedError("expired"), usage()]
        with patch("codex_switcher.oauth.refresh", side_effect=lambda d, *_: d["tokens"].update(access_token="new")):
            self.store.run("warmup")
        self.assertEqual(self.execute.call_args.args[0]["tokens"]["access_token"], "new")
        self.store.run("edit", name="b", warmup_enabled=False)
        self.assertEqual(self.store.run("warmup"), [])
        self.assertEqual(self.store.run("warmup", name="b", force=True)[0]["reason"], "disabled")

    def test_http(self):
        self.enterContext(patch.object(warmup, "claim", return_value=None))
        port = self.enterContext(running(Server(self.config)))

        def request(path, body=None, code=200):
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                conn.request("GET" if body is None else "POST", path, json.dumps(body),
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, code)
                return json.loads(response.read()).get("data")

        for url, bad in [("/settings", {"warmup_times": ["24:12"]}), ("/settings", {"warmup_enabled": 1}),
                         ("/settings", {"warmup_times": None}), ("/profiles/a/update", {"warmup_enabled": 0}),
                         ("/warmup", {"force": "true"}), ("/warmup", {"name": "missing"})]:
            request(url, bad, 400)
        request("/settings", {"warmup_times": ["21:20"], "warmup_enabled": False})
        request("/profiles/a/update", {"warmup_enabled": False})
        self.assertEqual(request("/warmup", {"sync": True}), [])
        self.assertFalse(request("/status")["profiles"][0]["warmup_enabled"])
        request("/profiles/a/update", {"warmup_enabled": True})
        self.fetch.return_value = usage(90)
        self.assertEqual(request("/warmup", {"name": "a", "force": True, "sync": True})[0]["status"], "success")
        st = request("/status")
        self.assertEqual(st["warmup_times"], ["21:20"])
        self.assertIsNone(st["next_warmup_at"])
        self.assertEqual(st["active"]["last_warmup_status"], "success")

    def test_stale_running_after_restart(self):
        state = read(self.store.state_path)
        state["profiles"]["a"].update(last_warmup_status="running", last_warmup_at=4000000000)
        atomic(self.store.state_path, state)
        active = Store(self.config).run("status")["active"]
        self.assertFalse(active["warmup_running"])
        self.assertIsNone(active["last_warmup_status"])
        self.assertEqual(self.store.run("warmup")[0]["status"], "success")

    def test_server_wake(self):
        now = datetime.fromisoformat("2026-01-01T23:59:20+08:00").timestamp()
        self.enterContext(patch("time.time", return_value=now))
        event, release = threading.Event(), threading.Event()
        self.execute.side_effect = lambda _: event.set() or release.wait(5)
        self.store.run("settings", refresh_minutes=0, warmup_times=[])
        with Server(self.config) as server:
            self.store.run("settings", warmup_times=["23:59"])
            server.wake_warmup()
            try:
                self.assertTrue(event.wait(3))
                self.assertTrue(self.store.run("status")["active"]["warmup_running"])
                job = self.store.run("warmup", name="a", background=True)
                self.assertEqual(job["already_running"], ["a"])
            finally:
                release.set()
        self.execute.assert_called_once()
        st = self.store.run("status")
        self.assertEqual(st["active"]["last_warmup_slot"], "2026-01-01 23:59")
        self.assertEqual(st["next_warmup_at"], "2026-01-02T23:59:00+08:00")

    def test_cli(self):
        buf = io.StringIO()
        self.fetch.return_value = usage(80)
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.args + ["warmup", "a", "--force"]), 0)
            for args in (["a", "b"], ["--for"], ["--force=true"]):
                with self.assertRaises(SystemExit):
                    parse(["warmup", *args])
        self.assertEqual(json.loads(buf.getvalue())[0]["status"], "success")


class TestExecutor(unittest.TestCase):
    def test_isolation(self):
        paths = []
        doc = dict(tokens=dict(account_id="test", refresh_token="secret", access_token="access"))

        def run(cmd, cwd, env, **options):
            home = Path(env["CODEX_HOME"])
            paths.append(home)
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("CODEX_AUTH_JSON", env)
            self.assertEqual((home / "auth.json").stat().st_mode & 0o777, 0o600)
            tokens = read(home / "auth.json")["tokens"]
            self.assertEqual(tokens["access_token"], "access")
            self.assertFalse(tokens["refresh_token"])
            self.assertIn("read-only", cmd)
            self.assertIn("--ephemeral", cmd)
            self.assertTrue(options["start_new_session"])
            proc = Mock(pid=12345)
            if len(paths) == 2:
                proc.wait.side_effect = subprocess.TimeoutExpired(cmd, 40)
                proc.poll.return_value = None
            else:
                proc.wait.return_value = 0
                proc.poll.return_value = 0
            return contextlib.nullcontext(proc)

        with (patch("codex_switcher.login.binary", return_value="codex"),
              patch.dict(os.environ, OPENAI_API_KEY="test", CODEX_AUTH_JSON="secret"),
              patch("subprocess.Popen", side_effect=run), patch("os.killpg") as kill):
            self.assertEqual(warmup.invoke(warmup.execute, doc), ("success", None))
            self.assertEqual(warmup.invoke(warmup.execute, doc), ("failed", "timeout"))
        kill.assert_called_once()
        self.assertTrue(all(not p.parent.exists() for p in paths))
        self.assertEqual(doc["tokens"]["refresh_token"], "secret")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_countdown(self):
        js = (WEB / "app.js").read_text()
        functions = js[js.index("function toDate"):js.index("const reasons")]
        cases = [0, 1, 60, 61, 3599, 3600, 17999, 18000, 86399, 86400, 172799]
        script = functions + "Date.now=()=>0; console.log(JSON.stringify(" + json.dumps(cases) + ".map(countdown)))"
        actual = json.loads(subprocess.check_output(["node", "-e", script]))
        self.assertEqual(actual, ["已重置", "1分钟后", "1分钟后", "2分钟后", "1小时后", "1小时后",
                                  "5小时后", "5小时后", "1天后", "1天后", "2天后"])
