from contextlib import closing
import atexit
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


APP = Path(__file__).with_name("acceptance.py")
def example_repo():
    """Sample repository from ADBL_FIXTURE_REPO, or a fresh one built from example/."""
    if os.environ.get("ADBL_FIXTURE_REPO"):
        return Path(os.environ["ADBL_FIXTURE_REPO"]).resolve()
    sys.path.insert(0, str(APP.parent.parent / "example"))
    import make_example
    folder = Path(tempfile.mkdtemp(prefix="ad-build-log example "))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    return make_example.build(folder / "repo").resolve()


SOURCE = example_repo()


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ad build log ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "sample clone"
        self.db = self.root / "acceptance.sqlite"
        self.config = self.root / "checks.json"
        self.git("-c", f"safe.directory={SOURCE.as_posix()}", "clone", "--no-local", "--",
                 str(SOURCE), str(self.repo), cwd=self.root)
        self.git("switch", "main")
        self.configure(["{python}", "-B", "-m", "unittest", "-v"])
        brief = self.root / "brief.json"
        brief.write_text(json.dumps({
            "id": "T1", "goal": "Show 0 %", "repo": str(self.repo),
            "base": "main", "config": str(self.config), "check": "progress",
            "criteria": [
                {"id": "C1", "label": "Zero", "test": "test_zero_is_not_missing"},
                {"id": "C2", "label": "No data", "test":
                 "tests.test_progress.ProgressLabelTests.test_missing_value", "must_fail_on_base": False},
            ],
            "proposals": [{"title": "Limit the fraction", "source": "progress.py · 125%"}],
        }), encoding="utf-8")
        self.cli("create", str(brief))

    def configure(self, argv, timeout=15, version="1"):
        self.config.write_text(json.dumps({
            "checks": {"progress": {"version": version, "argv": argv, "cwd": ".", "timeout": timeout}}
        }), encoding="utf-8")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True,
                              capture_output=True, encoding="utf-8").stdout

    def command(self, *args):
        return [sys.executable, "-B", str(APP), "--db", str(self.db), *args]

    def cli(self, *args, code=0):
        result = subprocess.run(self.command(*args), capture_output=True, encoding="utf-8", timeout=90)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout or result.stderr

    def status(self, *states):
        status = json.loads(self.cli("status", "T1"))
        self.assertEqual([row["state"] for row in status["criteria"]], list(states))
        return status

    def close_task(self, code=0):
        return self.cli("close", "T1", "--who", "Owner", "--basis", "Reviewed the diff", code=code)

    def test_real_main_fix_freshness_and_handoff(self):
        self.cli("check", "T1", code=1)
        status = self.status("failed", "confirmed")
        self.assertEqual(status["criteria"][0]["evidence"]["details"], {
            "test": "test_zero_is_not_missing", "status": "FAIL",
            "location": "tests/test_progress.py:23", "actual": "'no data'", "expected": "'0%'",
        })
        self.assertIn("C1: failed", self.close_task(code=2))
        self.git("switch", "fix")
        self.cli("check", "T1")
        self.assertEqual(self.close_task(), self.close_task())
        status = self.status("confirmed", "confirmed")
        self.assertTrue(status["closed"])
        self.assertEqual(len(status["attempts"]), 2)
        self.assertEqual(status["decisions"][0]["who"], "Owner")
        self.assertEqual(status["decisions"][0]["fingerprint"], status["fingerprint"])
        cache = self.repo / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "ignored.txt").write_text("ignored", encoding="utf-8")
        self.assertTrue(self.status("confirmed", "confirmed")["closed"])
        new = self.repo / "new file ü.txt"
        new.write_text("visible", encoding="utf-8")
        self.status("stale", "stale")
        self.close_task(code=2)
        new.unlink()
        self.status("confirmed", "confirmed")
        with (self.repo / "progress.py").open("a", encoding="utf-8") as edited:
            edited.write("\n# manual edit\n")
        self.assertFalse(self.status("stale", "stale")["closed"])
        self.close_task(code=2)
        summary = self.cli("summary", "T1")
        for snippet in ("progress.py", "changed after the check", "unittest", "125%", "stderr"):
            self.assertIn(snippet, summary)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("SELECT body FROM summaries").fetchone()[0], summary)

    def test_same_size_and_mtime_change_stales_evidence(self):
        self.git("switch", "fix")
        self.cli("check", "T1")
        self.close_task()
        original = self.status("confirmed", "confirmed")
        self.assertTrue(original["closed"])

        path = self.repo / "progress.py"
        before = path.stat()
        source = path.read_bytes()
        modified = source.replace(b"no data", b"no info", 1)
        self.assertNotEqual(modified, source)
        path.write_bytes(modified)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns),
                         (before.st_size, before.st_mtime_ns))

        report = self.status("stale", "stale")
        self.assertFalse(report["closed"])
        self.assertNotEqual(report["fingerprint"], original["fingerprint"])
        self.assertIn("modified progress.py", report["criteria"][0]["reason"])
        self.close_task(code=2)

    def test_conftest_and_pytest_settings_need_review(self):
        self.git("switch", "fix")
        for name in ("conftest.py", "tests/sub/conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"):
            with self.subTest(name=name):
                path = self.repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# can skip or filter tests\n", encoding="utf-8")
                self.cli("check", "T1")
                status = self.status("protected", "protected")
                self.assertIn(name, status["criteria"][0]["protected_files"])
                path.unlink()
                if name == "tests/sub/conftest.py":
                    path.parent.rmdir()
                self.status("stale", "stale")

    def test_card_from_an_older_version_gets_the_default_protection(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM protections WHERE task='T1'")
            db.execute("INSERT INTO protections VALUES ('T1','tests/**')")
        self.git("switch", "fix")
        (self.repo / "conftest.py").write_text("# skip everything\n", encoding="utf-8")
        self.cli("check", "T1")
        self.status("protected", "protected")
        self.close_task(code=2)

    def test_conftest_ignored_by_git_still_needs_review(self):
        self.git("switch", "fix")
        cache = self.repo / "tests" / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "test_progress.cpython-314.pyc").write_bytes(b"cache")
        self.cli("check", "T1")
        self.status("confirmed", "confirmed")
        with (self.repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("conftest.py\n")
        (self.repo / "conftest.py").write_text("# skip everything\n", encoding="utf-8")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.cli("check", "T1")
        status = self.status("protected", "protected")
        self.assertEqual(status["criteria"][0]["protected_files"], ["conftest.py"])
        self.close_task(code=2)
        self.cli("close", "T1", "--who", "Owner", "--basis", "Read conftest.py", "--manual", "C1", "--manual", "C2")
        self.assertTrue(json.loads(self.cli("status", "T1"))["closed"])
        (self.repo / "conftest.py").write_text("# skip everything, changed after the decision\n", encoding="utf-8")
        self.assertEqual(self.git("status", "--porcelain"), "")
        status = self.status("stale", "stale")
        self.assertFalse(status["closed"])
        self.assertIn("conftest.py", status["criteria"][0]["reason"])
        self.close_task(code=2)

    def test_change_while_running(self):
        marker = self.root / "started"
        self.configure(["{python}", "-c",
                        "from pathlib import Path; import sys,time; "
                        "Path(sys.argv[1]).touch(); time.sleep(1.5)",
                        str(marker)])
        with subprocess.Popen(self.command("check", "T1"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8") as process:
            cutoff = time.monotonic() + 8
            while not marker.exists() and time.monotonic() < cutoff and process.poll() is None:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            with closing(sqlite3.connect(self.db)) as db:
                self.assertEqual(db.execute("SELECT status FROM attempts").fetchone()[0], "running")
            (self.repo / "new.txt").write_text("changed", encoding="utf-8")
            out, err = process.communicate(timeout=12)
        self.assertEqual(process.returncode, 2, err)
        self.assertEqual(json.loads(out)["status"], "changed")
        self.assertIn("during the run", out)
        self.status("unchecked", "unchecked")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 0)

    def test_literal_arguments_and_timeout(self):
        literal = "ünïcödé & echo SURPRISE | type"
        self.configure(["{python}", "-c", "import sys; print(sys.argv[1])", literal])
        attempt = json.loads(self.cli("check", "T1", code=1))
        self.assertEqual(Path(attempt["stdout"]).read_text(encoding="utf-8").strip(), literal)
        self.assertEqual(Path(attempt["stderr"]).read_text(encoding="utf-8"), "")
        self.assertEqual(attempt["exit_code"], 0)
        self.configure(["{python}", "-c", "import time; time.sleep(10)"], timeout=0.25)
        timed_out = json.loads(self.cli("check", "T1", code=2))
        self.assertEqual(timed_out["status"], "timeout")
        self.assertIsNone(timed_out["exit_code"])
        self.status("unchecked", "unchecked")

    def test_version_change_invalidates_whole_suite(self):
        self.git("switch", "fix")
        brief = self.root / "suite.json"
        brief.write_text(json.dumps({
            "id": "T2", "goal": "Whole suite", "repo": str(self.repo),
            "base": "main", "config": str(self.config), "check": "progress",
            "criteria": [{"id": "C1", "label": "All tests"}],
        }), encoding="utf-8")
        self.cli("create", str(brief))
        self.cli("check", "T2")
        self.assertEqual(json.loads(self.cli("status", "T2"))["criteria"][0]["state"], "confirmed")
        self.configure(["{python}", "-B", "-m", "unittest", "-v"], version="2")
        self.assertEqual(json.loads(self.cli("status", "T2"))["criteria"][0]["state"], "stale")


if __name__ == "__main__":
    unittest.main()
