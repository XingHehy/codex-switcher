import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_switcher.__main__ import main, parse
from codex_switcher.api import Server
from codex_switcher.storage import key, read, atomic
from codex_switcher.login import binary, prompt
from tests.test_switcher import running


MOCK = '''
import os, sys, json, time
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
assert home == Path.cwd()
assert home.stat().st_mode & 0o777 == 0o700
assert 'cli_auth_credentials_store = "file"' in (home / "config.toml").read_text()
assert not os.environ.get("OPENAI_API_KEY")
assert sys.argv[1] == "login"
Path(os.environ["MARKER"]).write_text(str(home))
print("SECRET-child-output", file=sys.stderr)
if "--device-auth" in sys.argv:
    print("https://auth.openai.com/codex/device")
    print("ABC1-2345", flush=True)
else:
    print("https://auth.openai.com/oauth/authorize?state=demo", flush=True)
mode = os.environ["MODE"]
if mode == "slow":
    time.sleep(20)
if mode == "fail":
    sys.exit(1)
doc = dict(auth_mode="chatgpt", tokens=dict(account_id="sample", id_token="SECRET-id",
           access_token="SECRET-access", refresh_token="SECRET-refresh"))
(home/"auth.json").write_text(json.dumps(doc if mode != "bad" else {}))
time.sleep(0.25)
'''


class LoginTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.exe = self.root / "codex"
        self.exe.write_text("#!" + sys.executable + "\n" + MOCK)
        self.exe.chmod(0o700)
        self.home = self.root / "data"
        self.marker = self.root / "marker"
        self.auth = self.root / "main.json"
        # Even reading this through Store would fail the login.
        self.auth.write_text("SECRET-unparseable")
        self.stat = self.auth.stat()
        self.args = ["--home", str(self.home), "--auth", str(self.auth),
                     "--quota", str(self.root / "quota.json")]
        self.enterContext(patch.dict(os.environ, dict(CODEX_BIN=str(self.exe), HOME=str(self.root),
                          OPENAI_API_KEY="SECRET-key", MARKER=str(self.marker), MODE="ok")))

    def assert_clean(self):
        tmp = Path(self.marker.read_text())
        self.assertEqual(tmp.parent, self.home)
        self.assertFalse(tmp.exists())
        self.assertEqual(self.auth.stat().st_ino, self.stat.st_ino)
        self.assertEqual(self.auth.stat().st_mtime_ns, self.stat.st_mtime_ns)
        self.assertEqual(self.auth.read_text(), "SECRET-unparseable")

    def cli(self, *args, code=0):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            self.assertEqual(main(self.args + ["login", "work", *args]), code)
        self.assertNotIn("SECRET", buf.getvalue())
        self.assert_clean()
        return buf.getvalue()

    def test_discovery_and_prompt_filter(self):
        with patch.dict(os.environ, CODEX_BIN="", PATH=str(self.root)):
            self.assertEqual(binary(), str(self.exe))
            fallback = self.root / ".npm-global/bin/codex"
            fallback.parent.mkdir(parents=True)
            self.exe.rename(fallback)
            self.assertEqual(binary(), str(fallback))
        self.assertEqual(prompt("https://auth.openai.com/oauth/authorize?access_token=SECRET", False), {})
        self.assertEqual(prompt("https://auth.openai.com.example/oauth/authorize", False), {})

    def test_archive_browser(self):
        output = self.cli("--note", "团队", "--priority", "8")
        self.assertIn("https://auth.openai.com/oauth/authorize", output)
        profile = self.home / "profiles/work.json"
        self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
        self.assertEqual(read(profile)["tokens"]["account_id"], "sample")
        meta = read(self.home / "state.json")["profiles"]["work"]
        self.assertEqual((meta["note"], meta["priority"]), ("团队", 8))

    def test_failure_timeout_and_invalid_credentials(self):
        for mode in ("fail", "bad", "slow"):
            with self.subTest(mode=mode), patch.dict(os.environ, MODE=mode):
                result = self.cli("--timeout", "1", code=1)
                self.assertIn("timeout" if mode == "slow" else "failed", result)
                self.assertFalse(list((self.home / "profiles").glob("*.json")))

    def test_api_cancel_then_success(self):
        config = parse(self.args + ["serve", "--port", "0", "--token", "test-only"])
        port = self.enterContext(running(Server(config)))

        def api(route, data=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
            conn.request("GET" if data is None else "POST", "/login/" + route,
                         None if data is None else json.dumps(data),
                         {"Authorization": "Bearer test-only", "Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read()
            conn.close()
            self.assertNotIn(b"SECRET", body)
            self.assertEqual(response.status, 200)
            return json.loads(body)["data"]

        for mode in ("slow", "ok"):
            os.environ["MODE"] = mode
            job = api("start", dict(device_auth=True))
            jid = job["job_id"]
            for _ in range(80):
                job = api("status/" + jid)
                if job.get("device_code") or job["status"] != "running":
                    break
                time.sleep(0.03)
            self.assertEqual(job["device_code"], "ABC1-2345")
            self.assertEqual(job["url"], "https://auth.openai.com/codex/device")
            if mode == "slow":
                self.assertEqual(api("cancel/" + jid, {})["status"], "cancelled")
                self.assertFalse(list((self.home / "profiles").glob("*.json")))
            else:
                for _ in range(80):
                    job = api("status/" + jid)
                    if job["status"] != "running":
                        break
                    time.sleep(0.03)
                self.assertEqual(job["status"], "success")
                self.assertEqual(job["name"], "unknown-" + key("sample")[:6])
                self.assertTrue((self.home / "profiles" / (job["name"] + ".json")).exists())
            self.assertNotIn("device_code", api("status/" + jid))
            self.assert_clean()

    def test_repeat_without_alias(self):
        self.cli("--priority", "2", "--note", "keep")
        path = self.home / "profiles/work.json"
        doc = read(path)
        doc["tokens"]["access_token"] = "SECRET-outdated"
        atomic(path, doc)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(main(self.args + ["login"]), 0)
        self.assertNotIn("SECRET", buf.getvalue())
        self.assertEqual(json.loads(buf.getvalue().splitlines()[-1])["name"], "work")
        self.assertEqual(read(path)["tokens"]["access_token"], "SECRET-access")
        profiles = read(self.home / "state.json")["profiles"]
        self.assertEqual(list(profiles), ["work"])
        self.assertEqual((profiles["work"]["note"], profiles["work"]["priority"]), ("keep", 2))
        self.assert_clean()
