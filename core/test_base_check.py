from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from acceptance import Acceptance, BASE_DISABLED, BASE_PASSED
from example import make_example
from process_tree import process_alive


class BaseCheckTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="base check ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = make_example.build(self.root / "sample clone")
        self.config = self.root / "checks.json"
        self.db = self.root / "cards.sqlite"
        self.logs = self.root / "cards.sqlite.logs"
        self.app = Acceptance(self.db)
        self.addCleanup(self.app.db.close)
        self.git("switch", "fix")
        self.configure()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, encoding="utf-8").stdout

    def configure(self, argv=None, *, timeout=30, report=None):
        check = {"version": "1", "cwd": ".", "timeout": timeout,
                 "argv": argv or ["{python}", "-B", "-m", "unittest", "-v"]}
        if report:
            check["report"] = report
        self.config.write_text(json.dumps({"checks": {"progress": check}}), encoding="utf-8")

    def create(self, *criteria, task="T-1", base="main", protected=()):
        return self.app.create({"id": task, "goal": "Show 0%", "repo": str(self.repo),
                                "base": base, "config": str(self.config), "check": "progress",
                                "criteria": list(criteria), "protected": list(protected)}, self.root)

    def check(self, task="T-1"):
        number = self.app.run(task)
        report = self.app.status(task)
        attempt = report["attempts"][-1]
        self.assertEqual(attempt["status"], "completed", attempt)
        self.assertEqual(attempt["id"], number)
        self.assertEqual(attempt["before"], attempt["after"])
        self.assertEqual(list(self.logs.glob("*.base")), [])
        return attempt, report["criteria"]

    def test_unittest_passes_now_fails_at_base_and_reuses_base(self):
        self.create({"id": "C1", "label": "Fixed", "test": "test_zero_is_not_missing"},
                    {"id": "C2", "label": "All tests"})
        head = self.git("rev-parse", "HEAD")
        index = (self.repo / ".git/index").read_bytes()
        attempt, rows = self.check()
        first = attempt["id"]
        self.assertEqual([row["state"] for row in rows], ["confirmed", "confirmed"])
        details = rows[0]["evidence"]["details"]
        self.assertEqual((details["status"], details["base"]["status"], details["base"]["attempt"]),
                         ("ok", "FAIL", first))
        self.assertEqual((details["base"]["actual"], details["base"]["expected"]), ("'no data'", "'0%'"))
        self.assertEqual(details["base"]["message"], "AssertionError: 'no data' != '0%'")
        self.assertNotIn("base", rows[1]["evidence"]["details"])
        self.assertEqual((head, index), (self.git("rev-parse", "HEAD"), (self.repo / ".git/index").read_bytes()))
        # Cached evidence is immutable even if attempt artifacts are later removed.
        (self.logs / f"{first}.base.stderr.log").unlink()
        repeated, rows = self.check()
        self.assertFalse((self.logs / f"{repeated['id']}.base.stdout.log").exists())
        self.assertEqual(rows[0]["evidence"]["details"]["base"], details["base"])
        with (self.repo / "progress.py").open("a", encoding="utf-8") as file:
            file.write("\n# Working implementation edit\n")
        repeated, rows = self.check()
        self.assertFalse((self.logs / f"{repeated['id']}.base.stdout.log").exists())
        self.assertEqual(rows[0]["evidence"]["details"]["base"]["attempt"], first)
        with (self.repo / "tests/test_progress.py").open("a", encoding="utf-8") as file:
            file.write("\n# Working test edit\n")
        fresh, rows = self.check()
        self.assertTrue((self.logs / f"{fresh['id']}.base.stdout.log").is_file())
        self.assertEqual(rows[0]["evidence"]["details"]["base"]["attempt"], fresh["id"])
        self.assertEqual(rows[0]["state"], "protected")

    def test_weakened_and_new_empty_tests_and_opt_out(self):
        filename = self.repo / "tests/test_progress.py"
        filename.write_text(filename.read_text(encoding="utf-8").replace(
            'self.assertEqual(progress_label(0.0), "0%")',
            'self.assertIn(progress_label(0.0), ("0%", "no data"))'), encoding="utf-8")
        (self.repo / "tests/test_empty.py").write_text(
            "import unittest\nclass Empty(unittest.TestCase):\n    def test_empty(self):\n        pass\n",
            encoding="utf-8")
        self.create({"id": "C1", "label": "Weakened", "test": "test_zero_is_not_missing"},
                    {"id": "C2", "label": "Empty", "test": "test_empty"})
        _, rows = self.check()
        self.assertEqual([row["state"] for row in rows], ["failed", "failed"])
        for row in rows:
            self.assertEqual(row["reason"], BASE_PASSED)
            self.assertEqual(row["evidence"]["details"]["base"]["status"], "ok")
        self.create({"id": "C1", "label": "Evergreen", "test": "test_missing_value",
                     "must_fail_on_base": False}, task="T-2")
        attempt, rows = self.check("T-2")
        self.assertFalse((self.logs / f"{attempt['id']}.base.stdout.log").exists())
        self.assertEqual(rows[0]["evidence"]["details"]["base"]["reason"], BASE_DISABLED)
        self.assertIn(BASE_DISABLED, self.app.summary("T-2"))

    def test_timeout_and_unusable_unittest_run_need_review(self):
        self.create({"id": "C1", "label": "Fixed", "test": "test_zero_is_not_missing"})
        runner = ("import runpy, subprocess, sys, time; from progress import progress_label; "
                  "old=progress_label(0.0)!='0%'; ")
        timeout = runner + (
            "child=subprocess.Popen([sys.executable,'-B','-c','import time; time.sleep(30)']) if old else None; "
            "print(child.pid, flush=True) if old else None; "
            "time.sleep(30) if old else runpy.run_module('unittest',run_name='__main__')")
        no_footer = runner + "sys.exit(0) if old else runpy.run_module('unittest',run_name='__main__')"
        for command, expected in ((timeout, "Timed out"), (no_footer, "completed run")):
            with self.subTest(expected=expected):
                self.configure(["{python}", "-B", "-c", command, "-v"], timeout=12)
                attempt, rows = self.check()
                self.assertEqual(rows[0]["state"], "protected")
                self.assertIn(expected, rows[0]["reason"])
                self.assertEqual(rows[0]["evidence"]["details"]["base"]["status"], "unavailable")
                if command == timeout:
                    child = (self.logs / f"{attempt['id']}.base.stdout.log").read_text(encoding="utf-8")
                    self.assertFalse(process_alive(int(child.strip())))

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_real_pytest_base_document_and_weak_parameter_test(self):
        self.configure(["{python}", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "--junitxml={report}"], report="junit")
        self.create({"id": "C1", "label": "Fixed",
                     "test": "tests/progress_pytest_test.py::test_progress_label_cases"})
        attempt, rows = self.check()
        self.assertEqual(rows[0]["state"], "confirmed")
        base = rows[0]["evidence"]["details"]["base"]
        self.assertEqual((base["status"], base["failed_parameters"]),
                         ("FAIL", ["test_progress_label_cases[zero]"]))
        main = self.logs / f"{attempt['id']}.junit.xml"
        old = self.logs / f"{attempt['id']}.base.junit.xml"
        self.assertIn(b'failures="0"', main.read_bytes())
        self.assertIn(b'failures="2"', old.read_bytes())
        old.unlink()
        _, cached = self.check()
        self.assertEqual(cached[0]["evidence"]["details"]["base"], base)
        test = self.repo / "tests/progress_pytest_test.py"
        test.write_text(test.read_text(encoding="utf-8").replace(" == expected", ' in (expected, "no data")'),
                        encoding="utf-8")
        _, rows = self.check()
        self.assertEqual((rows[0]["state"], rows[0]["reason"]), ("failed", BASE_PASSED))

    def test_export_ignore_and_deleted_tests_in_base_copy(self):
        self.git("switch", "main")
        (self.repo / "resource.txt").write_text("required base bytes", encoding="utf-8")
        with (self.repo / ".gitattributes").open("a", encoding="utf-8") as file:
            file.write("resource.txt export-ignore\n")
        deleted = self.repo / "tests/test_delete_me.py"
        deleted.write_text("raise RuntimeError('deleted test was copied')\n", encoding="utf-8")
        self.git("add", "--", ".gitattributes", "resource.txt", "tests/test_delete_me.py")
        self.git("-c", "user.name=Sample", "-c", "user.email=sample@example.invalid",
                 "commit", "-m", "Add resource and the obsolete test")
        deleted.unlink()
        (self.repo / "progress.py").write_text(self.git("show", "fix:progress.py"), encoding="utf-8")
        cmd = ("from pathlib import Path; from progress import progress_label; import runpy,stat; "
               "p=Path('read-only-output'); "
               "(p.touch(), p.chmod(stat.S_IREAD)) if progress_label(0.0)=='no data' else None; "
               "print(Path('resource.txt').read_text(encoding='utf-8'),flush=True); "
               "runpy.run_module('unittest',run_name='__main__')")
        self.configure(["{python}", "-B", "-c", cmd, "-v"])
        self.create({"id": "C1", "label": "Fixed", "test": "test_zero_is_not_missing"})
        attempt, rows = self.check()
        stdout = (self.logs / f"{attempt['id']}.base.stdout.log").read_text(encoding="utf-8")
        self.assertIn("required base bytes", stdout)
        self.assertEqual(rows[0]["evidence"]["details"]["base"]["status"], "FAIL")
        self.assertEqual(rows[0]["state"], "protected")
