"""Project setup, runner normalization and the shared acceptance guide."""
from pathlib import Path
import tempfile
import unittest

import card_guidance
import project_setup
import proof_changes
import runner_results
from decimal import Decimal
import proof_checks


class ProjectSetupTests(unittest.TestCase):
    def test_seven_check_suggestions(self):
        markers = {
            "unittest": ("tests/test_smoke.py", "import unittest"),
            "pytest": ("pyproject.toml", "[tool.pytest.ini_options]\n"),
            "node": ("package.json", "{}"),
            "vitest": ("package.json", '{"devDependencies":{"vitest":"*"}}'),
            "jest": ("package.json", '{"dependencies":{"jest":"*"}}'),
            "go": ("go.mod", "module example.local/tasks\n"),
            "rust": ("Cargo.toml", "[package]\n"),
        }
        for framework, (name, contents) in markers.items():
            with self.subTest(framework=framework), tempfile.TemporaryDirectory() as folder:
                repo = Path(folder)
                file = repo / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(contents, encoding="utf-8")
                self.assertEqual(project_setup.project_type(repo, {name}), framework)
                argv, report = project_setup.SPECS[framework]
                self.assertEqual(bool(report), any("{report}" in arg for arg in argv))

    def test_test_selection_and_mutations(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            path = repo / "test_sample.py"
            path.write_text("def test_total(): pass\ndef test_zero(): pass\n", encoding="utf-8")
            self.assertEqual(project_setup.discover_tests(repo, {path.name}, "pytest", "show zero")[0],
                             "test_sample.py::test_zero")
        old = b"def enough(count):\n    return count > 1\n"
        new = b"def enough(count):\n    return count >= 1\n"
        self.assertEqual(list(proof_changes.rollbacks("value.py", old, new))[0].contents, old)
        mutants = list(proof_changes.mutations("value.py", old, new))
        self.assertEqual({item.replacement for item in mutants}, {">", "2", "return None"})

    def test_why_uses_one_action_and_lists_all_review_causes(self):
        card = {"closed": False, "risk": {}, "tree_blocker": None, "attempts": [{"id": 7}],
                "test_comparison": {"missing": ["removed"], "newly_skipped": ["skipped"],
                                    "base_problem": "no base list", "current_problem": "no test list"},
                "criteria": [{"id": "C1", "state": "protected", "test": "test_value",
                              "reason": "Changes need owner review", "protected_files": ["test_value.py"],
                              "risk_reasons": {"high_risk_path": "auth.py", "high_risk_criterion": "high"},
                              "evidence": {"details": {"base": {"status": "unavailable", "reason": "stopped"}}}}]}
        result = card_guidance.explain(card)
        self.assertEqual(result["action"], "manual")
        self.assertEqual({item["category"] for item in result["reasons"]},
                         {"tests_missing", "tests_skipped", "base_list_unavailable", "other",
                          "test_files_changed", "base_unavailable", "high_risk_path", "high_risk_criterion"})
        card["criteria"][0]["pending_test"] = True
        self.assertEqual(card_guidance.explain(card)["action"], "write-test")
        card["criteria"][0].update(pending_test=False, state="stale")
        self.assertEqual(card_guidance.explain(card)["action"], "check")
        card["criteria"][0].update(state="confirmed", risk_reasons={})
        self.assertEqual(card_guidance.explain(card)["action"], "accept")
        card["risk"]["ready"] = True
        self.assertEqual(card_guidance.explain(card)["action"], "policy")
        card["closed"] = True
        self.assertEqual(card_guidance.explain(card)["action"], "handoff")
        card["tree_blocker"] = {"id": 8, "status": "running"}
        self.assertEqual(card_guidance.explain(card)["action"], "check-window")

    def test_proof_threshold_from_json_brief(self):
        self.assertEqual(proof_checks.settings({"threshold": Decimal("0.75")}), {"threshold": 0.75})

    def test_go_and_cargo_failure_locations(self):
        go_result = (
            '{"Action":"run","Package":"example.local/progress","Test":"TestOneItemIsEnough"}',
            '{"Action":"output","Package":"example.local/progress","Test":"TestOneItemIsEnough",'
            '"Output":"    progress_test.go:7: one item is enough, zero is not"}',
            '{"Action":"fail","Package":"example.local/progress","Test":"TestOneItemIsEnough"}',
            '{"Action":"fail","Package":"example.local/progress"}',
        )
        cargo_result = (
            "running 1 test", "test one_item_is_enough ... FAILED",
            "---- one_item_is_enough stdout ----",
            "thread 'one_item_is_enough' (14744) panicked at tests/progress.rs:3:5:",
            "assertion failed: progress::complete(1)", "failures:", "test result: FAILED. 0 passed; 1 failed"
        )
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            (repo / "progress_test.go").touch()
            (repo / "tests").mkdir()
            (repo / "tests" / "progress.rs").touch()
            result, = runner_results.go("\n".join(go_result), repo, repo).values()
            self.assertEqual((result["status"], result["location"]), ("FAIL", "progress_test.go:7"))
            result, = runner_results.rust("\n".join(cargo_result), repo, repo).values()
            self.assertEqual((result["status"], result["location"]), ("FAIL", "tests/progress.rs:3"))

    def test_weakened_assertion_is_scoped_to_the_selected_test(self):
        path = "tests/test_value.py"
        before = b"""class First:
    def test_value(self):
        assert value == 1

    def test_neighbor(self):
        assert other is True

class Second:
    def test_value(self):
        assert value == 2
"""
        mutations = (
            before.replace(b"assert other is True", b"assert True"),
            before.replace(b"    def test_neighbor", b"    @unittest.skip('skip')\n    def test_neighbor"),
            before.replace(b"assert other is True", b"pass"),
        )
        for after in mutations:
            with self.subTest(after=after):
                for selected in ("test_value", "tests.test_value.First.test_value",
                                 "tests/test_value.py::First::test_value"):
                    self.assertEqual(list(proof_changes.weakened(path, before, after, selected)), [])
                self.assertTrue(list(proof_changes.weakened(path, before, after, "test_neighbor")))
        changed = before.replace(b"assert value == 2", b"assert True")
        self.assertEqual(list(proof_changes.weakened(path, before, changed, "First.test_value")), [])
        self.assertTrue(list(proof_changes.weakened(path, before, changed, "Second.test_value")))

    def test_native_weakened_assertion_is_scoped_to_the_selected_test(self):
        fixtures = {
            "progress.test.js": (b'test("one", () => { assert.equal(1, 1); });\n'
                                 b'test("two", () => { assert.equal(2, 2); });\n',
                                 b"assert.equal(2, 2);", b"", "one", "two"),
            "progress_test.go": (b'func TestOne(t *testing.T) { t.Fatal("one") }\n'
                                 b'func TestTwo(t *testing.T) { t.Fatal("two") }\n',
                                 b't.Fatal("two")', b't.Skip("skip")', "TestOne", "TestTwo"),
            "tests/progress.rs": (b'#[test]\nfn one() { assert!(one()); }\n'
                                  b'#[test]\nfn two() { assert!(two()); }\n',
                                  b"#[test]\nfn two", b"#[test]\n#[ignore]\nfn two", "one", "two"),
        }
        for path, (before, old, new, selected, neighbor) in fixtures.items():
            with self.subTest(path=path):
                after = before.replace(old, new)
                self.assertEqual(list(proof_changes.weakened(path, before, after, selected)), [])
                self.assertTrue(list(proof_changes.weakened(path, before, after, neighbor)))

    def test_regression_criterion_skips_rollback_but_keeps_static_checks(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            check = {"cwd": str(repo), "proof": {**proof_checks.DEFAULTS, "revert": True}}
            test_path = "tests/test_progress.py"
            before = b"def test_previous():\n    assert previous() == 23\n"
            after = before.replace(b"previous() == 23", b"True")
            probes = proof_checks.Probes(repo, check, {test_path: after})
            definition = {"test": "test_previous", "must_fail_on_base": False}
            with patch.object(proof_changes, "rollbacks", side_effect=AssertionError("unexpected rollback")):
                result = probes.criterion(repo, definition,
                    {test_path: (before, after), "progress.py": (b"x = 1", b"x = 2")},
                    {test_path}, {test_path}, "ok")
            self.assertEqual(result["reverts"], [])
            self.assertEqual(result["reasons"], ["test_weakened"])

    def test_skip_trivial_assert_and_weakened_comparison(self):
        before = b"def test_value(self):\n    self.assertEqual(value, 1)\n"
        for after, expected in [
            (b"def test_value(self):\n    assert True\n", "always true"),
            (b"@unittest.skip('reason')\ndef test_value(self):\n    self.assertEqual(value, 1)\n", "skip"),
            (b"def test_value(self):\n    self.assertTrue(value)\n", "replaced"),
        ]:
            with self.subTest(after=after):
                warnings = list(proof_changes.weakened("test_value.py", before, after))
                self.assertTrue(any(expected in item["reason"] and item["quote"] for item in warnings))


if __name__ == "__main__":
    unittest.main()
