import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from acceptance import Acceptance  # noqa: E402
import agent_log  # noqa: E402


def codex_log(*events):
    return "".join(json.dumps(event) + "\n" for event in events)


CODEX_OK = codex_log(
    {"type": "thread.started", "thread_id": "t-1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "command_execution", "command": "python -m unittest",
                                        "exit_code": 0}},
    {"type": "item.completed", "item": {"type": "agent_message",
                                        "text": "Fixed it.\nPROPOSAL: clamp the fraction"}},
    {"type": "turn.completed", "usage": {"input_tokens": 85390, "cached_input_tokens": 69248,
                                         "output_tokens": 336}},
)
CLAUDE_OK = codex_log(
    {"type": "system", "subtype": "init", "session_id": "s-1"},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Working"}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "Done\nPROPOSAL: add a test",
     "usage": {"input_tokens": 380, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 20,
               "output_tokens": 150}},
)


class AgentLogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        config = self.folder / "checks.json"
        config.write_text(json.dumps({"checks": {}, "executors": {
            "codex": {"prices": {"input": 1.0, "cached_input": 0.1, "output": 5.0}}}}), encoding="utf-8")
        self.app = Acceptance(self.folder / "cards.sqlite")
        self.addCleanup(self.app.db.close)
        for task in ("T-1", "T-2"):
            with self.app.db:
                self.app.db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?)",
                                    (task, "goal", str(self.folder), "0" * 40, str(config), "progress"))

    def log(self, name, text):
        path = self.folder / name
        path.write_bytes(text.encode("utf-8"))
        return path

    def run_row(self, run):
        return self.app.db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()

    def test_codex_log_gives_usage_events_and_proposal(self):
        run = agent_log.attach(self.app, "T-1", self.log("codex.jsonl", CODEX_OK), "codex")
        row = self.run_row(run)
        self.assertEqual((row["status"], row["thread_id"]), ("completed", "t-1"))
        self.assertEqual(json.loads(row["usage"])["cached_input_tokens"], 69248)
        self.assertIn("PROPOSAL", row["final_message"])
        types = [event["type"] for event in agent_log.events(self.app, run)]
        self.assertEqual(types[0], "thread.started")
        self.assertEqual(types[-1], "result")
        proposals = [r["title"] for r in self.app.db.execute("SELECT title FROM proposals WHERE task='T-1'")]
        self.assertEqual(proposals, ["clamp the fraction"])
        # 16 142 uncached * 1 + 69 248 cached * 0.1 + 336 * 5, per million tokens
        self.assertAlmostEqual(self.app.stats()["usage"]["cost"], 0.0247468, places=6)

    def test_claude_log_counts_cache_reads_and_writes(self):
        run = agent_log.attach(self.app, "T-1", self.log("claude.jsonl", CLAUDE_OK), "claude")
        row = self.run_row(run)
        usage = json.loads(row["usage"])
        self.assertEqual((row["status"], row["thread_id"]), ("completed", "s-1"))
        self.assertEqual((usage["input_tokens"], usage["cached_input_tokens"], usage["output_tokens"]),
                         (1200, 800, 150))
        self.assertTrue(row["final_message"].startswith("Done"))

    def test_cut_log_failed_turn_and_quota(self):
        cut = CODEX_OK.rsplit("\n", 2)[0] + "\n" + '{"type": "turn.compl'
        failed = codex_log({"type": "turn.failed", "error": {"message": "tests still fail"}})
        quota = codex_log({"type": "error", "message": "You've hit your usage limit"})
        for name, text, status in (("cut", cut, "incomplete"), ("failed", failed, "failed"),
                                   ("quota", quota, "quota")):
            with self.subTest(name=name):
                run = agent_log.attach(self.app, "T-1", self.log(name + ".jsonl", text), "codex")
                self.assertEqual(self.run_row(run)["status"], status)
        self.assertEqual(self.run_row(1)["reason"],
                         "The log has no final turn.completed event (cut off or still running)")

    def test_garbage_lines_are_skipped_and_reported(self):
        text = "not json\n" + CODEX_OK
        run = agent_log.attach(self.app, "T-1", self.log("noisy.jsonl", text), "codex")
        row = self.run_row(run)
        self.assertEqual(row["status"], "completed")
        self.assertIn("1 unreadable record", row["reason"])

    def test_stats_split_accepted_card_and_dropped_card(self):
        agent_log.attach(self.app, "T-1", self.log("a.jsonl", CODEX_OK), "codex")
        agent_log.attach(self.app, "T-2", self.log("b.jsonl", CODEX_OK), "codex")
        with self.app.db:
            self.app.db.execute("INSERT INTO decisions(task,who,basis,at,fingerprint,attempt) "
                                "VALUES ('T-1','owner','tests','now','x',NULL)")
        stats = self.app.stats()
        self.assertEqual((stats["cards"], stats["accepted"]), (2, 1))
        self.assertEqual(stats["per_accepted_card"]["input_tokens"], 85390)
        self.assertEqual(stats["per_accepted_card_with_not_accepted"]["input_tokens"], 170780)
        self.assertEqual(stats["not_accepted_share_percent"], 50.0)

    def test_wrong_protocol_and_missing_file(self):
        with self.assertRaises(ValueError):
            agent_log.attach(self.app, "T-1", self.log("x.jsonl", CODEX_OK), "gpt")
        with self.assertRaises(OSError):
            agent_log.attach(self.app, "T-1", self.folder / "missing.jsonl", "codex")
        with self.assertRaises(ValueError):
            agent_log.attach(self.app, "T-9", self.log("y.jsonl", CODEX_OK), "codex")


    def runs(self):
        return self.app.db.execute("SELECT COUNT(*) FROM runs WHERE task='T-1'").fetchone()[0]

    def test_same_log_attached_twice_counts_once(self):
        path = self.log("codex.jsonl", CODEX_OK)
        first = agent_log.attach(self.app, "T-1", path, "codex")
        cost = self.app.stats()["usage"]["cost"]
        self.assertEqual(agent_log.attach(self.app, "T-1", path, "codex"), first)
        copy = self.log("copy.jsonl", CODEX_OK)
        self.assertEqual(agent_log.attach(self.app, "T-1", copy, "codex"), first)
        self.assertEqual((self.runs(), self.app.stats()["usage"]["cost"]), (1, cost))
        proposals = self.app.db.execute("SELECT COUNT(*) FROM proposals WHERE task='T-1'").fetchone()[0]
        self.assertEqual(proposals, 1)

    def test_run_recorded_by_the_old_executor_is_not_counted_again(self):
        with self.app.db:
            self.app.db.execute("""
                INSERT INTO runs(task,executor,started,finished,status,reason,argv,cwd,exe,thread_id,
                                 usage,final_message,stdout,prompt)
                VALUES ('T-1','codex','x','x','completed',NULL,'["codex"]','.','codex.exe','t-1',?,
                        'Fixed it.','run.stdout','prompt')
                """, (json.dumps({"input_tokens": 85390, "cached_input_tokens": 69248, "output_tokens": 336}),))
        agent_log.attach(self.app, "T-1", self.log("codex.jsonl", CODEX_OK), "codex")
        self.assertEqual(self.runs(), 1)

    def test_log_attached_mid_run_is_updated_by_the_full_log(self):
        cut = CODEX_OK.splitlines(keepends=True)[:3]
        first = agent_log.attach(self.app, "T-1", self.log("live.jsonl", "".join(cut)), "codex")
        self.assertEqual(self.run_row(first)["status"], "incomplete")
        again = agent_log.attach(self.app, "T-1", self.log("live.jsonl", CODEX_OK), "codex")
        row = self.run_row(again)
        self.assertEqual((again, row["status"], self.runs()), (first, "completed", 1))
        self.assertEqual(json.loads(row["usage"])["input_tokens"], 85390)
        self.assertEqual(agent_log.events(self.app, first)[-1]["text"], "Result: completed")

    def test_different_runs_are_both_counted(self):
        other = CODEX_OK.replace('"t-1"', '"t-2"')
        agent_log.attach(self.app, "T-1", self.log("a.jsonl", CODEX_OK), "codex")
        agent_log.attach(self.app, "T-1", self.log("b.jsonl", other), "codex")
        self.assertEqual(self.runs(), 2)

    def test_claude_rate_limit_then_success_is_completed(self):
        recovered = codex_log(
            {"type": "system", "subtype": "init", "session_id": "s-2"},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "Done",
             "usage": {"input_tokens": 10, "output_tokens": 5}},
        )
        run = agent_log.attach(self.app, "T-1", self.log("recovered.jsonl", recovered), "claude")
        self.assertEqual(self.run_row(run)["status"], "completed")
        self.assertIn("claude.diagnostic", [e["type"] for e in agent_log.events(self.app, run)])
        exhausted = codex_log(
            {"type": "system", "subtype": "init", "session_id": "s-3"},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
            {"type": "result", "subtype": "error_during_execution", "is_error": True,
             "usage": {"input_tokens": 10, "output_tokens": 0}},
        )
        run = agent_log.attach(self.app, "T-1", self.log("exhausted.jsonl", exhausted), "claude")
        self.assertEqual(self.run_row(run)["status"], "quota")


    def test_two_logs_of_one_session_with_equal_usage_are_two_runs(self):
        resumed = CODEX_OK.replace("Fixed it.", "Fixed the second bug.")
        agent_log.attach(self.app, "T-1", self.log("first.jsonl", CODEX_OK), "codex")
        agent_log.attach(self.app, "T-1", self.log("second.jsonl", resumed), "codex")
        self.assertEqual(self.runs(), 2)

    def test_partial_log_that_ends_in_an_error_becomes_failed(self):
        cut = "".join(CODEX_OK.splitlines(keepends=True)[:3])
        path = self.log("live.jsonl", cut)
        first = agent_log.attach(self.app, "T-1", path, "codex")
        self.assertEqual(self.run_row(first)["status"], "incomplete")
        path.write_bytes((cut + codex_log({"type": "turn.failed", "error": {"message": "boom"}})).encode())
        again = agent_log.attach(self.app, "T-1", path, "codex")
        self.assertEqual((again, self.run_row(again)["status"], self.runs()), (first, "failed", 1))


    def test_wrong_format_is_fixed_by_attaching_again(self):
        path = self.log("claude.jsonl", CLAUDE_OK)
        first = agent_log.attach(self.app, "T-1", path, "codex")
        self.assertNotEqual(self.run_row(first)["status"], "completed")
        again = agent_log.attach(self.app, "T-1", path, "claude")
        row = self.run_row(again)
        self.assertEqual((again, row["status"], row["executor"], self.runs()), (first, "completed", "claude", 1))
        self.assertEqual(json.loads(row["usage"])["output_tokens"], 150)
        self.assertEqual(agent_log.attach(self.app, "T-1", path, "claude"), first)


if __name__ == "__main__":
    unittest.main()
