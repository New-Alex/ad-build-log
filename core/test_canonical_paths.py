import ctypes
import os
from pathlib import Path
import tempfile
import unittest
from xml.etree.ElementTree import Element

import check_evidence
import junit_report
from runner_results import location


class CanonicalPathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()
        self.repo = self.parent / "Long Repository Directory"
        self.repo.mkdir()
        self.tests = self.repo / "tests"
        self.tests.mkdir()
        (self.tests / "test_value.py").touch()
        (self.tests / "value_test.go").touch()

    def evidence_checks(self, alias):
        row = Element("testcase", name="test_value", classname="test_value", file="test_value.py", line="4")
        row.append(Element("failure", message="assert 1 == 2"))
        cases = {("test_value", "test_value", "test_value.py"): [row]}
        details = junit_report.evidence(cases, "test_value.py::test_value", alias / "tests", alias)
        self.assertEqual(details["status"], "FAIL")
        self.assertEqual(details["location"], "tests/test_value.py:5")
        absolute = str(alias / "tests/test_value.py")
        normalized = junit_report.relative_cases({("test_value", "test_value", absolute): [row]}, alias)
        self.assertIn(("test_value", "test_value", "tests/test_value.py"), normalized)

    def working_tree_checks(self, alias):
        check = {"version": "1", "cwd": "tests", "argv": ["{python}", "-V"], "timeout": 2}
        self.assertEqual(Path(check_evidence.validate_check(check, alias)["cwd"]), self.tests)
        self.assertEqual(check_evidence.path_in_repo(alias, "tests/test_value.py"), self.tests / "test_value.py")
        outside = {**check, "cwd": ".."}
        with self.assertRaisesRegex(ValueError, "inside the repository"):
            check_evidence.validate_check(outside, alias)

    def assert_alias_works(self, alias):
        for check in (self.working_tree_checks, self.evidence_checks):
            with self.subTest(check=check.__name__):
                check(alias)
        with self.subTest(check="runner failure location"):
            self.assertEqual(location("value_test.go:6: failure", alias, alias / "tests"),
                             "tests/value_test.go:6")

    def test_relative_components_agree_with_resolved_root(self):
        alias = self.repo / "tests" / ".."
        self.assert_alias_works(alias)

    @unittest.skipUnless(os.name == "posix", "POSIX symbolic link fixture")
    def test_symbolic_link_repository(self):
        alias = self.parent / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        self.assertNotEqual(alias, alias.resolve())
        self.assert_alias_works(alias)

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 path fixture")
    def test_windows_short_repository_path(self):
        get_short = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        get_short.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
        get_short.restype = ctypes.c_uint32
        size = get_short(str(self.repo), None, 0)
        if not size:
            self.skipTest("Windows could not obtain an 8.3 name for this temporary folder")
        buffer = ctypes.create_unicode_buffer(size)
        written = get_short(str(self.repo), buffer, size)
        self.assertTrue(0 < written < size)
        alias = Path(buffer.value)
        if alias.name == self.repo.name:
            self.skipTest("8.3 names are disabled on the temporary volume")
        self.assertEqual(alias.resolve(), self.repo)
        self.assert_alias_works(alias)

    def test_junit_only_accepts_files_inside_resolved_repo(self):
        target = self.parent / "outside.py"
        target.touch()
        row = Element("testcase", name="test_value", classname="test_value", file=str(target))
        with self.assertRaisesRegex(junit_report.ReportError, "outside the repository"):
            junit_report.relative_cases({("test_value", "test_value", str(target)): [row]},
                                        self.repo / "tests" / "..")
