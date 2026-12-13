
from datetime import datetime, timezone
import json
import os
import unittest
from unittest.mock import patch

import agent_log
import log_follow
import test_agent_log
from test_log_follow import records


IDENT = "01a26692-0161-7f50-ac97-a490af5df33d"
PAST = "2020-12-01T10:00:00.000Z"


def codex(kind, at=None, **fields):
    return {"type": "event_msg", "timestamp": at or datetime.now(timezone.utc).isoformat(),
            "payload": {"type": kind, **fields}}


def token(value, output=2, at=None):
    return codex("token_count", at, info={"total_token_usage": {
        "input_tokens": value, "cached_input_tokens": 3, "output_tokens": output,
    }}, rate_limits={"primary": {"used_percent": 93, "window_minutes": 300},
                    "secondary": {"used_percent": 36, "window_minutes": 10080}})


def claude(msg, input_tokens, stop="tool_use", model="claude-example"):
    return {"type": "assistant", "sessionId": IDENT, "message": {
        "id": msg, "model": model, "stop_reason": stop,
        "usage": {"input_tokens": input_tokens, "output_tokens": 0,
                  "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        "content": [{"type": "text", "text": "private text never stored"}],
    }}


class SessionFollowerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_agent_log.AgentLogTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app
        self.folder = self.fixture.folder
        self.path = self.folder / "live.jsonl"
        self.path.touch()
        self.meta = {"type": "session_meta", "payload": {
            "id": IDENT, "cwd": self.app.task("T-1")["repo"], "model_provider": "openai",
        }}

    def start(self, protocol, path=None):
        run, owner = log_follow.start(self.app, "T-1", path or self.path, protocol)
        self.assertIsNotNone(owner)
        return log_follow.Follower(self.app, "T-1", run, owner)

    def append(self, *events, path=None):
        with (path or self.path).open("ab") as output:
            output.write(records(*events))

    def live(self, follower):
        return json.loads(self.app.db.execute(
            "SELECT data FROM run_session_usage WHERE run=?", (follower.run,)).fetchone()[0])

    def test_codex_companion_and_authoritative_final_for_a_resumed_session(self):
        root = self.folder / "codex"
        rollout = root / "sessions/2026/12/12" / f"rollout-earlier-{IDENT}.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_bytes(records(self.meta, codex("task_started", PAST, turn_id="earlier"),
                                    token(1000, 20, PAST), codex("task_complete", PAST, turn_id="earlier")))
        with patch.object(os, "environ", {**os.environ, "CODEX_HOME": str(root)}):
            follow = self.start("codex")
            self.append({"type": "thread.started", "thread_id": IDENT}, {"type": "turn.started"})
            follow.step()
            self.append(codex("task_started", turn_id="test"), path=rollout)
            self.append({"type": "turn_context", "timestamp": datetime.now(timezone.utc).isoformat(),
                         "payload": {"model": "gpt-test"}}, token(1025, 22), path=rollout)
            follow.step()
            live = self.live(follow)
            self.assertEqual((live["usage"]["input_tokens"], live["model"]), (25, "gpt-test"))
            self.assertEqual([slot["used_percent"] for slot in live["limits"]], [93, 36])
            self.assertEqual(log_follow.start(self.app, "T-1", rollout, "codex-session"), (follow.run, None))
            self.append(token(1040, 26), codex("task_complete", turn_id="test"), path=rollout)
            self.append({"type": "turn.completed", "usage": {"input_tokens": 41, "output_tokens": 6}})
            follow.step()
            follow.last_growth -= 5
            self.assertEqual(follow.step(), (False, False))
            self.assertEqual(self.live(follow)["differences"]["input_tokens"], {"session": 40, "final": 41})
            self.assertEqual(json.loads(self.fixture.run_row(follow.run)["usage"])["input_tokens"], 41)

    def test_direct_codex_multiple_turns_preserve_cursor_and_detect_rewrite(self):
        follow = self.start("codex-session")
        self.append(self.meta, codex("task_started", turn_id="one"), token(25))
        completion = records(codex("task_complete", turn_id="one"))
        pending = completion[:-7]
        with self.path.open("ab") as output:
            output.write(pending)
        follow.step()
        raw = self.app.db.execute("SELECT head,tail,pending FROM log_followers").fetchone()
        self.assertEqual(tuple(raw), (b"", b"", b""))
        self.assertTrue(self.live(follow)["open"])
        self.assertEqual(log_follow.start(self.app, "T-1", self.path, "codex-session"), (follow.run, None))
        replacement = log_follow.Follower(self.app, "T-1", follow.run, follow.owner)
        self.assertEqual(replacement.pending, pending)
        with self.path.open("ab") as output:
            output.write(completion[-7:])
        replacement.step()
        self.assertFalse(self.live(replacement)["open"])
        self.append(codex("task_started", turn_id="two"), token(50), codex("task_complete", turn_id="two"))
        replacement.step()
        self.assertEqual([r["total"]["input_tokens"] for r in replacement.state.turns], [25, 50])
        self.path.write_bytes(b"replaced\n")
        log_follow.follow(self.app, "T-1", replacement.run, replacement.owner)
        self.assertEqual(self.fixture.run_row(replacement.run)["reason"], "log was rewritten")
        self.assertEqual(self.live(replacement)["usage"]["input_tokens"], 50)
        with self.assertRaisesRegex(ValueError, "rewritten"):
            agent_log.attach(self.app, "T-1", self.path, "codex-session")

    def test_claude_revisions_scope_by_model_and_never_store_session_text(self):
        follow = self.start("claude-session")
        self.append(claude("a", 0))
        follow.step()
        self.assertTrue(self.live(follow)["not_reported"])
        self.append(claude("a", 8), claude("a", 8), claude("b", 12, "end_turn", "deepseek-test"))
        follow.step()
        self.assertEqual({model["model"]: model["usage"]["input_tokens"] for model in self.live(follow)["by_model"]},
                         {"claude-example": 8, "deepseek-test": 12})
        self.assertEqual(len(follow.state.turns), 1)
        self.assertEqual(follow.state.turns[0]["total"]["input_tokens"], 20)
        self.append(claude("b", 14, "end_turn", "deepseek-test"), claude("c", 10, "end_turn"))
        follow.step()
        self.assertEqual([row["total"]["input_tokens"] for row in follow.state.turns], [22, 32])
        log_follow.stop(self.app, "T-1", follow.run)
        row = self.fixture.run_row(follow.run)
        self.assertEqual(row["status"], "completed")
        self.assertIsNone(row["final_message"])
        records_for_run = agent_log.events(self.app, follow.run)
        self.assertNotIn("private text", json.dumps(records_for_run))

    def test_attaching_a_grown_completed_session_updates_one_run(self):
        self.append(self.meta, codex("task_started", turn_id="first"), token(25),
                    codex("task_complete", turn_id="first"))
        run = agent_log.attach(self.app, "T-1", self.path, "codex-session")
        self.append(codex("task_started", turn_id="second"), token(50),
                    codex("task_complete", turn_id="second"))
        self.assertEqual(agent_log.attach(self.app, "T-1", self.path, "codex-session"), run)
        self.assertEqual(self.app.stats()["usage"]["input_tokens"], 50)
        self.path.write_text("not the same log", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "rewritten"):
            self.start("codex-session")

    @unittest.skipUnless(os.name == "nt", "File birth time is provided by Windows")
    def test_a_codex_log_opened_before_the_watcher_keeps_partial_usage_after_stop(self):
        root = self.folder / "codex"
        rollout = root / "sessions/2026/12/12" / f"rollout-earlier-{IDENT}.jsonl"
        rollout.parent.mkdir(parents=True)
        self.append({"type": "thread.started", "thread_id": IDENT}, {"type": "turn.started"})
        rollout.write_bytes(records(self.meta, codex("task_started", PAST, turn_id="old"), token(100, 30, PAST),
                                    codex("task_complete", PAST, turn_id="old"),
                                    codex("task_started", turn_id="ongoing"), token(125, 35)))
        with patch.object(os, "environ", {**os.environ, "CODEX_HOME": str(root)}):
            follow = self.start("codex")
            follow.step()
            self.assertEqual(self.live(follow)["usage"]["input_tokens"], 25)
            log_follow.stop(self.app, "T-1", follow.run)
            self.assertEqual(self.app.stats()["usage"]["input_tokens"], 25)

    def test_session_and_print_output_do_not_enter_totals_twice(self):
        self.append(self.meta, codex("task_started", turn_id="first"), token(25),
                    codex("task_complete", turn_id="first"))
        agent_log.attach(self.app, "T-1", self.path, "codex-session")
        primary = self.folder / "primary.jsonl"
        primary.write_bytes(records({"type":"thread.started","thread_id":IDENT},
                                    {"type":"turn.completed","usage":{"input_tokens":25,"output_tokens":2}}))
        with self.assertRaisesRegex(ValueError, "another log format"):
            agent_log.attach(self.app, "T-1", primary, "codex")
        follow = self.start("codex", primary)
        self.assertEqual(follow.step(), (False, False))
        self.assertEqual(self.fixture.run_row(follow.run)["status"], "duplicate")
        self.assertEqual(self.app.stats()["usage"]["input_tokens"], 25)

    def test_cli_placeholder_is_unknown_until_its_result(self):
        follow = self.start("claude")
        zero = claude("a", 0)
        self.append({"type": "system", "subtype": "init", "session_id": IDENT}, zero)
        follow.step()
        self.assertTrue(self.live(follow)["not_reported"])
        self.append({"type": "result", "subtype": "success", "is_error": False, "result": "Done",
                     "usage": {"input_tokens": 13, "output_tokens": 4}})
        self.assertEqual(follow.step(), (False, False))
        self.assertEqual(json.loads(self.fixture.run_row(follow.run)["usage"])["input_tokens"], 13)
