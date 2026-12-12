from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import acceptance
import junit_report
from example import make_example


class JUnitReportTests(unittest.TestCase):
    def test_reads_failures_errors_skips_and_parameter_groups(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            sample = root / "given.xml"
            (root / "tests").mkdir()
            (root / "tests/test_sample.py").touch()
            sample.write_text("""<testsuites><testsuite>
                <testcase classname="tests.test_sample.Sample" name="test_value[a]" file="tests/test_sample.py" line="20"/>
                <testcase classname="tests.test_sample.Sample" name="test_value[b]"
                          file="tests/test_sample.py" line="20">
                    <failure message="assert 3 == 4"/>
                </testcase>
                <testcase classname="tests.test_sample.Sample" name="test_value[b]"
                          file="tests/test_sample.py" line="20">
                    <error message="teardown"/>
                </testcase>
                <testcase classname="tests.test_sample" name="test_error"><error message="setup"/></testcase>
                <testcase classname="tests.test_sample" name="test_skip"><skipped message="skip reason"/></testcase>
                <testcase classname="tests.test_other" name="test_error"/>
            </testsuite></testsuites>""", encoding="utf-8")
            cases = junit_report.read_report(sample)

            def details(test):
                return junit_report.evidence(cases, test, root, root)

            failure = details("tests/test_sample.py::Sample::test_value")
            self.assertEqual(failure["status"], "FAIL")
            self.assertEqual(failure["parameters"], 2)
            self.assertEqual(failure["failed_parameters"], ["test_value[b]"])
            self.assertEqual((failure["actual"], failure["expected"], failure["location"]),
                             ("3", "4", "tests/test_sample.py:21"))
            self.assertEqual(details("test_error")["status"], "ambiguous")
            self.assertEqual(details("tests.test_sample.test_error")["status"], "ERROR")
            self.assertEqual(details("test_skip")["status"], "skipped")
            self.assertEqual(details("test_absent")["status"], "missing")

    def test_negative_unittest_values_are_reported_under_pytest(self):
        self.assertEqual(junit_report.assertion_values("AssertionError: -1 != 1"),
                         {"actual": "-1", "expected": "1"})
        self.assertEqual(junit_report.assertion_values("AssertionError: -1 != name"), {})

    def test_file_selector_does_not_match_a_descendant_module(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "tests/division").mkdir(parents=True)
            (root / "tests/division.py").touch()
            (root / "tests/division/test_progress.py").touch()
            report = root / "given.xml"
            report.write_text('<testsuite><testcase classname="tests.division.test_progress.Sample" '
                              'name="test_same"/></testsuite>', encoding="utf-8")
            cases = junit_report.read_report(report)
            for name, state in (
                ("tests/division.py::test_same", "missing"),
                ("tests/division.py::test_progress::Sample::test_same", "missing"),
                ("tests/division/test_progress.py::test_same", "ok"),
            ):
                with self.subTest(name=name):
                    self.assertEqual(junit_report.evidence(cases, name, root, root)["status"], state)

    def test_rejects_unusable_report_files(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "report.xml"
            with self.assertRaisesRegex(junit_report.ReportError, "missing"):
                junit_report.read_report(path)
            for data, reason in (
                (b"", "could not be read"),
                (b"<testsuite>", "could not be read"),
                (b"<other/>", "test suite"),
                ('<!DOCTYPE testsuite [<!ENTITY a "text">]><testsuite>&a;</testsuite>'.encode("utf-16"),
                 "forbidden DOCTYPE"),
            ):
                with self.subTest(reason=reason):
                    path.write_bytes(data)
                    with self.assertRaisesRegex(junit_report.ReportError, reason):
                        junit_report.read_report(path)
            with patch.object(junit_report, "MAX_REPORT_BYTES", 100):
                path.write_bytes(b"x" * 101)
                with self.assertRaisesRegex(junit_report.ReportError, "exceeds 100 bytes"):
                    junit_report.read_report(path)


@unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
class JUnitPytestTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="junit example ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = make_example.build(self.root / "sample clone")
        self.config = self.root / "checks.json"
        self.app = acceptance.Acceptance(self.root / "cards.sqlite")
        self.addCleanup(self.app.db.close)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def configure(self, *options, argv=None):
        config = {"version": "junit", "cwd": ".", "timeout": 45, "report": "junit",
                  "argv": argv or ["{python}", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                   "--junitxml={report}", *options]}
        self.config.write_text(json.dumps({"checks": {"progress": config}}), encoding="utf-8")

    def create(self, *tests):
        return self.app.create({
            "id": "PYTEST", "goal": "Show 0 %", "repo": str(self.repo), "base": "main",
            "config": str(self.config), "check": "progress",
            "criteria": [{"id": f"C{i}", "label": f"Criterion {i}", **({"test": test, "must_fail_on_base": False} if test else {})}
                         for i, test in enumerate(tests, 1)],
        }, self.root)

    def check(self):
        self.app.run("PYTEST")
        report = self.app.status("PYTEST")
        attempt = report["attempts"][-1]
        self.assertEqual(attempt["status"], "completed", attempt)
        self.assertEqual(attempt["before"], attempt["after"])
        rows = report["criteria"]
        return attempt, [row["state"] for row in rows], [row["evidence"]["details"] for row in rows]

    def report_path(self, attempt):
        return Path(attempt["stdout"]).with_name(f"{attempt['id']}.junit.xml")

    def test_real_pytest_evidence_and_names(self):
        self.configure()
        self.create("test_zero_is_not_missing", "test_missing_value",
                    "tests/test_progress.py::ProgressLabelTests::test_zero_is_not_missing",
                    "tests.test_progress.ProgressLabelTests.test_zero_is_not_missing",
                    "tests/test_progress.py::test_zero_is_not_missing",
                    "tests/progress_pytest_test.py::test_progress_label_cases",
                    "test_half_done", "never_collected")
        (self.repo / "test_other.py").write_text("def test_half_done():\n    pass\n", encoding="utf-8")
        attempt, states, evidence = self.check()
        self.assertEqual(attempt["exit_code"], 1)
        self.assertEqual(states, ["failed", "confirmed", "failed", "failed", "failed", "failed", "failed", "failed"])
        failure = evidence[0]
        self.assertRegex(failure["location"], r"^tests/test_progress\.py:\d+$")
        self.assertIn("no data", failure["message"])
        self.assertEqual((failure["actual"], failure["expected"]), ("'no data'", "'0%'"))
        self.assertTrue(all(evidence[i]["location"] == failure["location"] for i in (2, 3, 4)))
        self.assertEqual(evidence[5]["failed_parameters"], ["test_progress_label_cases[zero]"])
        self.assertEqual((evidence[5]["actual"], evidence[5]["expected"]), ("'no data'", "'0%'"))
        self.assertEqual([row["status"] for row in evidence[6:]], ["ambiguous", "missing"])
        first = self.report_path(attempt)
        self.assertTrue(first.is_file())
        self.assertFalse(first.is_relative_to(self.repo))
        self.assertFalse(any(self.repo.rglob("*.junit.xml")))
        self.git("switch", "fix")
        attempt, states, evidence = self.check()
        self.assertEqual(states[:6], ["confirmed"] * 6)
        self.assertEqual((evidence[5]["parameters"], evidence[5]["failed_parameters"]), (2, []))
        self.assertNotEqual(first, self.report_path(attempt))
        self.assertTrue(first.is_file())

    def test_bad_reports_and_previous_attempt(self):
        self.git("switch", "fix")
        self.configure()
        self.create("test_zero_is_not_missing", None)
        attempt, states, _ = self.check()
        self.assertEqual(states, ["confirmed", "confirmed"])
        first = self.report_path(attempt)
        self.configure(argv=["{python}", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                             "-o", "junit_suite_name={report}"])
        attempt, states, evidence = self.check()
        self.assertEqual(states, ["failed", "protected"])
        self.assertEqual(evidence[0]["reason"], "JUnit report missing")
        self.assertEqual(evidence[1], {"exit_code": 0})
        self.assertIn("Could not list the tests of the base revision",
                      self.app.status("PYTEST")["criteria"][1]["reason"])
        self.assertTrue(first.is_file())
        self.assertFalse(self.report_path(attempt).exists())
        helper = (
            "from pathlib import Path; import subprocess, sys; "
            "code=subprocess.run([sys.executable,'-B','-m','pytest','-q','-p','no:cacheprovider',"
            "'--junitxml='+sys.argv[1]]).returncode; "
            "Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8'); sys.exit(code)"
        )
        for text, reason in (("<testsuite>", "could not be read"),
                             ("<!DOCTYPE testsuite><testsuite/>", "forbidden DOCTYPE")):
            with self.subTest(reason=reason):
                self.configure(argv=["{python}", "-B", "-c", helper, "{report}", text])
                _, states, evidence = self.check()
                self.assertEqual(states, ["failed", "protected"])
                self.assertIn(reason, evidence[0]["reason"])
                self.assertEqual(evidence[1], {"exit_code": 0})
                self.assertIn("Could not list the tests of the base revision",
                              self.app.status("PYTEST")["criteria"][1]["reason"])

    def test_pytest_exit_codes_and_config_validation(self):
        self.configure(argv=["{python}", "-B", "-m", "pytest"])
        with self.assertRaisesRegex(ValueError, r"requires \{report\}"):
            self.create("test_zero_is_not_missing")
        self.configure()
        self.create("test_zero_is_not_missing")
        broken = self.repo / "test_bad_collection.py"
        broken.write_text("this is an error\n", encoding="utf-8")
        attempt, states, evidence = self.check()
        self.assertEqual(attempt["exit_code"], 2)
        self.assertEqual(states, ["failed"])
        self.assertIn("code 2 (interrupted)", evidence[0]["reason"])
        broken.unlink()
        (self.repo / "empty").mkdir()
        self.configure("empty")
        attempt, states, evidence = self.check()
        self.assertEqual(attempt["exit_code"], 5)
        self.assertEqual(states, ["failed"])
        self.assertIn("code 5 (no tests collected)", evidence[0]["reason"])
