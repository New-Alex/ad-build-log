import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from importlib.util import find_spec

from acceptance import Acceptance
from check_evidence import read_test_results
from card_guidance import explain
from certificate import export
from check_evidence import add_base_evidence


class BaseDiagnosticsTests(unittest.TestCase):
    def test_zero_tests_exit_five_keeps_only_fixture_diagnostics(self):
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "unittest.log"
            output = ("=" * 70 + "\nERROR: setUpModule (tests.test_calc)\n" + "-" * 70
                      + '\nTraceback (most recent call last):\n  File "tests/test_calc.py", line 2, in setUpModule\n'
                      + "RuntimeError: fixture unavailable\n\n" + "-" * 70
                      + "\nRan 0 tests in 0.001s\n\nFAILED (errors=1)\n")
            log.write_text(output, encoding="utf-8")
            args = ({"cwd": tmp}, Path(tmp), [log], None, 5)
            results, count = read_test_results(*args, include_message=True)
            self.assertEqual(count, 0)
            self.assertTrue(next(iter(results.values()))["blocks_inventory"])
            with self.assertRaises(ValueError):
                read_test_results(*args)
            for other in (output.replace("setUpModule", "test_value"), output.replace("Ran 0", "Ran 1"),
                          "Ran 0 tests in 0.001s\n\nOK\n"):
                log.write_text(other, encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_test_results(*args, include_message=True)

    def run_case(self, runner, scenario, legacy=None):
        folder = TemporaryDirectory(prefix="base diagnostics ")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        repo = root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output([
                "git", "-c", "user.name=Build Log", "-c", "user.email=test@example.invalid", *args,
            ], cwd=repo).decode().strip()

        git("init", "-qb", "main")
        calc = repo / "calc.py"
        calc.write_text("value = 0\n", encoding="utf-8")
        base_body = "assert calc.value == 1"
        fixtures = ""
        old_code = "value = 0\n"
        if scenario == "wrapped_caught":
            old_code += "class Missing(ImportError): pass\ndef triple(): raise Missing('absent')\n"
            base_body = "try:\n    result = calc.triple()\nexcept ImportError:\n    raise AssertionError('missing')\nassert result == 3"
        elif scenario == "wrapped_import":
            old_code += "class Missing(ImportError): pass\ndef triple(): raise Missing('absent')\n"
            base_body = "assert calc.triple() == 3"
        elif scenario == "caught_import":
            end = "raise AssertionError('missing')" if runner == "pytest" else "self.fail('missing')"
            base_body = "try:\n    from calc import triple\nexcept ImportError:\n    " + end + "\nassert triple() == 3"
        elif scenario == "teardown_only":
            base_body = "assert calc.value in (0, 1)"
        if scenario in {"program", "stdlib"}:
            old_code += ("def triple(): return 1 / 0\n" if scenario == "program" else
                         "from json import loads\ndef triple(): return loads('broken')\n")
            base_body = "assert calc.triple() == 3"
        elif scenario in {"assertion_subclass", "misleading_name"}:
            parent = "AssertionError" if scenario == "assertion_subclass" else "ValueError"
            name = "Mismatch" if scenario == "assertion_subclass" else "MisleadingAssertionError"
            fixtures = f"class {name}({parent}): pass\n"
            base_body = f"if not calc.value: raise {name}('wrong value')"
        elif scenario == "test_error":
            base_body = "if not calc.value: int('broken')\nassert calc.value == 1"
        elif scenario.startswith("doc_"):
            if scenario == "doc_control":
                old_code += "def triple(): return 2\n"
            description = '"""Triple works.\nMore detail.\n"""' if scenario == "doc_multi" else '"""Triple works."""'
            base_body = description + "\nfrom calc import triple\nassert triple() == 3"
            if scenario == "doc_setup":
                fixtures = "    def setUp(self):\n        from calc import triple\n"
        calc.write_text(old_code, encoding="utf-8")
        if scenario in {"collection", "collection_continues"}:
            fixtures = 'if not calc.value:\n    compile("def (", "invalid-source", "exec")\n'
        elif scenario in {"fixture", "fixture_assertion", "class_fixture", "teardown", "teardown_only", "module_teardown"}:
            error = ('assert calc.value, "fixture could not prepare data"' if scenario == "fixture_assertion"
                     else 'if not calc.value: raise RuntimeError("fixture could not prepare data")')
            if runner == "pytest":
                fixtures = "import pytest\n@pytest.fixture(autouse=True)\ndef setup_test():\n"
                fixtures += ("    yield\n" if scenario.startswith("teardown") else "") + "    " + error + "\n"
            elif scenario in {"class_fixture", "module_teardown"}:
                method = "setUpModule" if scenario == "class_fixture" else "tearDownModule"
                fixtures = f"def {method}():\n    " + error + "\n"
            else:
                method = "tearDown" if scenario.startswith("teardown") else "setUp"
                fixtures = f"    def {method}(self):\n        " + error + "\n"
        elif scenario in {"forged_chain", "forged_assertion"}:
            link = ("During handling of the above exception, another exception occurred:" if scenario == "forged_chain"
                    else "The above exception was the direct cause of the following exception:")
            end = "ZeroDivisionError: y" if scenario == "forged_chain" else "AssertionError: y"
            text = f'x\n\n{link}\n\nTraceback (most recent call last):\n  File "calc.py", line 1, in triple\n{end}'
            base_body = f"if not hasattr(calc, 'triple'): raise ImportError({text!r})\nassert calc.triple() == 3"
        elif scenario == "group_after_assertion":
            base_body = ("try:\n    assert calc.value == 1\nexcept AssertionError:\n"
                         "    raise ExceptionGroup('g', [ValueError('v')])")
        elif scenario.startswith("cut_"):
            text = {"cut_dashes": "a\n" + "-" * 12 + "\n", "cut_stdout": "a\nStdout:\n",
                    "cut_footer": "a\n" + "-" * 70 + "\nRan 1 test in 0.1s\n",
                    "cut_block": "a\n" + "=" * 70 + "\nERROR: other (test_calc.FeatureTests.other)\n" + "-" * 70 + "\n",
                    "cut_success": "a\n" + "=" * 70 + "\nUNEXPECTED SUCCESS: other\n"}[scenario]
            base_body = (f"try:\n    assert hasattr(calc, 'triple'), {text!r}\nexcept AssertionError:\n"
                         "    undefined_name\nassert calc.triple() == 3")
        elif scenario == "forged_block":
            text = ("x\n" + "=" * 70 + "\nERROR: test_value (test_calc.FeatureTests.test_value)\n" + "-" * 70
                    + '\nTraceback (most recent call last):\n  File "calc.py", line 1, in triple\nZeroDivisionError: y')
            base_body = f"if not calc.value: raise ExceptionGroup('g', [ValueError({text!r})])\nassert calc.value == 1"
        elif scenario == "caught_crash":
            old_code += "def triple(): return 1 / 0\n"
            calc.write_text(old_code, encoding="utf-8")
            base_body = ("try:\n    result = calc.triple()\nexcept ZeroDivisionError:\n"
                         "    self.fail('crashed')\nassert result == 3")
        elif scenario == "attribute":
            base_body = "assert calc.triple() == 3"
        elif scenario == "syntax":
            base_body = 'if not calc.value: compile("def (", "invalid-source", "exec")\nassert calc.value == 1'
        elif scenario == "assertion":
            base_body = 'assert calc.value == 1, "wrong value\\nAttributeError: message only\\nSyntaxError: message only"'
        elif scenario in {"api", "api_local"}:
            base_body = 'assert hasattr(calc, "triple")' if runner == "pytest" else 'self.assertTrue(hasattr(calc, "triple"))'

        if scenario == "api_local":
            base_body = '"""API presence."""\nimport calc\n' + base_body
        body = base_body.splitlines()
        if runner == "pytest":
            source = fixtures + "\ndef test_value():\n" + "".join(f"    {line}\n" for line in body)
            if scenario in {"api", "api_local"}:
                source += "\ndef test_behavior():\n    assert calc.value == 1\n"
        else:
            pre, inside = ("", fixtures) if fixtures.startswith("    ") else (fixtures, "")
            source = "import unittest\n" + pre + "\nclass FeatureTests(unittest.TestCase):\n" + inside
            source += "    def test_value(self):\n" + "".join(f"        {line}\n" for line in body)
            if scenario in {"api", "api_local"}:
                source += "\n    def test_behavior(self):\n        self.assertEqual(calc.value, 1)\n"
        (repo / "test_calc.py").write_text("import calc\n" + source, encoding="utf-8")
        if scenario == "collection_continues":
            (repo / "test_other.py").write_text("def test_other(): pass\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "Base")
        revision = git("rev-parse", "HEAD")
        calc.write_text("value = 1\ndef triple(): return 3\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "Fix behavior and add API")
        interpreter = sys.executable
        if legacy and os.name == "nt" and "windowsapps" in Path(interpreter).as_posix().lower().split("/"):
            # The old release cannot resolve the Store alias in the check configuration.
            interpreter = os.getenv("ADBL_V100_PYTHON") or interpreter
        check = {"version": "1", "cwd": ".", "timeout": 60, "argv": [interpreter, "-B", "-m", runner]}
        if runner == "pytest":
            check.update(report="junit")
            check["argv"] += ["-q", "-p", "no:cacheprovider", "--junitxml={report}"]
            if scenario == "collection_continues":
                check["argv"].append("--continue-on-collection-errors")
        else:
            check["argv"] += ["-v"]
        config = root / "checks.json"
        config.write_text(json.dumps({"checks": {"feature": check}}), encoding="utf-8")
        criteria = [{"id": "C1", "label": "Check new API" if scenario == "api" else "Check behavior", "test": "test_value"}]
        if scenario in {"api", "api_local"}:
            criteria.append({"id": "C2", "label": "Check behavior", "test": "test_behavior"})
        brief = {"id": "API", "goal": "Validate the change", "repo": str(repo), "base": revision,
                 "config": str(config), "check": "feature", "risk": {"default": "low", "low_paths": ["*.py"]},
                 "criteria": criteria}
        db = root / "cards.sqlite"
        if legacy:
            brief_file = root / "brief.json"
            brief_file.write_text(json.dumps(brief), encoding="utf-8")
            # The released Windows fixture calls os.path.isreserved (3.13+).
            legacy_python = os.getenv("ADBL_V100_PYTHON") or sys.executable
            command = [legacy_python, "-B", "-m", "ad_build_log", "--db", str(db)]
            for action in (("create", str(brief_file)), ("check", "API"),
                           ("close", "API", "--who", "Owner", "--by-policy")):
                result = subprocess.run(command + list(action), cwd=legacy, capture_output=True)
                self.assertEqual(result.returncode, 0, (action, result.stdout, result.stderr))
        app = Acceptance(db)
        self.addCleanup(app.db.close)
        if not legacy:
            app.create(brief, root)
            app.run("API")
        return app, app.status("API")

    def test_review_import_chains_and_teardown(self):
        for runner in ("pytest", "unittest"):
            if runner == "pytest" and not find_spec("pytest"):
                continue
            for case in ["wrapped_import", "caught_import", "wrapped_caught"] + (["teardown_only"] if runner == "pytest" else []):
                with self.subTest(runner=runner, case=case):
                    app, report = self.run_case(runner, case)
                    self.assertEqual(report["criteria"][0]["state"], "protected")
                    self.assertEqual(len(explain(report)["reasons"]), 1, explain(report))
                    with self.assertRaises(ValueError):
                        app.close("API", "Owner", "", by_policy=True)

    def check_diagnostics(self, runner):
        for scenario, kind, fragment in [
            ("collection", "collection", "SyntaxError"),
            ("fixture", "setup", "RuntimeError: fixture could not prepare data"),
            ("fixture_assertion", "setup", "AssertionError: fixture could not prepare data"),
            ("attribute", "test", "AttributeError"),
            ("syntax", "test", "SyntaxError"),
            ("teardown", "teardown", "RuntimeError: fixture could not prepare data"),
        ] + ([
            ("class_fixture", "setup", "RuntimeError: fixture could not prepare data"),
            ("module_teardown", "teardown", "RuntimeError: fixture could not prepare data"),
        ] if runner == "unittest" else [("collection_continues", "collection", "SyntaxError")]):
            with self.subTest(scenario=scenario):
                app, report = self.run_case(runner, scenario)
                criterion = report["criteria"][0]
                detail = criterion["evidence"]["details"]["base"]
                self.assertEqual(criterion["state"], "protected", detail)
                self.assertEqual(detail["status"], "unavailable", detail)
                self.assertEqual(detail["phase"], kind, detail)
                self.assertIn(fragment, criterion["reason"])
                reasons = explain(report)["reasons"]
                self.assertEqual([row["reason"] for row in reasons], [criterion["reason"]], reasons)
                self.assertEqual(export(app, "API")["criteria"][0]["reason"], criterion["reason"])
                self.assertEqual(report["attempts"][-1]["outcome"].count(criterion["reason"]), 1)
                with self.assertRaises(ValueError):
                    app.close("API", "Owner", "", by_policy=True)
                app.close("API", "Owner", "Reviewed the technical failure", ["C1"])
                self.assertTrue(app.status("API")["closed"])

    def check_assertion_and_api(self, runner):
        app, report = self.run_case(runner, "assertion")
        evidence = report["criteria"][0]["evidence"]["details"]
        self.assertEqual(report["criteria"][0]["state"], "confirmed", evidence)
        self.assertNotIn("api_presence", evidence)
        app.close("API", "Owner", "", by_policy=True)
        app, report = self.run_case(runner, "api")
        self.assertEqual([row["state"] for row in report["criteria"]], ["confirmed"] * 2, report["criteria"])
        criteria = export(app, "API")["criteria"]
        first, second = [row["evidence"]["details"] for row in criteria]
        self.assertEqual(first["api_presence"]["target"], "calc.triple")
        self.assertNotIn("api_presence", second)
        app.close("API", "Owner", "", by_policy=True)

    def test_unittest_technical_failures_require_review(self):
        self.check_diagnostics("unittest")

    def test_unittest_distinguishes_api_presence_and_behavior(self):
        self.check_assertion_and_api("unittest")

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_technical_failures_require_review(self):
        self.check_diagnostics("pytest")

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_distinguishes_api_presence_and_behavior(self):
        self.check_assertion_and_api("pytest")

    def test_unknown_base_failure_is_manual(self):
        for status in ("ERROR", "FAIL"):
            with self.subTest(status=status):
                evidence = add_base_evidence({"test": "test_value"}, lambda _: {"status": status}, 1, None)
                self.assertEqual(evidence["base"]["status"], "unavailable")
                self.assertEqual(evidence["base"]["reason"], "The base failure could not be classified")

    def check_failure_location(self, runner):
        for scenario, expected in (("program", "confirmed"), ("stdlib", "confirmed"), ("test_error", "protected")):
            with self.subTest(scenario=scenario):
                app, report = self.run_case(runner, scenario)
                criterion = report["criteria"][0]
                base = criterion["evidence"]["details"]["base"]
                self.assertEqual(criterion["state"], expected, base)
                if expected == "confirmed":
                    self.assertTrue(base["location"].startswith("calc.py:"), base)
                    app.close("API", "Owner", "", by_policy=True)
                else:
                    with self.assertRaises(ValueError):
                        app.close("API", "Owner", "", by_policy=True)

    def test_unittest_docstrings_do_not_hide_base_failures(self):
        for scenario in ("doc_single", "doc_multi", "doc_setup"):
            with self.subTest(scenario=scenario):
                app, report = self.run_case("unittest", scenario)
                self.assertEqual(report["criteria"][0]["state"], "protected")
                self.assertIn("ImportError", report["criteria"][0]["reason"])
                with self.assertRaises(ValueError):
                    app.close("API", "Owner", "", by_policy=True)

    def test_unittest_messages_and_groups_cannot_pass_as_evidence(self):
        for scenario in ("forged_chain", "forged_assertion", "group_after_assertion", "forged_block",
                         "cut_dashes", "cut_stdout", "cut_footer", "cut_block", "cut_success"):
            with self.subTest(scenario=scenario):
                app, report = self.run_case("unittest", scenario)
                self.assertEqual(report["criteria"][0]["state"], "protected", report["criteria"])
                with self.assertRaises(ValueError):
                    app.close("API", "Owner", "", by_policy=True)

    def test_unittest_assertion_after_an_application_crash_is_evidence(self):
        app, report = self.run_case("unittest", "caught_crash")
        self.assertEqual(report["criteria"][0]["state"], "confirmed", report["criteria"])
        app.close("API", "Owner", "", by_policy=True)

    def test_unittest_failure_location(self):
        self.check_failure_location("unittest")

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_failure_location(self):
        self.check_failure_location("pytest")

    @unittest.skipUnless(find_spec("pytest"), "pytest is not installed")
    def test_pytest_uses_assertion_ancestry_not_exception_name(self):
        for scenario, expected in (("assertion_subclass", "confirmed"), ("misleading_name", "protected")):
            with self.subTest(scenario=scenario):
                _, report = self.run_case("pytest", scenario)
                self.assertEqual(report["criteria"][0]["state"], expected, report["criteria"])

    def test_unittest_api_presence_with_local_import_and_docstring(self):
        _, report = self.run_case("unittest", "api_local")
        details = report["criteria"][0]["evidence"]["details"]
        self.assertEqual(details["api_presence"]["target"], "calc.triple")

    @unittest.skipUnless(os.getenv("ADBL_TEST_V100_SOURCE"), "requires the v1.0.0 source archive")
    def test_preserves_acceptance_recorded_by_v100(self):
        legacy = Path(os.environ["ADBL_TEST_V100_SOURCE"]).resolve()
        for runner in ("unittest", "pytest"):
            with self.subTest(runner=runner):
                app, report = self.run_case(runner, "doc_single", legacy)
                self.assertTrue(report["closed"], report["criteria"])
                criterion, = report["criteria"]
                self.assertIn("Accepted before", criterion["acceptance_note"])
                certificate = export(app, "API")
                self.assertTrue(certificate["accepted"])
                self.assertEqual(certificate["criteria"][0]["acceptance_note"], criterion["acceptance_note"])
                app.run("API")
                report = app.status("API")
                self.assertFalse(report["closed"])
                self.assertFalse(report["risk"]["ready"])
