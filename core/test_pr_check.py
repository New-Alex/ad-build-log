import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from acceptance import Acceptance  # noqa: E402
import pr_check  # noqa: E402

URL = "https://github.com/octo/app/pull/7"


def answer(state="MERGED", checks=None, head="a" * 40, merge="b" * 40):
    """A saved `gh pr view --json state,mergedAt,mergeCommit,headRefOid,statusCheckRollup,url` answer."""
    return json.dumps({
        "state": state, "url": URL, "headRefOid": head,
        "mergedAt": "2026-12-01T10:00:00Z" if state == "MERGED" else None,
        "mergeCommit": {"oid": merge} if state == "MERGED" else None,
        "statusCheckRollup": checks if checks is not None else GREEN,
    })


GREEN = [
    {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
    {"__typename": "CheckRun", "name": "docs", "status": "COMPLETED", "conclusion": "SKIPPED"},
    {"__typename": "StatusContext", "context": "ci/legacy", "state": "SUCCESS"},
]
RED = [GREEN[0], {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"}]
PENDING = [GREEN[0], {"__typename": "CheckRun", "name": "e2e", "status": "IN_PROGRESS", "conclusion": ""}]


class JudgeTests(unittest.TestCase):
    def test_saved_answers(self):
        cases = [
            ("merged and green", answer(), True, None),
            ("merged and red", answer(checks=RED), False, "CI not green: lint FAILURE"),
            ("open", answer(state="OPEN"), False, "PR is open, not merged"),
            ("pending", answer(checks=PENDING), False, "CI not green: e2e IN_PROGRESS"),
            ("no checks", answer(checks=[]), False, "PR has no CI checks"),
            ("legacy status failed", answer(checks=[{"context": "ci/x", "state": "PENDING"}]), False,
             "CI not green: ci/x PENDING"),
        ]
        for name, raw, passed, reason in cases:
            with self.subTest(name=name):
                details, ok = pr_check.judge(json.loads(raw))
                self.assertEqual((ok, details["reason"]), (passed, reason))

    def test_spec_forms(self):
        self.assertEqual(pr_check.parse_spec("octo/app#7"), ("octo/app", 7))
        self.assertEqual(pr_check.parse_spec(URL), ("octo/app", 7))
        for bad in ("octo/app", "octo/app#0", "https://evil.example/octo/app/pull/7", "octo/app#7; rm", 7):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pr_check.parse_spec(bad)
        self.assertEqual(pr_check.command("octo/app#7"), [
            "gh", "pr", "view", "7", "--repo", "octo/app", "--json",
            "state,mergedAt,mergeCommit,headRefOid,statusCheckRollup,url"])

    def test_missing_gh_is_an_error_not_a_pass(self):
        with self.assertRaises(pr_check.PrError) as caught:
            pr_check.run_gh(["adbl-no-such-gh-binary", "--version"])
        self.assertIn("gh auth login", str(caught.exception))


class PrCriterionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ad build log pr ")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        repo = root / "repo"
        repo.mkdir()
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.com"],
                     ["config", "user.name", "T"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        (repo / "README.md").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True, capture_output=True)
        config = root / "checks.json"
        config.write_text(json.dumps({"checks": {"noop": {
            "version": "1", "argv": ["{python}", "-c", "pass"], "cwd": ".", "timeout": 15}}}), encoding="utf-8")
        self.app = Acceptance(root / "cards.sqlite")
        self.addCleanup(self.app.db.close)
        self.app.create({"id": "T1", "goal": "Ship it", "repo": "repo", "base": "main", "config": "checks.json",
                         "check": "noop", "criteria": [{"id": "C1", "label": "Merged and green", "pr": URL}]}, root)
        self.answers = []
        self.calls = []
        original = pr_check.run_gh
        self.addCleanup(setattr, pr_check, "run_gh", original)
        pr_check.run_gh = self.fake_gh
        pr_check._cache.clear()
        self.addCleanup(pr_check._cache.clear)

    def fake_gh(self, argv):
        self.calls.append(argv)
        reply = self.answers[0] if len(self.answers) == 1 else self.answers.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def state(self):
        criterion = self.app.status("T1")["criteria"][0]
        return criterion["state"], criterion["reason"], criterion["evidence"]

    def close(self):
        return self.app.close("T1", "Owner", "PR merged, CI green")

    def test_merged_green_pr_allows_close_only_by_owner_decision(self):
        self.answers = [(0, answer(), "")]
        attempt = self.app.run("T1")
        state, reason, proof = self.state()
        self.assertEqual((state, reason), ("confirmed", None))
        details = proof["details"]
        self.assertEqual((details["head"], details["merge_commit"]), ("a" * 40, "b" * 40))
        self.assertEqual([check["name"] for check in details["checks"]], ["tests", "docs", "ci/legacy"])
        self.assertEqual(json.loads(Path(details["output"]).read_text(encoding="utf-8"))["url"], URL)
        self.assertEqual(details["command"][:3], ["gh", "pr", "view"])
        self.assertFalse(self.app.status("T1")["closed"])
        decision = self.close()
        report = self.app.status("T1")
        self.assertTrue(report["closed"])
        self.assertEqual(report["decisions"][-1]["attempt"], attempt)
        self.assertEqual(decision, report["decisions"][-1]["id"])

    def test_pr_only_card_can_require_a_review_for_high_risk_paths(self):
        self.answers = [(0, answer(), "")]
        task = self.app.task("T1")
        config = Path(task["config"])
        settings = json.loads(config.read_text(encoding="utf-8"))
        settings["risk"] = {"high_paths": ["migrations/**"]}
        config.write_text(json.dumps(settings), encoding="utf-8")
        migrations = Path(task["repo"]) / "migrations"
        migrations.mkdir()
        (migrations / "001.sql").write_text("SELECT 1;", encoding="utf-8")
        self.app.run("T1")
        report = self.app.status("T1")
        self.assertEqual(report["criteria"][0]["state"], "confirmed")
        self.assertEqual(report["risk"]["high_files"], ["migrations/001.sql"])
        with self.assertRaisesRegex(ValueError, "migrations/001.sql"):
            self.close()
        self.assertEqual(self.app.review_stats()["manual"]["high_risk_path"]["checks"], 1)
        self.app.close("T1", "Owner", "Reviewed migration", ["C1"])
        self.assertTrue(self.app.status("T1")["closed"])

    def test_not_ready_prs_block_close_with_reason(self):
        for name, reply, reason in (
            ("red", (0, answer(checks=RED), ""), "CI not green: lint FAILURE"),
            ("open", (0, answer(state="OPEN"), ""), "PR is open, not merged"),
            ("pending", (0, answer(checks=PENDING), ""), "CI not green: e2e IN_PROGRESS"),
            ("no checks", (0, answer(checks=[]), ""), "PR has no CI checks"),
            ("not signed in", (4, "", "To get started with GitHub CLI, please run:  gh auth login"),
             "gh is not signed in"),
            ("gh missing", pr_check.PrError("GitHub CLI (gh) was not found"), "GitHub CLI (gh) was not found"),
        ):
            with self.subTest(name=name):
                self.answers = [reply]
                self.app.run("T1")
                state, _, proof = self.state()
                self.assertEqual(state, "failed")
                self.assertIn(reason, proof["details"]["reason"])
                with self.assertRaisesRegex(ValueError, "Close rejected"):
                    self.close()

    def test_new_head_after_the_check_needs_a_new_check(self):
        self.answers = [(0, answer(), "")]
        self.app.run("T1")
        self.assertEqual(self.state()[0], "confirmed")
        self.answers = [(0, answer(head="c" * 40, merge="d" * 40), "")]
        with self.assertRaisesRegex(ValueError, "Changed on GitHub after the check"):
            self.close()
        state, reason, _ = self.state()
        self.assertEqual(state, "stale")
        self.assertIn("PR head commit aaaaaaaaaaaa → cccccccccccc", reason)
        self.app.run("T1")
        self.assertEqual(self.state()[0], "confirmed")
        self.close()

    def test_ci_turning_bad_on_the_same_commits_blocks_close(self):
        for name, checks, reason in (("red", RED, "CI not green: lint FAILURE"),
                                     ("pending", PENDING, "CI not green: e2e IN_PROGRESS"),
                                     ("no checks", [], "PR has no CI checks")):
            with self.subTest(name=name):
                pr_check._cache.clear()
                self.answers = [(0, answer(), "")]
                self.app.run("T1")
                self.assertEqual(self.state()[0], "confirmed")
                self.answers = [(0, answer(checks=checks), "")]
                with self.assertRaisesRegex(ValueError, "Changed on GitHub after the check"):
                    self.close()
                state, text, _ = self.state()
                self.assertEqual(state, "stale")
                self.assertIn("now: " + reason, text)
                self.assertFalse(self.app.status("T1")["closed"])

    def test_unreadable_pr_at_close_blocks_it(self):
        self.answers = [(0, answer(), "")]
        self.app.run("T1")
        self.answers = [(1, "", "HTTP 502: Bad Gateway")]
        with self.assertRaisesRegex(ValueError, "Could not re-read the PR"):
            self.close()

    def test_brief_rejects_test_and_pr_together_and_bad_reference(self):
        base = {"goal": "x", "repo": "repo", "base": "main", "config": "checks.json", "check": "noop"}
        root = Path(self.app.database).parent
        with self.assertRaisesRegex(ValueError, "either test or pr"):
            self.app.create({**base, "id": "T2", "criteria": [
                {"id": "C1", "label": "x", "test": "t", "pr": URL}]}, root)
        with self.assertRaisesRegex(ValueError, "owner/repo#N"):
            self.app.create({**base, "id": "T3", "criteria": [{"id": "C1", "label": "x", "pr": "app#7"}]}, root)


if __name__ == "__main__":
    unittest.main()
