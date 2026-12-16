import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from acceptance import Acceptance
from card_guidance import explain
from certificate import export
from example import make_example


class ReviewReasonTests(unittest.TestCase):
    def test_real_git_review_categories_dates_and_manual_decision(self):
        folder = TemporaryDirectory(prefix="review reasons ")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        repo = make_example.build(root / "sample")
        config = root / "checks.json"
        db = root / "cards.sqlite"
        app = Acceptance(db)
        self.addCleanup(app.db.close)
        subprocess.run(["git", "-C", str(repo), "switch", "fix"], check=True, capture_output=True)
        tests = repo / "tests/test_progress.py"
        original = tests.read_text(encoding="utf-8")
        omitted = repo / "tests/test_list.py"
        # Establish a base-only test module so deletion takes it out of the inventory.
        subprocess.run(["git", "-C", str(repo), "switch", "main"], check=True, capture_output=True)
        omitted.write_text("import unittest\nclass Old(unittest.TestCase):\n    def test_old(self): pass\n",
                           encoding="utf-8")
        for command in (["add", str(omitted)], ["commit", "-m", "Record a base test"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Sample", "-c",
                            "user.email=sample@example.invalid", *command], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "switch", "fix"], check=True, capture_output=True)
        checked_test = {"id": "C1", "label": "Zero has a label", "test": "test_zero_is_not_missing"}

        def check(card, revision=original, argv=None, timeout=30, base="main"):
            tests.write_text(revision, encoding="utf-8")
            config.write_text(json.dumps({"checks": {"progress": {
                "version": "1", "cwd": ".", "timeout": timeout,
                "argv": argv or ["{python}", "-B", "-m", "unittest", "-v"],
            }}}), encoding="utf-8")
            app.create({"id": card, "goal": "Show 0%", "repo": str(repo), "base": base,
                        "config": str(config), "check": "progress", "criteria": [checked_test]}, root)
            attempt = app.run(card)
            row = app.db.execute("SELECT status FROM attempts WHERE id=?", (attempt,)).fetchone()
            self.assertEqual(row["status"], "completed")
            return attempt

        check("MISSING")
        base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "main^"], text=True).strip()
        check("CHANGED", original + "\n# Reviewed test change\n", base=base)
        subprocess.run([sys.executable, "-B", "-m", "ad_build_log", "--db", str(db),
                        "close", "CHANGED", "--who", "Owner", "--basis", "Reviewed the change",
                        "--manual", "C1"], check=True, capture_output=True)
        check("SKIPPED", original.replace("    def test_full(", '    @unittest.skip("Later")\n    def test_full('),
              base=base)
        check("WEAK", original.replace('self.assertEqual(progress_label(0.0), "0%")',
              'self.assertIn(progress_label(0.0), ("0%", "no data"))'), base=base)
        runner = ("import runpy,time; from progress import progress_label; "
                  "time.sleep(20) if progress_label(0.0)!='0%' "
                  "else runpy.run_module('unittest',run_name='__main__')")
        check("TIMEOUT", argv=["{python}", "-B", "-c", runner, "-v"], timeout=3, base=base)
        report = app.status("TIMEOUT")
        reason = report["criteria"][0]["reason"]
        self.assertEqual([row["reason"] for row in explain(report)["reasons"]], [reason])
        self.assertEqual(export(app, "TIMEOUT")["criteria"][0]["reason"], reason)
        result = app.stats(since="2000-01-01", until="2099-12-31")["review_reasons"]
        for category, cards in {
            "test_files_changed": {"CHANGED", "MISSING", "SKIPPED"},
            "tests_missing": {"MISSING"},
            "tests_skipped": {"SKIPPED"},
            "base_unavailable": {"TIMEOUT"},
            "base_list_unavailable": {"TIMEOUT"},
        }.items():
            row = result["manual"][category]
            self.assertEqual((row["cards"], row["checks"]), (len(cards), len(cards)))
            self.assertEqual(set(row["example_cards"]), cards)
            self.assertEqual(row["accepted_manually"], int(category == "test_files_changed"))
        self.assertEqual(result["failures"]["test_passes_on_base"]["example_cards"], ["WEAK"])
        empty = app.review_stats(since="2099-01-01")
        self.assertEqual((empty["manual"], empty["failures"]), ({}, {}))
        with self.assertRaisesRegex(ValueError, "start date"):
            app.review_stats(since="2099-01-01", until="2000-01-01")

        with (repo / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            stream.write("\ntests/notes.txt\n")
        check("LATE", base=base)
        (repo / "tests/notes.txt").write_text("Changed during review", encoding="utf-8")
        app.close("LATE", "Owner", "Reviewed ignored notes", manual=["C1"])
        changed = app.review_stats()["manual"]["test_files_changed"]
        self.assertEqual((changed["cards"], changed["checks"], changed["accepted_manually"]), (4, 3, 2))
