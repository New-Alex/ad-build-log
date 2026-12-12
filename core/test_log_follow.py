import json
from pathlib import Path
import subprocess
import sys
import unittest

import agent_log
import log_follow
import test_agent_log


def records(*events):
    return "".join(json.dumps(event) + "\n" for event in events).encode("utf-8")


FIRST = records({"type": "thread.started", "thread_id": "live"}, {"type": "turn.started"},
                {"type": "turn.completed", "usage": {"input_tokens": 8, "cached_input_tokens": 3, "output_tokens": 2}},
                {"type": "turn.started"})
LAST = records({"type": "item.completed", "item": {"type": "agent_message", "text": "Done\nPROPOSAL: add a test"}},
               {"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 4}})


class CheckpointDiagnosticsTests(unittest.TestCase):
    def test_keeps_error_class_and_total_without_growing_checkpoint(self):
        from agent_log import MAX_DIAGNOSTICS, LogState, classify
        state = LogState("codex")
        state.finals.append("turn.completed")
        state.protocol.extend("unreadable" for _ in range(100))
        state.errors.extend("temporary failure" for _ in range(100))
        state.errors.append("quota")
        saved = state.checkpoint()
        self.assertEqual(len(saved["errors"]), MAX_DIAGNOSTICS)
        self.assertEqual(classify(state)[0], "quota")
        state.errors.clear()
        self.assertEqual(classify(state), ("completed", "Completed, 100 unreadable record(s) skipped"))


class FollowTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_agent_log.AgentLogTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app
        self.path = self.fixture.folder / "live.jsonl"
        self.path.touch()

    def start(self, protocol="codex"):
        run, owner = log_follow.start(self.app, "T-1", self.path, protocol)
        self.assertIsNotNone(owner)
        return log_follow.Follower(self.app, "T-1", run, owner)

    def append(self, data):
        with self.path.open("ab") as stream:
            stream.write(data)

    def usage(self, run):
        value = self.fixture.run_row(run)["usage"]
        return json.loads(value) if value else None

    def test_growth_and_split_line_without_duplicate(self):
        follower = self.start()
        duplicate = log_follow.start(self.app, "T-1", self.path, "codex")
        self.assertEqual(duplicate, (follower.run, None))
        self.append(FIRST)
        follower.step()
        self.assertEqual(self.usage(follower.run)["input_tokens"], 8)
        self.append(LAST[:-7])
        follower.step()
        self.assertEqual(self.usage(follower.run)["input_tokens"], 8)
        self.assertFalse(follower.state.protocol)
        self.append(LAST[-7:])
        follower.step()
        self.assertEqual(self.usage(follower.run), {"input_tokens": 28, "cached_input_tokens": 3, "output_tokens": 6})
        follower.last_growth -= 3
        self.assertEqual(follower.step(), (False, False))
        final = self.fixture.run_row(follower.run)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(agent_log.attach(self.app, "T-1", self.path, "codex"), follower.run)
        imported = self.fixture.run_row(agent_log.attach(self.app, "T-2", self.path, "codex"))
        self.assertEqual([final[key] for key in ("usage", "status", "final_message")],
                         [imported[key] for key in ("usage", "status", "final_message")])
        proposals = [row[0] for row in self.app.db.execute("SELECT title FROM proposals WHERE task='T-1'")]
        self.assertEqual(proposals, ["add a test"])

    def test_idle_and_resume_existing_row(self):
        follower = self.start()
        self.append(FIRST)
        follower.step()
        follower.last_growth -= 601
        follower.step()
        self.assertEqual(self.fixture.run_row(follower.run)["reason"], "log stopped growing")
        resumed = self.start()
        self.assertEqual(resumed.run, follower.run)
        self.assertEqual(resumed.offset, len(FIRST))
        self.append(LAST)
        resumed.step()
        resumed.last_growth -= 3
        resumed.step()
        self.assertEqual(self.fixture.runs(), 1)
        self.assertEqual(self.usage(resumed.run)["input_tokens"], 28)

    def test_empty_idle_log_does_not_claim_a_different_file(self):
        follower = self.start()
        follower.last_growth -= 601
        follower.step()
        different = self.fixture.folder / "different.jsonl"
        different.write_bytes(LAST)
        imported = agent_log.attach(self.app, "T-1", different, "codex")
        self.assertNotEqual(imported, follower.run)
        self.assertEqual(self.fixture.run_row(follower.run)["reason"], "log stopped growing")

    def test_rewrite_preserves_accounted_usage(self):
        follower = self.start()
        self.append(FIRST)
        follower.step()
        self.path.write_bytes(b" " * len(FIRST) + LAST)
        log_follow.follow(self.app, "T-1", follower.run, follower.owner)
        row = self.fixture.run_row(follower.run)
        self.assertEqual((row["status"], row["reason"]), ("incomplete", "log was rewritten"))
        self.assertEqual(self.usage(follower.run)["input_tokens"], 8)

    def test_restart_after_a_real_reader_process_exits(self):
        root = Path(__file__).parent
        script = (
            "import sys; sys.path.insert(0,sys.argv[1]); from acceptance import Acceptance; import log_follow; "
            "app=Acceptance(sys.argv[2]); r,o=log_follow.start(app,'T-1',sys.argv[3],'codex'); "
            "log_follow.Follower(app,'T-1',r,o).step(); app.db.close()"
        )
        self.append(FIRST + LAST[:10])
        subprocess.run([sys.executable, "-B", "-c", script, str(root), str(self.app.database),
                        str(self.path)], check=True, capture_output=True, timeout=20)
        run = self.app.db.execute("SELECT id FROM runs WHERE task='T-1'").fetchone()[0]
        resumed = self.start()
        self.assertEqual((resumed.run, resumed.offset), (run, len(FIRST) + 10))
        self.append(LAST[10:])
        resumed.step()
        resumed.last_growth -= 3
        resumed.step()
        self.assertEqual(self.usage(run)["input_tokens"], 28)
        self.assertEqual(self.fixture.runs(), 1)

    def test_claude_message_usage_and_authoritative_result(self):
        follower = self.start("claude")
        message = {"type": "assistant", "message": {"id": "m1", "usage": {
            "input_tokens": 6, "cache_read_input_tokens": 2, "output_tokens": 2},
            "content": [{"type": "text", "text": "Working"}]}}
        self.append(records(message, message))
        follower.step()
        self.assertEqual(self.usage(follower.run)["input_tokens"], 8)
        message["message"]["usage"]["output_tokens"] = 3
        self.append(records(message))
        follower.step()
        self.assertEqual(self.usage(follower.run)["output_tokens"], 3)
        self.append(records({"type": "result", "subtype": "success", "is_error": False,
                             "result": "Done", "usage": {"input_tokens": 9, "output_tokens": 4,
                                                        "cache_read_input_tokens": 3}}))
        self.assertEqual(follower.step(), (False, False))
        parsed = self.fixture.run_row(agent_log.attach(self.app, "T-2", self.path, "claude"))
        row = self.fixture.run_row(follower.run)
        self.assertEqual((row["usage"], row["status"]), (parsed["usage"], parsed["status"]))
        turns = json.loads(self.app.db.execute("SELECT data FROM run_turns WHERE run=?",
                                               (follower.run,)).fetchone()[0])
        self.assertEqual((len(turns), turns[0]["total"]["input_tokens"]), (1, 12))

    def test_stop_clears_ownership(self):
        follower = self.start()
        self.append(FIRST)
        follower.step()
        self.assertTrue(log_follow.stop(self.app, "T-1", follower.run))
        self.assertEqual(follower.step(), (False, False))
        self.assertEqual(self.fixture.run_row(follower.run)["reason"], "following stopped by the owner")
        self.assertEqual(self.usage(follower.run)["input_tokens"], 8)
