import contextlib
import http.client
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_switcher import _fingerprint_worker, fingerprint as fp, quota
from codex_switcher.__main__ import main, parse
from codex_switcher.api import Server
from codex_switcher.core import Store
from codex_switcher.storage import Error, atomic, read
from tests.test_switcher import running
from tests.test_warmup import usage


MODEL = "gpt-6.3-astra"


def sample(model=MODEL, probability=0.991):
    return json.dumps(dict(decision="scored", results=[
        dict(model=model, score=3.04, probability=probability),
        dict(model="second", score=2.1, probability=0.003),
        dict(model="third", score=1.7, probability=0.002),
        dict(model="fourth", score=1.1, probability=0.001)]))


class TestDetection(unittest.TestCase):
    def detect(self, *samples):
        executor = Mock(side_effect=samples)
        result = fp.detect({}, MODEL, "medium", executor)
        self.assertEqual(executor.call_count, len(samples))
        return result

    def test_sdk_json_and_thresholds(self):
        raw = json.dumps({"analysis": json.loads(sample())})
        leading = fp.leading(raw)
        self.assertEqual(leading["model"], MODEL)
        self.assertEqual(leading["score"], 3.04)
        self.assertAlmostEqual(leading["confidence"], 99.1)
        self.assertEqual(self.detect(sample(MODEL.upper(), .5))["status"], "ok")
        for p in (.30, .499):
            self.assertEqual(self.detect(sample(probability=p))["reason"], "inconclusive")

    def test_retry(self):
        mismatch = sample("other")
        self.assertEqual(self.detect(mismatch, sample())["status"], "ok")
        self.assertEqual(self.detect(sample(probability=.29), mismatch)["status"], "degraded")
        self.assertEqual(self.detect(mismatch, sample(probability=.2))["reason"], "low_confidence")
        self.assertEqual(self.detect(mismatch, OSError("private"))["status"], "failed")

    def test_bad_results(self):
        for bad in ("invalid", "{}", "null", '{"decision":"partial"}', sample(probability=None),
                    sample(probability=1.01), sample(probability=float("nan")), sample(probability=True)):
            self.assertEqual(self.detect(bad)["status"], "failed")
        with patch("importlib.util.find_spec", return_value=None):
            self.assertEqual(fp.detect({}, MODEL, "high")["reason"], fp.MISSING)

    def test_sdk_worker(self):
        sdk = Mock()
        sdk.generate_challenges.return_value = [
            dict(id=f"probe-{i}", prompt=f"prompt-{i}", expected_count=300+i) for i in range(3)]
        sdk.load.return_value.analyze.return_value = json.loads(sample())

        def reply(cmd, cwd, input, **options):
            self.assertEqual(cmd[:2], ["codex", "exec"])
            self.assertEqual(cmd[cmd.index("--model")+1], MODEL)
            self.assertEqual(cmd[cmd.index("--effort")+1], "medium")
            self.assertIn("read-only", cmd)
            self.assertIn("--ephemeral", cmd)
            (cwd / cmd[cmd.index("--output-last-message")+1]).write_bytes(input)

        out = io.StringIO()
        with (tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as root,
              contextlib.chdir(root), patch.dict("sys.modules", lmfpd=sdk),
              patch("subprocess.run", side_effect=reply), contextlib.redirect_stdout(out)):
            _fingerprint_worker.main("codex", MODEL, "medium", "bank")
            sdk.load.return_value.analyze.assert_called_once_with(
                [dict(text=f"prompt-{i}", expected_count=300+i) for i in range(3)], strict=True)
            self.assertEqual(fp.leading(out.getvalue())["model"], MODEL)

    def test_group_cleanup(self):
        doc = dict(tokens=dict(account_id="test", refresh_token="secret", access_token="access"),
                   OPENAI_API_KEY="key")
        roots = []

        def start(cmd, cwd, env, **kwargs):
            home = Path(env["CODEX_HOME"])
            roots.append(home.parent)
            self.assertEqual(home.parent, Path(env["HOME"]))
            self.assertEqual(cwd.parent, home.parent)
            self.assertEqual(cmd[0], os.sys.executable)
            self.assertEqual(cmd[2:5], ["/fake/codex", MODEL, "medium"])
            self.assertTrue(kwargs["start_new_session"])
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("CODEX_AUTH_JSON", env)
            auth = home / "auth.json"
            self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
            self.assertIsNone(read(auth)["OPENAI_API_KEY"])
            self.assertEqual(read(auth)["tokens"]["refresh_token"], "")
            proc = Mock(returncode=0, pid=321)
            proc.communicate.side_effect = ([(sample(), None)] if len(roots) == 1
                                            else subprocess.TimeoutExpired(cmd, 150))
            return contextlib.nullcontext(proc)

        with (patch.dict(os.environ, OPENAI_API_KEY="key", CODEX_AUTH_JSON="private"),
              patch("codex_switcher.login.binary", return_value="/fake/codex"),
              patch("importlib.util.find_spec", return_value=True),
              patch("subprocess.Popen", side_effect=start), patch("os.killpg") as kill):
            self.assertEqual(fp.detect(doc, MODEL, "medium")["status"], "ok")
            self.assertEqual(fp.detect(doc, MODEL, "medium")["reason"], "timeout")
            self.assertEqual(kill.call_count, 2)
        self.assertTrue(all(not root.exists() for root in roots))
        self.assertEqual(doc["tokens"]["refresh_token"], "secret")


class TestFingerprint(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.args = ["--home", str(self.root / "store"), "--auth", str(self.root / "auth.json"),
                     "--quota", str(self.root / "quota"), "--usage-url", "https://unused.invalid"]
        self.config = parse(self.args + ["serve", "--port", "0", "--token", ""])
        self.store = Store(self.config)
        self.run_cmd = self.store.run
        self.a = dict(tokens=dict(account_id="a", access_token="first", refresh_token="secret"))
        self.b = dict(tokens=dict(account_id="b", access_token="second", refresh_token="private"))
        atomic(self.config.auth, self.a)
        self.run_cmd("save", name="a")
        atomic(self.store.directory / "b.json", self.b)
        self.fetch = self.enterContext(patch.object(quota, "fetch_live", return_value=usage()))
        self.execute = self.enterContext(patch.object(fp, "execute", return_value=sample()))
        self.run_cmd("settings", warmup_enabled=False, refresh_minutes=0)

    def test_defaults_force_and_quota(self):
        status = self.run_cmd("status")
        self.assertEqual({k: status[k] for k in fp.DEFAULTS}, fp.DEFAULTS)
        self.assertIsNone(status["next_fingerprint_at"])
        self.assertFalse(status["active"]["fingerprint_enabled"])
        self.assertEqual(self.run_cmd("fingerprint"), [])
        self.run_cmd("edit", name="a", fingerprint_enabled=True)
        self.fetch.return_value = usage(five=0)
        self.assertEqual(self.run_cmd("fingerprint")[0]["reason"], "quota_exhausted")
        self.run_cmd("edit", name="a", enabled=False)
        self.assertEqual(self.run_cmd("fingerprint", name="a")[0]["status"], "skipped")
        self.execute.assert_not_called()
        self.assertEqual(self.run_cmd("fingerprint", name="a", force=True)[0]["status"], "ok")
        self.assertEqual(read(self.config.auth), self.a)

    def test_active_switch_and_persistence(self):
        self.execute.return_value = sample("other")
        result, = self.run_cmd("fingerprint", name="a")
        self.assertEqual(result["switch"]["active"], "b")
        self.assertEqual(read(self.config.auth), self.b)
        a, b = Store(self.config).run("list")
        self.assertTrue(b["active"])
        self.assertFalse(a["enabled"])
        self.assertEqual(a["last_fingerprint_status"], "degraded")
        self.assertEqual(a["last_fingerprint_model"], "other")
        self.assertAlmostEqual(a["last_fingerprint_confidence"], 99.1)
        self.assertEqual(a["last_fingerprint_reason"], "model_mismatch")
        self.assertTrue(a["last_fingerprint_at"])

    def test_no_usable_backup(self):
        self.fetch.side_effect = [usage(), usage(seven=0)]
        self.execute.return_value = sample("other")
        result, = self.run_cmd("fingerprint", name="a")
        self.assertEqual(result["switch"]["action"], "stay")
        self.assertFalse(self.run_cmd("status")["active"]["enabled"])
        self.assertEqual(read(self.config.auth), self.a)

    def test_disable_off(self):
        self.run_cmd("settings", fingerprint_auto_disable=False)
        self.execute.return_value = sample("other")
        self.assertEqual(self.run_cmd("fingerprint", name="a")[0]["status"], "degraded")
        self.assertTrue(self.run_cmd("status")["active"]["enabled"])
        self.assertEqual(read(self.config.auth), self.a)

    def test_recheck_active_and_prevent_overlap(self):
        def executor(*args):
            other = Store(self.config)
            self.assertEqual(other.run("fingerprint", name="a")[0]["reason"], "in_progress")
            atomic(self.config.auth, self.b)
            return sample("other")

        result, = self.run_cmd("fingerprint", name="a", executor=executor)
        self.assertNotIn("switch", result)
        self.assertEqual(read(self.config.auth), self.b)
        self.assertFalse(self.run_cmd("list")[0]["enabled"])

    def test_history_keeps_three_completed_checks(self):
        self.run_cmd("settings", fingerprint_auto_disable=False)
        for i in range(4):
            with patch("time.time", return_value=10000+i):
                self.run_cmd("fingerprint", name="a", model=f"target-{i}", force=True)
        history = read(self.store.state_path)["profiles"]["a"]["fingerprint_history"]
        self.assertEqual([r["at"] for r in history], [10003, 10002, 10001])
        self.assertEqual([r["target_model"] for r in history], ["target-3", "target-2", "target-1"])
        self.assertEqual(self.execute.call_count, 8)
        for record in history:
            self.assertEqual(record["status"], "degraded")
            self.assertEqual(record["reason"], "model_mismatch")
            self.assertEqual([c["rank"] for c in record["candidates"]], [1, 2, 3])
            self.assertEqual([c["model"] for c in record["candidates"]], [MODEL, "second", "third"])
            self.assertEqual(record["candidates"][1]["score"], 2.1)
            self.assertAlmostEqual(record["candidates"][1]["confidence"], .3)
        self.execute.side_effect = OSError("private")
        self.run_cmd("fingerprint", name="a", force=True)
        latest = self.run_cmd("status")["active"]["fingerprint_history"][0]
        self.assertEqual(latest["candidates"], [])
        self.assertEqual(latest["status"], "failed")

    def test_schedule(self):
        self.run_cmd("edit", name="a", fingerprint_enabled=True)
        done = threading.Event()
        self.execute.side_effect = lambda *_: done.set() or sample()
        now = time.time()
        with patch("time.time", return_value=now):
            self.run_cmd("settings", fingerprint_enabled=True, fingerprint_interval_minutes=30)
            self.assertFalse(fp.claim(self.config.home))
            with Server(self.config) as server, patch("time.time", return_value=now+1800):
                server.wake_fingerprint()
                self.assertTrue(done.wait(3))
                self.assertFalse(fp.claim(self.config.home))
        self.execute.assert_called_once()
        self.assertEqual(self.run_cmd("status")["active"]["last_fingerprint_status"], "ok")
        self.assertIsNone(self.run_cmd("settings", fingerprint_interval_minutes=0)["next_fingerprint_at"])

    def test_async_http_tasks(self):
        self.run_cmd("edit", name="a", fingerprint_enabled=True)
        self.run_cmd("edit", name="b", warmup_enabled=False)
        port = self.enterContext(running(Server(self.config)))
        release = threading.Event()
        started = {kind: threading.Event() for kind in ("warmup", "fingerprint")}

        def block(kind):
            started[kind].set()
            if not release.wait(5):
                raise OSError("timeout")
            return sample()

        def request(path, body=None):
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                conn.request("GET" if body is None else "POST", path, json.dumps(body),
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())["data"]

        warm = self.enterContext(patch("codex_switcher.warmup.execute", side_effect=lambda _: block("warmup")))
        self.execute.side_effect = lambda *_: block("fingerprint")
        try:
            for kind, event in started.items():
                reply = request("/" + kind, {})
                self.assertEqual(reply, {"started": True, "async": True, "targets": ["a"], "already_running": []})
                self.assertTrue(event.wait(2))
                duplicate = request("/" + kind, {"name": "a", "force": True})
                self.assertFalse(duplicate["started"])
                self.assertEqual(duplicate["already_running"], ["a"])
                self.assertEqual(duplicate["targets"], [])
            status = request("/status")
            profiles = request("/profiles")
            for kind in started:
                for profile in (status["active"], status["profiles"][0], profiles[0]):
                    self.assertTrue(profile[kind + "_running"])
                self.assertFalse(profiles[1][kind + "_running"])
        finally:
            release.set()
        deadline = time.monotonic() + 3
        while any(request("/status")["active"][k + "_running"] for k in started):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        meta = read(self.store.state_path)["profiles"]["a"]
        self.assertEqual(meta["last_warmup_status"], "success")
        self.assertEqual(meta["last_fingerprint_status"], "ok")
        self.assertEqual(len(meta["fingerprint_history"]), 1)
        warm.assert_called_once()
        self.execute.assert_called_once()
        self.assertEqual(read(self.config.auth), self.a)

    def test_batch_reservations(self):
        # The first account finishes while the second is executing.
        entered, release = threading.Event(), threading.Event()

        def execute(doc, *_):
            if doc == self.b:
                entered.set()
                release.wait(5)
            return sample()

        for name in ("a", "b"):
            self.run_cmd("edit", name=name, fingerprint_enabled=True)
        try:
            job = self.run_cmd("fingerprint", background=True, executor=execute)
            self.assertEqual(job["targets"], ["a", "b"])
            self.assertTrue(entered.wait(2))
            a, b = Store(self.config).run("list")
            self.assertFalse(a["fingerprint_running"])
            self.assertTrue(b["fingerprint_running"])
            self.assertEqual(a["last_fingerprint_status"], "ok")
            self.assertEqual(Store(self.config).run("fingerprint", name="b")[0]["reason"], "in_progress")
        finally:
            release.set()
        deadline = time.monotonic() + 3
        while Store(self.config).run("list")[1]["fingerprint_running"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)

    def test_http(self):
        port = self.enterContext(running(Server(self.config)))

        def request(path, body=None, code=200):
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                conn.request("GET" if body is None else "POST", path, json.dumps(body),
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, code)
                return json.loads(response.read())

        for value in (-1, 29, True, "60", 30.5):
            request("/settings", {"fingerprint_interval_minutes": value}, 400)
        for key, value in (("model", ""), ("effort", "wrong"), ("name", "missing"),
                           ("force", 1), ("scheduled", True), ("sync", 1), ("model", [])):
            request("/fingerprint", {key: value}, 400)
        request("/profiles/a/update", {"fingerprint_enabled": 1}, 400)
        request("/settings", {"fingerprint_auto_disable": 1}, 400)
        request("/settings", dict(fingerprint_enabled=True, fingerprint_model="custom",
                                  fingerprint_effort="low", fingerprint_auto_disable=False))
        request("/profiles/a/update", {"fingerprint_enabled": True})
        request("/fingerprint", dict(sync=True, name="a", model=MODEL, effort="high", force=True))
        self.execute.assert_called_once_with(self.a, MODEL, "high")
        profiles = request("/profiles")
        self.assertTrue(profiles["next_fingerprint_at"])
        self.assertEqual(profiles["data"][0]["last_fingerprint_status"], "ok")
        status = request("/status")["data"]
        self.assertEqual(status["fingerprint_model"], "custom")
        history = profiles["data"][0]["fingerprint_history"]
        self.assertEqual(history, status["profiles"][0]["fingerprint_history"])
        self.assertEqual(history, status["active"]["fingerprint_history"])
        self.assertEqual(len(history[0]["candidates"]), 3)
        self.assertEqual(history[0]["target_model"], MODEL)

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.args + ["fingerprint", "a", "--force", "--model", MODEL,
                                               "--effort", "high"]), 0)
            for bad in (["--for"], ["a", "b"], ["--force=true"]):
                with self.assertRaises(SystemExit):
                    parse(["fingerprint", *bad])
            for bad in (["../bad"], ["--model", " "], ["--effort", "invalid"]):
                with self.assertRaises(Error):
                    parse(["fingerprint", *bad])
        self.execute.assert_called_once_with(self.a, MODEL, "high")
        self.assertEqual(json.loads(out.getvalue())[0]["status"], "ok")
