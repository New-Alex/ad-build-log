from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from acceptance import Acceptance
from card_guidance import explain
from runner_diagnostics import base_import_review


class BaseImportTests(unittest.TestCase):
    def check_case(self, runner, *, module_import=False, assertion_text=None):
        folder = TemporaryDirectory(prefix="base import ")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        repo = root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=Build Log", "-c", "user.email=test@example.invalid",
                                   *args], cwd=repo, check=True, capture_output=True).stdout.decode().strip()

        git("init", "-q", "-b", "main")
        feature = repo / "feature.py"
        feature.write_text("def added(): return 5\n" if assertion_text else "def previous(): return 0\n",
                           encoding="utf-8")
        import_line = "from feature import added"
        test = repo / "test_feature.py"
        test.write_text(
            "import unittest\n"
            + (import_line + "\n" if module_import else "")
            + "class FeatureTests(unittest.TestCase):\n"
            + "    def test_added(self):\n"
            + ("        " + import_line + "\n" if not module_import else "")
            + "        self.assertEqual(added(), 1)\n",
            encoding="utf-8",
        )
        if assertion_text:
            fake = "ImportError: cannot import name 'triple' from 'calc'"
            noise = f"        print({fake!r})\n" if assertion_text == "buffer" else ""
            message = "wrong value\n" + fake if assertion_text == "message" else "wrong value"
            test.write_text(
                "from feature import added\nimport unittest\n"
                "class FeatureTests(unittest.TestCase):\n    def test_added(self):\n"
                + noise + f"        self.assertEqual(added(), 1, {message!r})\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "Base with regression test and without the new API")
        revision = git("rev-parse", "HEAD")
        feature.write_text("def previous(): return 0\ndef added(): return 1\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "Implement the new API")
        check = {"version": "1", "cwd": ".", "timeout": 45, "argv": ["{python}", "-B", "-m", runner]}
        if runner == "pytest":
            check.update(report="junit")
            check["argv"] += ["-q", "-p", "no:cacheprovider", "--junitxml={report}"]
        else:
            check["argv"] += ["-v"]
            if assertion_text == "buffer":
                check["argv"].append("-b")
        config = root / "checks.json"
        config.write_text(json.dumps({"checks": {"feature": check}}), encoding="utf-8")
        app = Acceptance(root / "cards.sqlite")
        self.addCleanup(app.db.close)
        app.create({"id": "API", "goal": "New API returns one", "repo": str(repo), "base": revision,
                    "config": str(config), "check": "feature", "risk": {"default": "low", "low_paths": ["*.py"]},
                    "criteria": [{"id": "C1", "label": "New API returns one", "test": "test_added"}]}, root)
        app.run("API")
        report = app.status("API")
        criterion = report["criteria"][0]
        self.assertEqual(criterion["evidence"]["details"]["status"], "ok")
        base = criterion["evidence"]["details"]["base"]
        if assertion_text:
            self.assertEqual(criterion["state"], "confirmed", base)
            self.assertEqual(base["status"], "FAIL", base)
            self.assertTrue(base["message"].startswith("AssertionError:"), base)
            self.assertTrue(report["risk"]["ready"])
            app.close("API", "Owner", "", by_policy=True)
            self.assertTrue(app.status("API")["closed"])
            return
        self.assertEqual(criterion["state"], "protected", base)
        self.assertEqual(base["status"], "unavailable", base)
        self.assertIn("ImportError", criterion["reason"])
        self.assertIn("added", criterion["reason"])
        self.assertIn("base import failed", criterion["label_state"])
        self.assertFalse(report["risk"]["ready"])
        if module_import:
            reasons = explain(report)["reasons"]
            self.assertEqual([entry["category"] for entry in reasons], ["base_unavailable"], reasons)
        with self.assertRaises(ValueError):
            app.close("API", "Owner", "", by_policy=True)
        app.close("API", "Owner", "Reviewed the new API directly", ["C1"])
        self.assertTrue(app.status("API")["closed"])

    def test_legacy_import_evidence_requires_review_but_assertion_does_not(self):
        legacy = {"status": "ERROR", "message": "ModuleNotFoundError: No module named 'new_api'"}
        result = base_import_review(legacy)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["runner_status"], "ERROR")
        self.assertEqual(result["message"], legacy["message"])
        assertion = {"status": "FAIL", "message": "AssertionError: expected ImportError"}
        self.assertEqual(base_import_review(assertion), assertion)

    def test_unittest_import_text_in_assertion_message_is_ignored(self):
        self.check_case("unittest", assertion_text="message")

    def test_unittest_import_text_in_buffered_output_is_ignored(self):
        self.check_case("unittest", assertion_text="buffer")

    def test_unittest_import_inside_test_is_manual(self):
        self.check_case("unittest")

    def test_unittest_import_during_collection_is_manual(self):
        self.check_case("unittest", module_import=True)

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_import_inside_test_is_manual(self):
        self.check_case("pytest")

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_import_during_collection_is_manual(self):
        self.check_case("pytest", module_import=True)
