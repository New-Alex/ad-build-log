"""Integration tests for the executor adapter: real processes, real git worktree."""

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from acceptance import Acceptance  # noqa: E402
import executor  # noqa: E402
import test_acceptance  # noqa: E402

SOURCE = test_acceptance.SOURCE
FAKE = HERE / "fake_codex.py"
MODES = ("fix", "weaken", "turn_failed", "quota", "no_final", "nonzero", "messy", "hang", "grandchild",
         "huge_line", "bad_final")


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="executor probe ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.origin = self.root / "sample clone"
        subprocess.run(["git", "-c", f"safe.directory={SOURCE.as_posix()}", "clone", "-q", "--no-local",
                        str(SOURCE), str(self.origin)], check=True, capture_output=True)
        config = {"checks": {"unit": {"version": "1", "argv": ["{python}", "-B", "-m", "unittest", "-v"],
                                      "cwd": ".", "timeout": 30}},
                  "executors": {mode: {"argv": ["{python}", str(FAKE), mode], "timeout": 30}
                                for mode in MODES}}
        config["executors"]["slow-limit"] = {"argv": ["{python}", str(FAKE), "hang"], "timeout": 2}
        self.config = self.root / "checks.json"
        self.config.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        self.db = self.root / "cards.sqlite"
        app = Acceptance(self.db)
        with closing(app.db):
            app.create({"id": "T-1", "goal": "Zero is 0%", "repo": str(self.origin), "base": "main",
                        "config": str(self.config), "check": "unit",
                        "criteria": [{"id": "C1", "label": "Zero", "test": "test_zero_is_not_missing"},
                                     {"id": "C2", "label": "Whole suite"}]}, self.root)

    def app(self):
        app = Acceptance(self.db, initialize=False)
        self.addCleanup(app.db.close)
        return app

    def run_mode(self, mode, auto_check=True):
        app = self.app()
        prepared = executor.start_run(app, "T-1", mode)
        executor.execute_run(app, prepared, auto_check=auto_check, poll=0.05)
        return app, prepared[0]

    def dummy_run(self, db):
        with db:
            return db.execute("INSERT INTO runs(task,executor,started,status,argv,cwd,exe,prompt) "
                              "VALUES ('T-1','parser','2026-01-01','failed','[]','.','-','')").lastrowid

    def run_row(self, app, run_id):
        return dict(app.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())

    def test_fix_runs_in_worktree_and_panel_checks_itself(self):
        app, run_id = self.run_mode("fix")
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "completed", run["reason"])
        self.assertEqual(run["thread_id"], "fake-thread-fix")
        self.assertEqual(json.loads(run["usage"])["cached_input_tokens"], 800)
        self.assertTrue(run["exe"].lower().endswith(".exe") and run["version"])
        seqs = [row["seq"] for row in executor.events(app, run_id)]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        report = app.status("T-1")
        worktree = Path(report["worktree"]["path"])
        self.assertEqual(report["task"]["repo"], str(worktree))
        self.assertIn("if fraction is None", (worktree / "progress.py").read_text(encoding="utf-8"))
        # The original checkout is untouched.
        self.assertIn("if not fraction", (self.origin / "progress.py").read_text(encoding="utf-8"))
        status = subprocess.run(["git", "-C", str(self.origin), "status", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, "")
        self.assertEqual([c["state"] for c in report["criteria"]], ["confirmed", "confirmed"])
        self.assertEqual(run["check_attempt"], report["attempts"][-1]["id"])
        self.assertIn("criteria tests passed (2 of 2)", report["attempts"][-1]["outcome"])
        proposals = [row["title"] for row in app.db.execute("SELECT title FROM proposals")]
        self.assertTrue(any("0-1" in title for title in proposals), proposals)
        # Remark 1: after the check, a new file is named in the stale reason.
        (worktree / "notes.txt").write_text("x", encoding="utf-8")
        stale = app.status("T-1")["criteria"][0]
        self.assertEqual(stale["state"], "stale")
        self.assertIn("added notes.txt", stale["reason"])

    def test_agent_claim_does_not_beat_weakened_test(self):
        app, run_id = self.run_mode("weaken")
        self.assertEqual(self.run_row(app, run_id)["status"], "completed")
        report = app.status("T-1")
        self.assertEqual(report["criteria"][0]["state"], "protected")
        self.assertIn("tests/test_progress.py", report["criteria"][0]["protected_files"])
        # The attempt outcome speaks about tests only; it must not claim confirmation.
        self.assertNotIn("confirm", report["attempts"][-1]["outcome"])

    def test_outcomes_are_decided_by_protocol(self):
        expected = {"turn_failed": "failed", "quota": "quota", "no_final": "incomplete",
                    "nonzero": "failed", "messy": "completed"}
        for mode, status in expected.items():
            with self.subTest(mode=mode):
                app, run_id = self.run_mode(mode, auto_check=False)
                run = self.run_row(app, run_id)
                self.assertEqual(run["status"], status, run["reason"])
                kinds = [row["type"] for row in executor.events(app, run_id)]
                if mode == "no_final":
                    self.assertIn("protocol_error", kinds)
                if mode == "messy":
                    self.assertIn("unknown", kinds)
                    self.assertIn("protocol errors: 1", run["reason"])
                    long = [e for e in executor.events(app, run_id) if e["type"] == "agent_message"]
                    self.assertTrue(long and long[0]["text"].startswith("Unicode 😀"))
                if mode == "nonzero":
                    self.assertIn("Exit code 3", run["reason"])

    def test_stop_and_blockers_while_running(self):
        app = self.app()
        prepared = executor.start_run(app, "T-1", "hang")
        def work():
            own = Acceptance(self.db, initialize=False)
            with closing(own.db):
                executor.execute_run(own, prepared)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        run_id = prepared[0]
        deadline = time.monotonic() + 15
        while not any(e["type"] == "agent_message" for e in executor.events(app, run_id)):
            self.assertLess(time.monotonic(), deadline, "the first event did not arrive")
            time.sleep(0.1)
        self.assertEqual(self.run_row(app, run_id)["status"], "running")
        with self.assertRaisesRegex(ValueError, "Executor is still running"):
            app.prepare("T-1")
        with self.assertRaisesRegex(ValueError, "Executor is running"):
            executor.start_run(app, "T-1", "fix")
        started = time.monotonic()
        executor.stop_run(app, run_id)
        worker.join(15)
        self.assertFalse(worker.is_alive())
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "stopped", run["reason"])
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNone(app.tree_blocker(app.task("T-1")["repo"]))

    def test_time_limit_and_lingering_children_are_stopped(self):
        app, run_id = self.run_mode("slow-limit", auto_check=False)
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "timeout", run["reason"])
        self.assertIn("stop confirmed", run["reason"])
        app, run_id = self.run_mode("grandchild", auto_check=False)
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "completed")
        self.assertIn("child processes", run["reason"])
        worktrees = self.db.with_name(self.db.name + ".worktrees")
        self.assertTrue((worktrees / "grandchild.alive").exists())
        time.sleep(7)
        self.assertFalse((worktrees / "grandchild.done").exists(), "the grandchild survived the stop")

    def test_line_over_limit_is_reported_and_reading_goes_on(self):
        app, run_id = self.run_mode("huge_line", auto_check=False)
        run = self.run_row(app, run_id)
        rows = executor.events(app, run_id)
        self.assertEqual(run["status"], "completed", run["reason"])
        self.assertIn("protocol errors: 1", run["reason"])
        self.assertTrue(any(e["type"] == "protocol_error" and "longer than" in e["text"] for e in rows))
        self.assertEqual([e["text"] for e in rows if e["type"] == "agent_message"], ["after the long line"])

    def test_reader_handles_split_and_oversized_lines(self):
        app = self.app()
        log = self.root / "split.jsonl"
        log.write_bytes(b"")
        reader, state = executor.Reader(log), executor.RunState()
        run_id = self.dummy_run(app.db)
        event = b'{"type":"turn.started"}\n'
        pieces = [b'{"type":"item.completed","item":{"type":"agent_message","text":"' + b"y" * 700_000,
                  b"y" * 700_000 + b'"}}\n' + event[:5], event[5:]]
        with app.db:
            for piece in pieces:
                with log.open("ab") as stream:
                    stream.write(piece)
                reader.poll(app.db, run_id, state)
            reader.poll(app.db, run_id, state, final=True)
        rows = executor.events(app, run_id)
        self.assertEqual([e["type"] for e in rows], ["protocol_error", "turn.started"])

    def test_malformed_final_is_not_a_success(self):
        app, run_id = self.run_mode("bad_final")
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "incomplete", run["reason"])
        self.assertIsNone(run["check_attempt"])
        self.assertIsNone(run["usage"])
        self.assertTrue(any(e["type"] == "protocol_error" and "usage" in e["text"]
                            for e in executor.events(app, run_id)))
        db = Acceptance(self.db, initialize=False).db
        self.addCleanup(db.close)
        state = executor.RunState()
        parser_run = self.dummy_run(db)
        with db:
            for line in (b'{"type":"turn.completed"}', b'{"type":"turn.failed","error":7}',
                         b'{"type":"item.completed","item":[1]}'):
                executor.consume_line(db, parser_run, state, line)
        self.assertEqual(state.finals, [])
        self.assertEqual(len(state.protocol), 3)

    def test_unknown_executor_changes_nothing(self):
        app = self.app()
        before = app.task("T-1")["repo"]
        with self.assertRaisesRegex(ValueError, "not defined"):
            executor.start_run(app, "T-1", "no-such-executor")
        self.assertEqual(app.task("T-1")["repo"], before)
        self.assertIsNone(app.db.execute("SELECT 1 FROM worktrees").fetchone())
        self.assertIsNone(app.db.execute("SELECT 1 FROM runs").fetchone())
        listed = subprocess.run(["git", "-C", str(self.origin), "worktree", "list", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(listed.count("worktree "), 1)
        self.assertFalse(self.db.with_name(self.db.name + ".worktrees").exists())

    def test_unconfirmed_stop_is_never_a_success(self):
        import process_tree
        real_stop = process_tree.WindowsJob.stop
        process_tree.WindowsJob.stop = lambda job: False
        self.addCleanup(setattr, process_tree.WindowsJob, "stop", real_stop)
        app, run_id = self.run_mode("grandchild")
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "stop_unconfirmed", run["reason"])
        self.assertIsNone(run["check_attempt"])
        with self.assertRaisesRegex(ValueError, "stop not confirmed"):
            executor.start_run(app, "T-1", "fix")
        app.resolve_stop(run_id, "Owner", "Checked the process list", kind="run")
        grace = executor.STOP_GRACE
        executor.STOP_GRACE = 1
        self.addCleanup(setattr, executor, "STOP_GRACE", grace)
        started = time.monotonic()
        app, run_id = self.run_mode("slow-limit")
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "stop_unconfirmed", run["reason"])
        self.assertLess(time.monotonic() - started, 15, "the panel kept polling after a failed stop")


if __name__ == "__main__":
    unittest.main()
