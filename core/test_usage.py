import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import usage  # noqa: E402

CODEX = {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 100}
CLAUDE = {"input_tokens": 2000, "cached_input_tokens": 0, "output_tokens": 50}


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE tasks (id TEXT PRIMARY KEY, config TEXT);
            CREATE TABLE runs (id INTEGER PRIMARY KEY, task TEXT, executor TEXT, status TEXT, usage TEXT);
            CREATE TABLE decisions (id INTEGER PRIMARY KEY, task TEXT);
        """)

    def config(self, executors):
        path = Path(self.folder.name) / f"config-{len(list(Path(self.folder.name).iterdir()))}.json"
        path.write_text(json.dumps({"checks": {}, "executors": executors}), encoding="utf-8")
        return str(path)

    def card(self, task_id, config, runs):
        self.db.execute("INSERT INTO tasks VALUES (?,?)", (task_id, config))
        for executor, status, data in runs:
            self.db.execute("INSERT INTO runs(task,executor,status,usage) VALUES (?,?,?,?)",
                            (task_id, executor, status, json.dumps(data) if data else None))
        return {"id": task_id, "config": config}

    def test_every_run_counts_and_missing_usage_is_shown(self):
        task = self.card("T-1", self.config({"codex": {}}), [
            ("codex", "failed", None), ("codex", "quota", CODEX), ("codex", "completed", CODEX),
            ("codex", "running", CODEX)])
        total = usage.card_usage(self.db, task)["total"]
        self.assertEqual((total["runs"], total["runs_without_usage"]), (3, 1))
        self.assertEqual((total["input_tokens"], total["cached_input_tokens"], total["output_tokens"]),
                         (2000, 1200, 200))
        self.assertIsNone(total["cost"])
        self.assertIn("codex: no prices", total["notes"])
        self.assertIn("1 without usage data", usage.describe(total))

    def test_cost_uses_config_prices_and_cached_rate(self):
        prices = {"input": 2.0, "cached_input": 0.5, "output": 10.0}
        task = self.card("T-1", self.config({"codex": {"prices": prices}}), [("codex", "completed", CODEX)])
        # 400 uncached * 2 + 600 cached * 0.5 + 100 output * 10, per million tokens
        self.assertAlmostEqual(usage.card_usage(self.db, task)["total"]["cost"], 0.0021)

    def test_one_executor_without_prices_drops_the_total_cost(self):
        config = self.config({"codex": {"prices": {"input": 1, "output": 1}}, "claude": {}})
        task = self.card("T-1", config, [("codex", "completed", CODEX), ("claude", "completed", CLAUDE)])
        result = usage.card_usage(self.db, task)
        self.assertIsNone(result["total"]["cost"])
        self.assertAlmostEqual(result["executors"]["codex"]["cost"], 0.0011)
        self.assertEqual(result["executors"]["claude"]["input_tokens"], 2000)

    def test_invalid_prices_are_not_used(self):
        for bad in ({"input": -1, "output": 1}, {"input": "1", "output": 1}, {"input": 1}, {"input": 1, "output": 1, "x": 2}):
            with self.subTest(bad=bad):
                self.db.execute("DELETE FROM tasks")
                self.db.execute("DELETE FROM runs")
                task = self.card("T-1", self.config({"codex": {"prices": bad}}), [("codex", "completed", CODEX)])
                total = usage.card_usage(self.db, task)["total"]
                self.assertIsNone(total["cost"])
                self.assertIn("codex: invalid prices", total["notes"])

    def test_stats_divide_all_usage_by_accepted_cards(self):
        config = self.config({"codex": {"prices": {"input": 1, "cached_input": 1, "output": 1}}})
        self.card("T-1", config, [("codex", "failed", CODEX), ("codex", "completed", CODEX)])
        self.card("T-2", config, [("codex", "completed", CODEX)])
        result = usage.stats(self.db, {"T-1"})
        self.assertEqual((result["cards"], result["accepted"], result["usage"]["runs"]), (2, 1, 3))
        # the accepted card alone: both of its runs, the failed one too
        self.assertEqual(result["per_accepted_card"]["input_tokens"], 2000)
        self.assertAlmostEqual(result["per_accepted_card"]["cost"], 0.0022)
        # plus what the card that was never accepted added on top
        self.assertEqual(result["per_accepted_card_with_not_accepted"]["input_tokens"], 3000)
        self.assertAlmostEqual(result["per_accepted_card_with_not_accepted"]["cost"], 0.0033)
        self.assertEqual(result["not_accepted_usage"]["runs"], 1)
        self.assertEqual(result["not_accepted_share_percent"], 33.3)
        self.assertIn("accepted cards", result["formula"])

    def test_stats_without_accepted_cards_or_prices(self):
        self.card("T-1", self.config({"codex": {}}), [("codex", "completed", CODEX)])
        result = usage.stats(self.db, set())
        self.assertIsNone(result["per_accepted_card"])
        self.assertIsNone(result["per_accepted_card_with_not_accepted"])
        self.assertEqual(result["not_accepted_share_percent"], 100.0)
        self.assertIsNone(result["usage"]["cost"])
        self.assertEqual(result["usage"]["output_tokens"], 100)

    def test_moved_config_is_reported(self):
        task = self.card("T-1", str(Path(self.folder.name) / "missing.json"), [("codex", "completed", CODEX)])
        total = usage.card_usage(self.db, task)["total"]
        self.assertIsNone(total["cost"])
        self.assertTrue(total["notes"][0].startswith("codex: config not readable"))

    def test_infinite_price_is_rejected(self):
        path = Path(self.folder.name) / "huge.json"
        path.write_text('{"checks": {}, "executors": {"codex": {"prices": {"input": 1e400, "output": 1}}}}',
                        encoding="utf-8")
        task = self.card("T-1", str(path), [("codex", "completed", CODEX)])
        total = usage.card_usage(self.db, task)["total"]
        self.assertIsNone(total["cost"])
        self.assertIn("codex: invalid prices", total["notes"])
        self.assertIsNone(usage.stats(self.db, {"T-1"})["usage"]["cost"])

    def test_run_without_usage_from_unpriced_executor_hides_money(self):
        config = self.config({"codex": {"prices": {"input": 1, "output": 1}}, "claude": {}})
        task = self.card("T-1", config, [("codex", "completed", CODEX), ("claude", "failed", None)])
        total = usage.card_usage(self.db, task)["total"]
        self.assertEqual((total["cost"], total["runs_without_usage"]), (None, 1))
        self.assertIn("claude: no prices", total["notes"])

    def test_stats_sum_before_rounding(self):
        one = {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 0}
        config = self.config({"codex": {"prices": {"input": 0.4, "output": 0.4}}})
        self.card("T-1", config, [("codex", "completed", one)])
        self.card("T-2", config, [("codex", "completed", one)])
        self.assertAlmostEqual(usage.stats(self.db, {"T-1", "T-2"})["usage"]["cost"], 0.000001, places=9)


if __name__ == "__main__":
    unittest.main()
