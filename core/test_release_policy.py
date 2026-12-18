"""Exercise policy, budgets and grouped reports at the card boundary."""

import csv
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from acceptance import Acceptance, git
import agent_log
import budget
import cost_report
from example import make_example
import log_follow
import openrouter_usage


class ReleasePolicyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = make_example.build(self.root / "sample repo")
        self.db = self.root / "cards.sqlite"
        self.config = self.root / "checks.json"
        self.checks = {"checks": {"progress": {"version": "1", "cwd": ".", "timeout": 60,
                                              "argv": ["{python}", "-B", "-m", "unittest", "-v"]}}}
        self.save_config()
        self.app = Acceptance(self.db)
        self.addCleanup(self.app.db.close)

    def save_config(self):
        self.config.write_text(json.dumps(self.checks), encoding="utf-8")

    def create(self, name="T", **fields):
        brief = {"id": name, "goal": "Sample", "repo": str(self.repo), "base": "main",
                 "config": str(self.config), "check": "progress",
                 "criteria": [{"id": "C1", "label": "Suite"}], **fields}
        return self.app.create(brief, self.root)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "ad_build_log", "--db", str(self.db), *args],
                              capture_output=True, check=False)

    def attach(self, name, protocol, payload, file=None):
        path = self.root / (file or name + ".json")
        path.write_text(json.dumps(payload), encoding="utf-8")
        return agent_log.attach(self.app, name, path, protocol)

    def test_policy_refuses_failed_tests_outside_the_criteria(self):
        self.create(risk={"default": "low", "low_paths": ["*.md"]},
                    criteria=[{"id": "C1", "label": "Existing behavior",
                               "test": "test_missing_value", "must_fail_on_base": False}])
        (self.repo / "README.md").write_text("Changed docs\n", encoding="utf-8")
        self.app.run("T")
        report = self.app.status("T")
        self.assertEqual(report["attempts"][-1]["exit_code"], 1)
        self.assertEqual(report["criteria"][0]["state"], "confirmed")
        self.assertFalse(report["risk"]["ready"])
        from investigation import view
        investigation = view(self.app, report)
        self.assertFalse(investigation["clean"])
        self.assertTrue(any(row["rule"] == "suite" for row in investigation["findings"]))
        self.assertEqual(report["risk"]["run_failures"], [
            "tests.test_progress.ProgressLabelTests.test_zero_is_not_missing"
        ])
        result = self.cli("close", "T", "--who", "owner", "--by-policy")
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"Not ready by policy: 1 test failed in the last run", result.stderr)
        self.assertIn(b"test_zero_is_not_missing", result.stderr)
        self.assertEqual(self.app.review_stats()["manual"]["run_failures"]["checks"], 1)
        manual = self.cli("close", "T", "--who", "owner", "--basis", "Reviewed unrelated failure")
        self.assertEqual(manual.returncode, 0, manual.stderr)
        self.assertTrue(self.app.status("T")["closed"])
        self.assertEqual(self.app.review_stats()["manual"]["run_failures"]["accepted_manually"], 1)

    def test_exceeded_budget_and_incomplete_log_block_only_policy(self):
        git(self.repo, "switch", "fix")
        for card, budget_limit, usage, expected in (
            ("budget", 5, {"input_tokens": 6, "output_tokens": 1}, "card budget exceeded"),
            ("cut", 100, None, "incomplete agent log"),
        ):
            with self.subTest(card=card):
                self.create(card, base="fix", budget={"tokens": budget_limit},
                            risk={"default": "low", "low_paths": ["*.md"]})
                self.app.run(card)
                self.assertTrue(self.app.status(card)["risk"]["ready"])
                path = self.root / (card + ".jsonl")
                events = [{"type": "thread.started", "thread_id": card}, {"type": "turn.started"}]
                if usage:
                    events.append({"type": "turn.completed", "usage": usage})
                path.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf8")
                agent_log.attach(self.app, card, path, "codex")
                why = self.cli("why", card)
                self.assertIn(expected.encode(), why.stdout)
                result = self.cli("close", card, "--who", "Owner", "--by-policy")
                self.assertEqual(result.returncode, 2)
                self.assertIn(expected.encode(), result.stderr)
                self.app.close(card, "Owner", "Reviewed the warning")
                self.assertTrue(self.app.status(card)["closed"])

    def test_junit_failures_and_errors_block_policy_even_with_exit_zero(self):
        def configure(cases):
            report = '<testsuite tests="4">' + cases + '</testsuite>'
            write_report = "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(" + repr(report) + ")"
            self.checks["checks"]["progress"].update(
                report="junit", argv=["{python}", "-B", "-c", write_report, "{report}"])
            self.save_config()

        def case(name, outcome=""):
            return f'<testcase classname="sample" name="{name}">{outcome}</testcase>'

        clean = case("test_ok") + case("test_skip", "<skipped/>") + case("test_xfail", '<skipped type="pytest.xfail"/>')
        configure(clean + case("test_other"))
        git(self.repo, "switch", "fix")
        self.create("SKIPS", base="fix", risk={"default": "low", "low_paths": ["*.md"]},
                    criteria=[{"id": "C1", "label": "Existing behavior",
                               "test": "test_ok", "must_fail_on_base": False}])
        self.app.run("SKIPS")
        self.assertTrue(self.app.status("SKIPS")["risk"]["ready"])
        broken = (case("test_ok") + case("test_fail", "<failure/>") +
                  case("test_error", "<error/>") + case("test_skip", "<skipped/>"))
        configure(broken)
        self.create("BROKEN", base="fix", risk={"default": "low", "low_paths": ["*.md"]},
                    criteria=[{"id": "C1", "label": "Existing behavior",
                               "test": "test_ok", "must_fail_on_base": False}])
        self.app.run("BROKEN")
        status = self.app.status("BROKEN")
        self.assertEqual(status["attempts"][-1]["exit_code"], 0)
        self.assertEqual(status["criteria"][0]["state"], "confirmed")
        self.assertFalse(status["risk"]["ready"])
        self.assertEqual(status["risk"]["run_failures"], ["sample.test_error", "sample.test_fail"])
        self.assertEqual(self.app.review_stats()["manual"]["run_failures"]["checks"], 1)

    def test_legacy_attempt_uses_saved_failure_names_without_rechecking(self):
        self.create(risk={"default": "low", "low_paths": ["*.md"]},
                    criteria=[{"id": "C1", "label": "Existing behavior",
                               "test": "test_missing_value", "must_fail_on_base": False}])
        attempt = self.app.run("T")
        with self.app.db:
            self.app.db.execute("UPDATE test_comparisons SET details=json_remove(details,'$.run_failures') WHERE attempt=?",
                                (attempt,))
        status = self.app.status("T")
        self.assertFalse(status["risk"]["ready"])
        self.assertIn("test_zero_is_not_missing", status["risk"]["policy_blocker"])
        self.assertEqual(len(status["attempts"]), 1)

    def test_high_criterion_must_be_reviewed_even_when_confirmed(self):
        self.create(criteria=[{"id": "C1", "label": "Suite", "risk": "high"}])
        git(self.repo, "switch", "fix")
        self.app.run("T")
        status = self.app.status("T")
        self.assertEqual(status["criteria"][0]["state"], "confirmed")
        rejected = self.cli("close", "T", "--who", "owner", "--basis", "Checked")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn(b"High risk: owner review required", rejected.stderr)
        self.assertEqual(self.cli("close", "T", "--who", "owner", "--basis", "Checked", "--manual", "C1").returncode, 0)
        self.assertTrue(self.app.status("T")["closed"])
        self.assertEqual(self.app.review_stats()["manual"]["high_risk_criterion"]["accepted_manually"], 1)

    def test_high_paths_override_low_and_policy_includes_owner_snapshot(self):
        git(self.repo, "switch", "fix")
        self.create("LOW", base="fix", risk={"default": "low", "low_paths": ["*.md"]},
                    criteria=[{"id": "C1", "label": "Working baseline test",
                               "test": "test_missing_value", "must_fail_on_base": False}])
        readme = self.repo / "README.md"
        readme.write_text("Changed docs\n", encoding="utf-8")
        self.app.run("LOW")
        self.assertTrue(self.app.status("LOW")["risk"]["ready"])
        self.assertEqual(self.cli("close", "LOW", "--who", "owner", "--by-policy").returncode, 0)
        decision = self.app.status("LOW")["decisions"][0]
        self.assertEqual(decision["basis"], "promotion policy: low risk")
        self.assertEqual(decision["risk"]["criteria"]["C1"]["level"], "low")
        self.create("HIGH", risk={"default": "low", "low_paths": ["*"], "high_paths": ["migrations/**"]})
        git(self.repo, "switch", "fix")
        migrations = self.repo / "migrations"
        migrations.mkdir()
        (migrations / "004.sql").write_text("SELECT 1;\n", encoding="utf-8")
        self.app.run("HIGH")
        status = self.app.status("HIGH")
        self.assertEqual(status["risk"]["high_files"], ["migrations/004.sql"])
        self.assertFalse(status["risk"]["ready"])
        self.assertEqual(self.app.review_stats()["manual"]["high_risk_path"]["checks"], 1)
        self.assertEqual(self.cli("close", "HIGH", "--who", "owner", "--by-policy").returncode, 2)
        self.assertEqual(self.cli("close", "LOW", "--who", "owner", "--by-policy").returncode, 2)

    def test_config_policy_change_makes_prior_evidence_stale_and_rejects_invalid_rules(self):
        self.create()
        git(self.repo, "switch", "fix")
        self.app.run("T")
        self.assertEqual(self.app.status("T")["criteria"][0]["state"], "confirmed")
        self.checks["risk"] = {"default": "high"}
        self.save_config()
        self.assertEqual(self.app.status("T")["criteria"][0]["state"], "stale")
        for value in ({"default": "critical"}, {"high_paths": ["../secret"]}, {"low_paths": "[bad"}, {"unknown": []}):
            with self.subTest(risk=value), self.assertRaises(ValueError):
                self.create("BAD", risk=value)

    def test_budget_crossings_once_with_live_tokens_and_exact_usd(self):
        self.checks["executors"] = {"codex": {"prices": {"input": 2, "cached_input": 1, "output": 5}}}
        self.save_config()
        self.create(budget={"usd": "2.00", "tokens": 100, "warn_at": 0.8})
        path = self.root / "log.jsonl"
        path.touch()
        run, owner = log_follow.start(self.app, "T", path, "codex")
        watcher = log_follow.Follower(self.app, "T", run, owner)
        expected = [(70, "ok"), (85, "warning"), (111, "exceeded")]
        previous = 0
        for spent, state in expected:
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "turn.completed",
                                         "usage": {"input_tokens": spent - previous, "output_tokens": 0}}) + "\n")
            watcher.step()
            watcher.step()
            status = self.app.status("T")
            self.assertEqual(status["budget"]["state"], state)
            previous = spent
        events = budget.events(self.app.db, "T")
        self.assertEqual([row["state"] for row in events], ["warning", "exceeded"])
        self.assertEqual(status["budget"]["amounts"], {"USD": "0.000222"})
        self.attach("T", "provider-api", {"provider": "Example", "response": {"id": "eur", "model": "sample",
                    "usage": {"input_tokens": 10, "output_tokens": 2}},
                    "charge": {"currency": "EUR", "amount": "0.400"}}, "eur.json")
        self.assertEqual(self.app.status("T")["budget"]["amounts"], {"EUR": "0.400", "USD": "0.000222"})
        path.write_text("rewritten\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "rewritten"):
            watcher.step()
        self.assertEqual(budget.events(self.app.db, "T"), events)

    def test_receipt_without_counts_does_not_double_budget_or_grouped_spend(self):
        self.checks["executors"] = {"claude": {"prices": {"input": 1, "output": 1}}}
        self.save_config()
        self.create(budget={"usd": "1.0"})
        log = self.root / "claude.jsonl"
        generation = "gen-budget-summary00"
        events = [{"type": "system", "subtype": "init", "session_id": "one"},
                  {"type": "assistant", "request_id": generation, "message": {"id": "m", "content": []}},
                  {"type": "result", "subtype": "success", "is_error": False, "result": "Done",
                   "usage": {"input_tokens": 600000, "output_tokens": 0}}]
        log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        agent_log.attach(self.app, "T", log, "claude")
        receipt = self.root / "receipt.json"
        receipt.write_text(json.dumps({"id": generation, "model": "model", "total_cost": 0.6}), encoding="utf-8")
        openrouter_usage.attach(self.app.db, "T", receipt)
        status = self.app.status("T")
        self.assertEqual(status["budget"]["amounts"], {"USD": "0.6"})
        self.assertEqual(status["budget"]["state"], "ok")
        self.assertEqual(status["budget_events"], [])
        self.assertEqual(cost_report.report(self.app.db, "executor")["rows"][0]["observed_usage"]["amounts"],
                         {"USD": "0.6"})

    def test_budget_keeps_migrated_multi_currency_amounts(self):
        self.create(budget={"usd": "2.0"})
        run = self.attach("T", "provider-api", [
            {"provider": "First", "response": {"id": "x", "model": "x", "usage": {"input_tokens": 7, "output_tokens": 2}},
             "charge": {"amount": "0.1", "currency": "USD"}},
            {"provider": "Second", "response": {"id": "y", "model": "y", "usage": {"input_tokens": 3, "output_tokens": 2}},
             "charge": {"amount": "0.3", "currency": "EUR"}}])
        expected = self.app.status("T")["budget"]
        with self.app.db:
            self.app.db.execute("""UPDATE usage_requests SET source='legacy-request',charge_amount=NULL,
                                   charge_currency=NULL,model=NULL,input=NULL,output=NULL
                                   WHERE run=? AND provider!='@run'""", (run,))
        migrated = self.app.status("T")["budget"]
        self.assertEqual(migrated["amounts"], {"USD": "0.1", "EUR": "0.3"})
        self.assertEqual(migrated, expected)

    def test_cost_exports_preserve_fractional_average_tokens(self):
        for card in ("A", "B"):
            self.create(card)
        self.attach("A", "provider-api", {"provider": "Example", "response": {
            "id": "large-odd-count", "model": "sample",
            "usage": {"input_tokens": 159433, "output_tokens": 3}}})
        with self.app.db:
            self.app.db.executemany("""INSERT INTO decisions(task,who,basis,at,fingerprint)
                                    VALUES (?,'owner','test','2026-12-12T12:00:00+00:00','sample')""",
                                    [("A",), ("B",)])
        flags = ("stats", "--by", "day", "--since", "2026-12-12", "--until", "2026-12-12")
        raw = self.cli(*flags)
        self.assertEqual(raw.returncode, 0, raw.stderr)
        row = json.loads(raw.stdout)["rows"][0]
        self.assertEqual(row["per_accepted_card"]["tokens"]["input_tokens"], "79716.5")
        export = self.cli(*flags, "--format", "csv")
        self.assertEqual(export.returncode, 0, export.stderr)
        csv_row = next(csv.DictReader(io.StringIO(export.stdout.decode())))
        self.assertEqual(csv_row["per_accepted_card_input_tokens"], "79716.5")
        self.assertEqual(csv_row["accepted_input_tokens"], "159433")

    def test_cost_sql_groups_utc_and_csv_preserve_currencies(self):
        for card in ("A", "B", "C"):
            self.create(card)
        for index, (card, model, provider, curr, amount) in enumerate((
                ("A", "m1", "First", "USD", "0.21"), ("A", "m2", "Second", "EUR", "0.40"),
                ("B", "m1", "First", "USD", "0.31"), ("C", "m2", "Second", None, None))):
            row = {"response": {"id": f"req-{index}", "model": model, "usage": {
                "input_tokens": 20 + index, "output_tokens": 3}}, "provider": provider}
            if curr:
                row["charge"] = {"currency": curr, "amount": amount}
            self.attach(card, "provider-api", row, f"{index}.json")
        with self.app.db:
            self.app.db.execute("""UPDATE usage_requests SET observed_at='2026-12-07T23:30:00-01:00'
                                   WHERE provider!='@run'""")
            self.app.db.executemany("""INSERT INTO decisions(task,who,basis,at,fingerprint)
                                    VALUES (?,'owner','test',?,'sample')""",
                                    [("A", "2026-12-08T00:30:00+00:00"), ("B", "2026-12-09T00:00:00+00:00")])
        db = self.app.db
        for dimension, column in (("provider", "provider_label"), ("model", "model")):
            result = cost_report.report(db, dimension, "2026-12-08", "2026-12-09")
            sql = dict(db.execute(f"SELECT {column},sum(input) FROM usage_requests WHERE provider!='@run' GROUP BY {column}"))
            self.assertEqual({row["group"]: row["observed_usage"]["tokens"]["input_tokens"] for row in result["rows"]}, sql)
        daily = cost_report.report(db, "day", "2026-12-08", "2026-12-09")
        first, second = daily["rows"]
        self.assertEqual((first["accepted_cards"], second["accepted_cards"]), (1, 1))
        self.assertEqual(first["accepted_usage"]["amounts"], {"USD": "0.21", "EUR": "0.40"})
        self.assertEqual(first["observed_usage"]["amounts"], {"USD": "0.52", "EUR": "0.40"})
        self.assertEqual(first["observed_usage"]["not_reported"], 1)
        self.assertEqual(first["unresolved_usage"]["tokens"]["input_tokens"], 23)
        self.assertEqual(cost_report.report(db, "day", "2026-12-10")["rows"], [])
        cli = self.cli("stats", "--by", "day", "--since", "2026-12-08", "--until", "2026-12-09", "--format", "csv")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(cli.stdout, cost_report.as_csv(daily).encode())
        self.assertEqual({row["currency"] for row in csv.DictReader(io.StringIO(cli.stdout.decode()))}, {"EUR", "USD"})
