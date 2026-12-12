from importlib.util import find_spec
import unittest

from pathlib import Path
from tempfile import TemporaryDirectory

from acceptance import test_inventory as inventory
import junit_report
from process_tree import process_alive
import test_base_check


FULL_TEST = '''    def test_full(self):
        self.assertEqual(progress_label(1.0), "100%")

'''
ZERO = {"id": "C1", "label": "Zero", "test": "test_zero_is_not_missing"}
ALL = {"id": "C2", "label": "Whole suite"}


class JUnitInventoryTests(unittest.TestCase):
    def test_report_count_exposes_indistinguishable_names(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "report.xml"
            path.write_text("""<testsuites><testsuite tests="2">
                <testcase classname="test_suite.case_test" name="test_same"/>
                <testcase classname="test_suite.case_test" name="test_same"/>
            </testsuite></testsuites>""", encoding="utf-8")
            cases, count = junit_report.read_report(path, with_count=True)
            with self.assertRaisesRegex(ValueError, "1 distinct tests but reports 2"):
                inventory(cases, count, junit=True)

    def test_file_identity_and_double_reporting(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "report.xml"
            path.write_text("""<testsuite tests="2">
                <testcase classname="test_suite.case_test" name="test_same" file="test_suite.case_test.py"/>
                <testcase classname="test_suite.case_test" name="test_same" file="test_suite/case_test.py">
                    <failure/>
                </testcase>
                <testcase classname="test_suite.case_test" name="test_same" file="test_suite/case_test.py">
                    <error/>
                </testcase>
            </testsuite>""", encoding="utf-8")
            cases, count = junit_report.read_report(path, with_count=True)
            self.assertEqual(inventory(cases, count, junit=True), {
                "test_suite.case_test.py::test_suite.case_test.test_same": "ok",
                "test_suite/case_test.py::test_suite.case_test.test_same": "ERROR",
            })


class TestComparisonTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_base_check.BaseCheckTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app
        self.repo = self.fixture.repo
        self.logs = self.fixture.logs

    def check(self, task="T-1"):
        attempt, rows = self.fixture.check(task)
        report = self.app.status(task)
        self.assertEqual(list(self.logs.glob("*.base-list")), [])
        self.assertIsNotNone(report["test_comparison"])
        return attempt, rows, report["test_comparison"]

    def edit_progress_tests(self, replace):
        path = self.repo / "tests/test_progress.py"
        path.write_text(replace(path.read_text(encoding="utf-8")), encoding="utf-8")

    def configure_pytest(self):
        self.fixture.configure(["{python}", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "--junitxml={report}"], report="junit")

    def test_missing_and_renamed_tests_need_an_owner_decision(self):
        self.fixture.create(ZERO, ALL)
        path = self.repo / "tests/test_progress.py"
        original = path.read_text(encoding="utf-8")
        self.assertIn(FULL_TEST, original)
        path.write_text(original.replace(FULL_TEST, ""), encoding="utf-8")
        attempt, rows, result = self.check()
        missing = "tests.test_progress.ProgressLabelTests.test_full"
        self.assertEqual((result["base_count"], result["current_count"], result["missing"]), (5, 4, [missing]))
        self.assertEqual([row["state"] for row in rows], ["protected", "protected"])
        self.assertTrue(all(row["reason"] == f"Tests missing since the base: {missing}" for row in rows))
        with self.assertRaisesRegex(ValueError, "Tests missing"):
            self.app.close("T-1", "Owner", "Reviewed")
        self.app.close("T-1", "Owner", "Reviewed", ["C1", "C2"])
        self.assertTrue(self.app.status("T-1")["closed"])
        self.assertIn(missing, self.app.summary("T-1"))
        path.write_text(original.replace("def test_full(", "def test_full_renamed("), encoding="utf-8")
        _, rows, result = self.check()
        self.assertEqual((result["base_count"], result["current_count"], result["missing"]), (5, 5, [missing]))
        self.assertEqual(result["base_attempt"], attempt["id"])
        self.assertEqual([row["state"] for row in rows], ["protected", "protected"])
        self.assertFalse(self.app.status("T-1")["closed"])

    def test_unittest_skip_and_expected_failure_are_in_the_test_list(self):
        self.fixture.create(ZERO, ALL)
        self.edit_progress_tests(lambda source: source.replace(
            "    def test_full(", '    @unittest.skip("new skip")\n    def test_full('
        ).replace("    def test_half_done(", "    @unittest.expectedFailure\n    def test_half_done(")
            .replace("self.assertEqual(done_fraction(2, 4), 0.5)", "self.assertEqual(done_fraction(2, 4), 0.25)"))
        _, rows, result = self.check()
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["newly_skipped"], [
            "tests.test_progress.DoneFractionTests.test_half_done",
            "tests.test_progress.ProgressLabelTests.test_full",
        ])
        self.assertEqual([row["state"] for row in rows], ["protected", "protected"])

    def test_an_added_test_does_not_count_and_base_skips_can_disappear(self):
        self.fixture.git("switch", "main")
        self.edit_progress_tests(lambda text: text.replace(
            "    def test_full(", '    @unittest.skip("old skip")\n    def test_full('))
        self.fixture.git("-c", "user.name=Review", "-c", "user.email=review@example.invalid",
                         "commit", "-am", "Skip test on the base")
        self.fixture.git("switch", "fix")
        self.fixture.create(ZERO, ALL)
        self.edit_progress_tests(lambda text: text.replace(FULL_TEST, ""))
        (self.repo / "tests/test_added.py").write_text(
            "import unittest\nclass Added(unittest.TestCase):\n    def test_new(self):\n        pass\n",
            encoding="utf-8")
        _, rows, result = self.check()
        self.assertEqual((result["base_count"], result["current_count"]), (5, 5))
        self.assertEqual((result["missing"], result["newly_skipped"], result["reason"]), ([], [], None))
        self.assertEqual(rows[0]["reason"], "Check files differ from the card base")
        self.assertEqual(rows[0]["evidence"]["details"]["base"]["status"], "FAIL")

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_skip_xfail_and_missing_parameter(self):
        self.configure_pytest()
        self.fixture.create(ZERO, ALL)
        filename = self.repo / "tests/progress_pytest_test.py"
        original = filename.read_text(encoding="utf-8")
        prefix = "tests.progress_pytest_test.test_progress_label_cases"
        filename.write_text(original.replace("@pytest.mark.parametrize",
                                             '@pytest.mark.skip(reason="new")\n@pytest.mark.parametrize'),
                            encoding="utf-8")
        attempt, rows, result = self.check()
        self.assertEqual(result["newly_skipped"], [prefix + "[missing]", prefix + "[zero]"])
        self.assertEqual([row["state"] for row in rows], ["protected", "protected"])
        self.assertTrue((self.logs / f"{attempt['id']}.base-list.junit.xml").exists())
        filename.write_text(original.replace("@pytest.mark.parametrize",
                                             '@pytest.mark.xfail(reason="new")\n@pytest.mark.parametrize')
                            .replace(" == expected", ' == ("different" if fraction is None else expected)'),
                            encoding="utf-8")
        _, rows, result = self.check()
        self.assertEqual(result["newly_skipped"], [prefix + "[missing]"])
        self.assertEqual([row["state"] for row in rows], ["protected", "protected"])
        filename.write_text(original.replace('[(0.0, "0%"), (None, "no data")]', '[(None, "no data")]')
                            .replace('ids=["zero", "missing"]', 'ids=["missing"]'), encoding="utf-8")
        _, rows, result = self.check()
        self.assertEqual(result["missing"], [prefix + "[zero]"])
        self.assertEqual([row["state"] for row in rows], ["protected", "protected"])

    def test_base_timeout_leaves_the_current_pass_for_manual_review(self):
        self.fixture.create(ALL)
        runner = ("import runpy, subprocess, sys, time; from progress import progress_label; "
                  "old=progress_label(0.0)=='no data'; "
                  "child=subprocess.Popen([sys.executable,'-B','-c','import time; time.sleep(30)']) if old else None; "
                  "print(child.pid, flush=True) if old else None; "
                  "time.sleep(30) if old else runpy.run_module('unittest',run_name='__main__')")
        self.fixture.configure(["{python}", "-B", "-c", runner, "-v"], timeout=3)
        attempt, rows, result = self.check()
        self.assertEqual(rows[0]["state"], "protected")
        self.assertIn("Could not list the tests of the base revision: Timed out", result["reason"])
        child = (self.logs / f"{attempt['id']}.base-list.stdout.log").read_text(encoding="utf-8")
        self.assertFalse(process_alive(int(child.strip())))

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_exit_five_on_base_requires_review(self):
        self.fixture.create(ALL)
        command = ("from progress import progress_label; import pytest,sys; "
                   "args=['-q','-p','no:cacheprovider','--junitxml='+sys.argv[1]]; "
                   "args.extend(['-k','nonexistent_selector']) if progress_label(0.0)=='no data' else None; "
                   "sys.exit(pytest.main(args))")
        self.fixture.configure(["{python}", "-B", "-c", command, "{report}"], report="junit")
        _, rows, result = self.check()
        self.assertEqual(rows[0]["state"], "protected")
        self.assertIn("code 5 (no tests collected)", result["reason"])

    def test_base_list_cache_and_working_tree_identity(self):
        self.fixture.create(ALL)
        head = self.fixture.git("rev-parse", "HEAD")
        index = (self.repo / ".git/index").read_bytes()
        first, _, result = self.check()
        self.assertEqual(result["base_attempt"], first["id"])
        original = self.logs / f"{first['id']}.base-list.stderr.log"
        self.assertTrue(original.exists())
        original.unlink()
        for _ in range(2):
            attempt, _, result = self.check()
            self.assertEqual(result["base_attempt"], first["id"])
            self.assertFalse((self.logs / f"{attempt['id']}.base-list.stderr.log").exists())
        self.fixture.configure(["{python}", "-B", "-m", "unittest", "-v", "-b"])
        attempt, _, result = self.check()
        self.assertEqual(result["base_attempt"], attempt["id"])
        self.assertTrue((self.logs / f"{attempt['id']}.base-list.stderr.log").exists())
        self.assertEqual((head, index), (self.fixture.git("rev-parse", "HEAD"), (self.repo / ".git/index").read_bytes()))

    def test_explicit_base_failure_overrides_the_comparison(self):
        self.fixture.create(ZERO, ALL)
        self.edit_progress_tests(lambda text: text.replace(FULL_TEST, "").replace(
            'self.assertEqual(progress_label(0.0), "0%")',
            'self.assertIn(progress_label(0.0), ("0%", "no data"))'))
        _, rows, result = self.check()
        self.assertTrue(result["missing"])
        self.assertEqual([row["state"] for row in rows], ["failed", "protected"])
        self.assertEqual(rows[0]["reason"], "Test passes on the base revision")
