from contextlib import closing
import ctypes
from ctypes import wintypes as w
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlencode

from server import Panel
import test_acceptance


def load_tests(loader, tests, _pattern):
    tests.addTests(loader.loadTestsFromModule(test_acceptance))
    return tests


class PanelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ad build log ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "sample clone"
        source = test_acceptance.SOURCE
        self.git("-c", f"safe.directory={source.as_posix()}", "clone", "--no-local", "--",
                 str(source), str(self.repo), cwd=self.root)
        self.git("switch", "main")
        self.config = self.root / "checks.json"
        self.db = self.root / "acceptance.sqlite"
        self.configure(["{python}", "-B", "-m", "unittest", "-v"])
        self.server = Panel(0, self.db, self.config)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.brief = {
            "id": "T-1", "goal": "Show 0%", "repo": str(self.repo),
            "base": "main", "check": "progress", "criteria": [
                {"id": "C1", "label": "Zero", "test": "test_zero_is_not_missing"},
                {"id": "C2", "label": "All tests"},
            ],
        }
        self.token = self.get("/api/session")["token"]
        self.post("/api/tasks", {"brief": self.brief})

    def test_mcp_setup(self):
        import tomllib
        route = "/api/mcp-setup"
        data = dict(action="preview", agent="codex", role="executor")
        self.post(route, data, headers={}, code=403)
        self.post(route, dict(data, role="owner"), code=400)
        self.post(route, dict(data, agent="other"), code=400)
        self.post(route, dict(data, db="other.sqlite"), code=400)
        self.assertIn("mcp-open", self.get("/"))
        self.assertEqual(self.post(route, {"action":"connections"}), [])
        for client in ("codex", "claude-code", "gemini", "cursor"):
            result = self.post(route, dict(data, agent=client))
            snippet = result["snippet"]
            if client == "codex":
                settings = tomllib.loads(snippet)["mcp_servers"]["build-log"]
            else:
                settings = json.loads(snippet)["mcpServers"]["build-log"]
            self.assertIn(str(self.db.resolve()), settings["args"])
            self.assertIn("-P", settings["args"])
            self.assertIn("executor", settings["args"])

    def test_external_link_opens_only_the_static_home_page(self):
        navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                      "Sec-Fetch-Dest": "document", "Referer": "https://example.org/"}
        for site in ("cross-site", "same-site"):
            with self.subTest(site=site):
                headers = {**navigation, "Sec-Fetch-Site": site}
                page = self.request("GET", "/", headers=headers)
                self.assertEqual(page, Path(__file__).with_name("index.html").read_bytes().decode("utf-8"))
                self.assertNotIn(self.token, page)
                self.assertNotIn(self.brief["goal"], page)
        for path in ("/api/session", "/api/task?task=T-1", "/api/events", "/app.js"):
            self.request("GET", path, headers=navigation, code=403)
        for change in ({"Host": "foreign.invalid"}, {"Origin": "https://example.org"},
                       {"Sec-Fetch-Dest": "iframe"}, {"Sec-Fetch-Mode": "cors"}):
            self.request("GET", "/", headers={**navigation, **change}, code=403)
        self.request("GET", "/", headers={"Sec-Fetch-Site": "cross-site"}, code=403)
        headers = {**navigation, "Origin": self.server.origin, "X-CSRF-Token": self.token,
                   "Content-Type": "application/json"}
        for route in ("/", "/api/check"):
            self.post(route, {"task": "T-1"}, headers=headers, code=403)
        self.assertEqual(self.status()["attempts"], [])

    def test_localhost_origin(self):
        host = f"localhost:{self.server.server_port}"
        origin = "http://" + host
        self.assertIn("AD Build Log", self.request("GET","/",headers={"Host":host}))
        headers = {"Host":host, "Origin":origin, "X-CSRF-Token":self.token, "Content-Type":"application/json"}
        route = "/api/mcp-setup"
        data = {"action":"connections"}
        self.assertEqual(self.post(route,data,headers=headers),[])
        for change in ({"Host":self.server.host}, {"Origin":self.server.origin},
                       {"Host":host+".example"}, {"Origin":"null"}, {"X-CSRF-Token":""},
                       {"Sec-Fetch-Site":"cross-site"}, {"Host":"localhost:1"}):
            self.post(route,data,headers={**headers,**change},code=403)

    def test_investigation_route(self):
        self.assertIn("investigate", self.get("/"))
        self.assertIn("invest-feedback", self.get("/investigation.js"))
        route = "/api/investigate"
        data = {"task": "T-1", "action": "import", "payload": {"source": "ChatGPT", "message": "Try zero"}}
        self.post(route, data, headers={}, code=403)
        saved = self.post(route, data)
        self.assertEqual(saved["findings"][-1]["message"], "Try zero")
        self.assertEqual(saved["observations"], self.post(route, data)["observations"])
        self.post("/api/check", {"task": "T-1", "attempt": 99}, code=400)
        self.post(route, {"task": "T-1", "action": "replay", "trusted": True}, code=400)
        self.post(route, {"task": "T-1", "action": "snapshot", "expected": "other"}, code=400)

    def configure(self, argv, timeout=15):
        self.config.write_text(json.dumps({"checks": {"progress": {
            "version": "1", "argv": argv, "cwd": ".", "timeout": timeout,
        }}}), encoding="utf-8")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True, capture_output=True)

    def request(self, method, path, data=None, headers=None, code=200):
        base = {"Origin": self.server.origin, "X-CSRF-Token": self.token,
                "Content-Type": "application/json"} if data is not None else {}
        if headers is not None:
            base = headers
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=12)
        with closing(client):
            client.request(method, path, None if data is None else json.dumps(data), base)
            response = client.getresponse()
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, code, body)
            return json.loads(body) if response.headers.get_content_type() == "application/json" else body

    def get(self, route, **query):
        return self.request("GET", route + ("?" + urlencode(query) if query else ""))

    def post(self, route, data, **options):
        return self.request("POST", route, data, **options)

    def status(self):
        return self.get("/api/task", task="T-1")

    def start(self):
        return self.post("/api/check", {"task": "T-1"})["attempt"]

    def wait_attempt(self, attempt, predicate=lambda output: output["status"] != "running"):
        # One attempt may include the current check, a base inventory and a base comparison.
        cutoff = time.monotonic() + 90
        while time.monotonic() < cutoff:
            response = self.get("/api/attempt", task="T-1", attempt=attempt)
            if predicate(response):
                return response
            time.sleep(0.12)
        self.fail(f"Attempt {attempt}: {response}")

    def close_task(self, report, manual=None, code=200):
        return self.post("/api/close", {
            "task": "T-1", "fingerprint": report["fingerprint"],
            "who": "Owner", "basis": "Reviewed the changes",
            "manual": manual or [],
        }, code=code)

    def test_server_close_waits_for_the_check_to_release_sqlite(self):
        self.configure(["{python}", "-c", "import time; time.sleep(1.5)"])
        attempt = self.start()
        self.server.shutdown()
        self.server.server_close()
        with closing(sqlite3.connect(self.db)) as db:
            state = db.execute("SELECT status,finished FROM attempts WHERE id=?", (attempt,)).fetchone()
        self.assertEqual(state[0], "completed")
        self.assertIsNotNone(state[1])
        self.assertEqual(self.server.check_workers, set())

    def test_tracked_file_does_not_rescan_the_whole_card(self):
        from unittest.mock import patch
        with patch("server.Acceptance.status", side_effect=AssertionError("unexpected full scan")):
            result = self.get("/api/file", task="T-1", file="progress.py")
        self.assertIn("progress_label", result["content"])

    def test_real_git_review_protection_and_saved_handoff(self):
        self.wait_attempt(self.start())
        report = self.status()
        self.assertEqual([row["state"] for row in report["criteria"]], ["failed", "failed"])
        self.assertEqual(report["criteria"][0]["evidence"]["details"]["location"], "tests/test_progress.py:23")
        self.close_task(report, code=400)
        self.git("switch", "fix")
        testfile = self.repo / "tests/test_progress.py"
        testfile.write_text(testfile.read_text(encoding="utf-8").replace(
            '        self.assertEqual(progress_label(0.0), "0%")',
            '        # Reviewed test edit\n        self.assertEqual(progress_label(0.0), "0%")',
        ), encoding="utf-8")
        self.git("update-index", "--assume-unchanged", "tests/test_progress.py")
        self.wait_attempt(self.start())
        report = self.status()
        self.assertEqual([row["state"] for row in report["criteria"]], ["protected", "protected"])
        self.assertIn("tests/test_progress.py", report["criteria"][0]["protected_files"])
        self.assertIn("+        # Reviewed test edit", self.get(
            "/api/file", task="T-1", file="tests/test_progress.py")["diff"])
        self.close_task(report, code=400)
        self.close_task(report, ["C1", "C2"])
        self.assertEqual(self.status()["decisions"][-1]["manual"], ["C1", "C2"])
        self.git("update-index", "--no-assume-unchanged", "tests/test_progress.py")
        self.git("restore", "--", "tests/test_progress.py")
        self.git("switch", "fix")
        self.wait_attempt(self.start())
        report = self.status()
        self.assertEqual([row["state"] for row in report["criteria"]], ["confirmed", "confirmed"])
        self.close_task(report)
        new = self.repo / "new file ü.txt"
        new.write_text("change", encoding="utf-8")
        report = self.status()
        self.assertEqual([row["state"] for row in report["criteria"]], ["stale", "stale"])
        self.assertIn(new.name, report["files"])
        self.assertIn("+change", self.get("/api/file", task="T-1", file=new.name)["diff"])
        self.close_task(report, code=400)
        preview = self.get("/api/summary", task="T-1")
        for text in ("new file ü.txt", "changed after the check", "unittest"):
            self.assertIn(text, preview["body"])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM summaries").fetchone()[0], 0)
        saved = preview["body"] + "\nManual note"
        self.post("/api/summary", {"task": "T-1", "fingerprint": preview["fingerprint"], "body": saved})
        self.assertEqual(self.status()["summaries"][0]["body"], saved)

    def test_early_rejection_drains_the_body_or_closes_the_connection(self):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        with closing(client):
            client.request("POST", "/api/tasks", b"x" * 200_000,
                           {"Origin": "https://foreign.invalid", "Content-Type": "application/json"})
            response = client.getresponse()
            self.assertEqual(response.status, 403)
            self.assertIn("origin", json.loads(response.read())["error"])
            client.request("GET", "/api/session")
            response = client.getresponse()
            self.assertEqual(json.loads(response.read())["token"], self.token)
            client.request("POST", "/api/tasks", headers={
                "Origin": self.server.origin, "X-CSRF-Token": self.token,
                "Content-Type": "application/json", "Content-Length": "2000000",
            })
            response = client.getresponse()
            self.assertEqual((response.status, response.getheader("Connection")), (400, "close"))
            self.assertIn("size", json.loads(response.read())["error"])
            self.assertIsNone(client.sock)
            self.assertEqual(self.get("/api/session")["token"], self.token)

    def test_loopback_guards_and_parallel_request(self):
        self.assertEqual(self.server.socket.getsockname()[0], "127.0.0.1")
        payload = {"task": "T-1"}
        self.post("/api/check", payload, headers={"Origin": self.server.origin}, code=403)
        self.post("/api/check", payload, headers={"Origin": "http://other.example",
                                                "X-CSRF-Token": self.token}, code=403)
        self.request("GET", "/api/session", headers={"Host": "example.com"}, code=403)
        self.assertEqual(self.status()["attempts"], [])
        literal = "<img src=x onerror=alert(1)>"
        self.configure(["{python}", "-c", f"import time; print({literal!r}); time.sleep(2.5)"])
        running = self.start()
        output = self.wait_attempt(running, lambda item: literal in item["stdout"])
        self.assertEqual(output["status"], "running")
        self.assertIn("already running", self.post("/api/check", payload, code=400)["error"])
        descriptor = self.wait_attempt(running)
        self.assertEqual(descriptor["stdout"].count(literal), 1)
        self.assertIn("textContent", self.get("/app.js"))

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_interrupted_reservation_requires_owner_release(self):
        core = Path(test_acceptance.__file__).parent
        command = [sys.executable, "-B", "-c",
                   "import sys; sys.path.insert(0, sys.argv[1]); "
                   "from acceptance import Acceptance; Acceptance(sys.argv[2]).prepare(sys.argv[3])",
                   str(core), str(self.db), "T-1"]
        subprocess.run(command, check=True, timeout=10)
        report = self.status()
        self.assertEqual(report["tree_blocker"]["status"], "interrupted")
        self.post("/api/check", {"task": "T-1"}, code=400)
        attempt = report["tree_blocker"]["id"]
        self.post("/api/resolve-stop", {"attempt": attempt, "who": "Owner",
                                      "basis": "Panel process ended"})
        self.assertEqual(self.status()["attempts"][0]["status"], "interrupted")
        self.assertEqual(self.status()["tree_reviews"][0]["who"], "Owner")
        self.wait_attempt(self.start())

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_timeout_stops_child_and_grandchild_only(self):
        script = self.root / "tree.py"
        script.write_text(
            "import os, subprocess, sys, time\n"
            "mode=sys.argv[1]\n"
            "print(f'{mode}={os.getpid()}', flush=True)\n"
            "if mode != 'grandchild':\n"
            "    next_mode = 'child' if mode == 'root' else 'grandchild'\n"
            "    subprocess.Popen([sys.executable, __file__, next_mode])\n"
            "time.sleep(30)\n", encoding="utf-8",
        )
        self.configure(["{python}", str(script), "root"], timeout=3.5)
        outside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"])
        try:
            attempt = self.start()
            finished = self.wait_attempt(attempt)
            self.assertEqual(finished["status"], "timeout", finished)
            self.assertIn("Whole tree stop confirmed", finished["reason"])
            descendants = dict(line.split("=") for line in finished["stdout"].splitlines())
            self.assertEqual(set(descendants), {"root", "child", "grandchild"})
            for pid in descendants.values():
                self.assert_exited(int(pid))
            self.assertIsNone(outside.poll())
        finally:
            if outside.poll() is None:
                outside.kill()
            outside.wait()

    def assert_exited(self, pid):
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        api.OpenProcess.restype = w.HANDLE
        api.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
        api.WaitForSingleObject.restype = w.DWORD
        api.CloseHandle.argtypes = (w.HANDLE,)
        handle = api.OpenProcess(0x00100000, False, pid)
        if not handle:
            self.assertEqual(ctypes.get_last_error(), 87)
            return
        try:
            self.assertEqual(api.WaitForSingleObject(handle, 1000), 0)
        finally:
            api.CloseHandle(handle)
