"""Integration tests for the executor adapter: real processes, real git worktree."""

from contextlib import closing
from unittest.mock import patch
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
    protocol = "codex"
    fake = FAKE
    terminal_event = b'{"type":"turn.started"}\n'
    terminal_type = "turn.started"
    malformed_events = (b'{"type":"turn.completed"}', b'{"type":"turn.failed","error":7}',
                        b'{"type":"item.completed","item":[1]}')

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="executor probe ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.origin = self.root / "sample clone"
        subprocess.run(["git", "-c", f"safe.directory={SOURCE.as_posix()}", "clone", "-q", "--no-local",
                        str(SOURCE), str(self.origin)], check=True, capture_output=True)
        config = {"checks": {"unit": {"version": "1", "argv": ["{python}", "-B", "-m", "unittest", "-v"],
                                      "cwd": ".", "timeout": 30}},
                  "executors": {mode: {"argv": ["{python}", str(self.fake), mode], "timeout": 30,
                                       "protocol": self.protocol}
                                for mode in MODES}}
        config["executors"]["slow-limit"] = {
            "argv": ["{python}", str(self.fake), "hang"], "timeout": 2, "protocol": self.protocol
        }
        if self.protocol == "claude":
            config["executors"]["claude"] = {"argv": ["{python}", str(self.fake), "fix"], "timeout": 30}
            config["executors"]["auth"] = {"argv": ["{python}", str(self.fake), "auth"],
                                           "timeout": 30, "protocol": self.protocol}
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
        app, run_id = self.run_mode("claude" if self.protocol == "claude" else "fix")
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
        self.assertEqual(len(proposals), 1, proposals)
        self.assertIn("0-1", proposals[0])
        spent = report["usage"]["total"]
        self.assertEqual((spent["runs"], spent["input_tokens"], spent["cached_input_tokens"],
                          spent["output_tokens"], spent["cost"]), (1, 1200, 800, 150, None))
        self.assertIn("Agent usage: 1 run · input 1,200 (cached 800) · output 150",
                      app.summary("T-1", save=False)["body"])
        self.assertEqual(app.stats()["accepted"], 0)
        if self.protocol == "claude":
            self.assertEqual(json.loads(run["usage"])["uncached_input_tokens"], 380)
            self.assertEqual(json.loads(run["usage"])["input_tokens"], 1200)
            self.assertEqual(run["final_message"], "Fixed the zero label.\nPROPOSAL: limit the fraction to 0-1")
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
        if self.protocol == "claude":
            expected["auth"] = "auth"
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
        with self.assertRaisesRegex(ValueError, "active"):
            app.cleanup("T-1")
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
        app, run_id = self.run_mode("grandchild")
        run = self.run_row(app, run_id)
        self.assertEqual(run["status"], "lingering")
        self.assertIsNone(run["check_attempt"])
        self.assertEqual(app.status("T-1")["attempts"], [])
        self.assertIn("child processes", run["reason"])
        worktrees = self.db.with_name(self.db.name + ".worktrees")
        self.assertTrue((worktrees / "grandchild.alive").exists())
        time.sleep(7)
        self.assertFalse((worktrees / "grandchild.done").exists(), "the grandchild survived the stop")

    def test_stop_requested_during_exit_grace_is_honored(self):
        from process_tree import WindowsJob

        app = self.app()
        prepared = executor.start_run(app, "T-1", "grandchild")
        grace_entered = threading.Event()
        release = threading.Event()
        original = WindowsJob.wait_empty

        def wait_empty(job, timeout):
            if timeout == executor.EXIT_GRACE:
                grace_entered.set()
                if not release.wait(10):
                    raise TimeoutError("The stop request did not finish")
            return original(job, timeout)

        def work():
            own = Acceptance(self.db, initialize=False)
            with closing(own.db):
                executor.execute_run(own, prepared)

        worker = threading.Thread(target=work)
        with patch.object(WindowsJob, "wait_empty", wait_empty):
            worker.start()
            try:
                self.assertTrue(grace_entered.wait(15))
                executor.stop_run(app, prepared[0])
            finally:
                release.set()
                worker.join(20)
        self.assertFalse(worker.is_alive())
        run = self.run_row(app, prepared[0])
        self.assertEqual(run["status"], "stopped", run["reason"])
        self.assertIsNone(run["check_attempt"])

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
        reader, state = executor.Reader(log), executor.RunState(self.protocol)
        run_id = self.dummy_run(app.db)
        event = self.terminal_event
        pieces = [b'{"type":"item.completed","item":{"type":"agent_message","text":"' + b"y" * 700_000,
                  b"y" * 700_000 + b'"}}\n' + event[:5], event[5:]]
        with app.db:
            for piece in pieces:
                with log.open("ab") as stream:
                    stream.write(piece)
                reader.poll(app.db, run_id, state)
            reader.poll(app.db, run_id, state, final=True)
        rows = executor.events(app, run_id)
        self.assertEqual([e["type"] for e in rows], ["protocol_error", self.terminal_type])

    def test_cleanup_keeps_the_accepted_commit_and_card_history(self):
        app, run_id = self.run_mode("fix")
        report = app.status("T-1")
        path = Path(report["worktree"]["path"])
        branch = report["worktree"]["branch"]

        def git(*args, folder=path):
            return subprocess.run(["git", *args], cwd=folder, check=True,
                                  capture_output=True, text=True).stdout

        with self.assertRaisesRegex(ValueError, "Close the card"):
            app.cleanup("T-1")
        app.close("T-1", "Owner", "Reviewed")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            app.cleanup("T-1")
        git("add", "progress.py")
        git("-c", "user.name=Example", "-c", "user.email=example@example.invalid",
            "commit", "-m", "Fix the sample")
        app.run("T-1")
        decision = app.close("T-1", "Owner", "Reviewed the commit")
        (path / "__pycache__").mkdir(exist_ok=True)
        ignored = path / "__pycache__" / "local.txt"
        ignored.write_text("Keep this file", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "ignored files"):
            app.cleanup("T-1")
        ignored.unlink()
        git("update-index", "--assume-unchanged", "progress.py")
        with self.assertRaisesRegex(ValueError, "configured to skip"):
            app.cleanup("T-1")
        git("update-index", "--no-assume-unchanged", "progress.py")
        pending = app.prepare("T-1")
        with self.assertRaisesRegex(ValueError, "active"):
            app.cleanup("T-1")
        app.execute(pending)
        decision = app.close("T-1", "Owner", "Reviewed the completed check")
        head = git("rev-parse", "HEAD").strip()
        git("worktree", "lock", str(path), folder=self.origin)
        with self.assertRaises(subprocess.CalledProcessError):
            app.cleanup("T-1")
        self.assertIsNone(app.status("T-1")["cleanup"])
        git("worktree", "unlock", str(path), folder=self.origin)
        command = [sys.executable, "-B", "-m", "ad_build_log", "--db", str(self.db),
                   "cleanup", "T-1"]
        result = subprocess.run(command, cwd=HERE.parent, check=True, capture_output=True, text=True)
        self.assertIn("Worktree removed", result.stdout)
        archived = app.status("T-1")
        self.assertFalse(path.exists())
        self.assertNotIn(branch, git("worktree", "list", "--porcelain", folder=self.origin))
        self.assertNotIn(branch, git("branch", "--list", branch, folder=self.origin))
        self.assertEqual(git("rev-parse", archived["cleanup"]["archive_ref"], folder=self.origin).strip(), head)
        self.assertEqual(app.cleanup("T-1"), archived["cleanup"]["finished"])
        self.assertEqual(app.close("T-1", "Owner", "Reviewed"), decision)
        self.assertEqual(archived["runs"][0]["id"], run_id)
        self.assertIn(head, app.summary("T-1"))
        with self.assertRaisesRegex(ValueError, "no active worktree"):
            app.prepare("T-1")
        with self.assertRaisesRegex(ValueError, "no active worktree"):
            executor.start_run(app, "T-1", "fix")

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
        state = executor.RunState(self.protocol)
        parser_run = self.dummy_run(db)
        with db:
            for line in self.malformed_events:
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


class ClaudeExecutorTests(ExecutorTests):
    protocol = "claude"
    fake = HERE / "fake_claude.py"
    terminal_event = b'{"type":"system","subtype":"init","session_id":"split"}\n'
    terminal_type = "thread.started"
    malformed_events = (
        b'{"type":"result","subtype":"success","is_error":false}',
        b'{"type":"result","subtype":"error_during_execution","is_error":true,"errors":7}',
        b'{"type":"assistant","message":{"content":7}}',
    )

    def test_rate_limit_event_only_classifies_failed_run(self):
        app = self.app()
        state = executor.RunState(self.protocol)
        run = self.dummy_run(app.db)
        event = b'{"type":"rate_limit_event","rate_limit_info":{"status":"rejected"}}'
        executor.consume_line(app.db, run, state, event)
        self.assertEqual(executor.classify(state, 1, False, False, False)[0], "quota")
        self.assertEqual(executor.classify(state, 0, False, False, False)[0], "incomplete")
        final = {"type": "result", "subtype": "success", "is_error": False, "result": "Recovered",
                 "usage": {"input_tokens": 1, "output_tokens": 2}}
        executor.consume_line(app.db, run, state, json.dumps(final).encode())
        self.assertEqual(executor.classify(state, 0, False, False, False)[0], "completed")

    def test_codex_final_cannot_finish_a_claude_run(self):
        app = self.app()
        state = executor.RunState(self.protocol)
        run = self.dummy_run(app.db)
        event = b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}'
        executor.consume_line(app.db, run, state, event)
        self.assertEqual(executor.classify(state, 0, False, False, False)[0], "incomplete")
        self.assertEqual(executor.events(app, run)[0]["type"], "unknown")


if __name__ == "__main__":
    unittest.main()
