
from contextlib import closing
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import agent_log
from acceptance import Acceptance, git
from example import make_example
import log_follow
import openrouter_usage
import test_agent_log
from test_log_follow import records


class OpenRouterReceiptTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_agent_log.AgentLogTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app, self.folder = self.fixture.app, self.fixture.folder
        repo = make_example.build(self.folder / "sample")
        revision = git(repo, "rev-parse", "main").decode().strip()
        config = self.folder / "checks.json"
        config.write_text(json.dumps({"checks": {"progress": {"version":"1","cwd":".","timeout":30,
                          "argv":["{python}","-B","-m","unittest","-v"]}}}), encoding="utf-8")
        with self.app.db:
            self.app.db.execute("UPDATE tasks SET repo=?,base=?", (str(repo),revision))

    def watcher(self, name, protocol):
        path = self.folder / name
        path.touch()
        run, owner = log_follow.start(self.app, "T-1", path, protocol)
        return path, log_follow.Follower(self.app, "T-1", run, owner)

    def write(self, path, *events):
        with path.open("ab") as stream:
            stream.write(records(*events))

    def receipt(self, name, rows):
        path = self.folder / name
        path.write_text(json.dumps(rows), encoding="utf-8")
        return path

    def test_repeat_attach_backfills_a_legacy_log_and_preserves_imported_receipts(self):
        source = self.folder / "legacy.jsonl"
        self.write(source, {"type":"system","subtype":"init","session_id":"legacy"},
                   {"type":"assistant","request_id":"gen-legacy111111",
                    "message":{"id":"message-a","model":"deepseek/v3.2","content":[]}},
                   {"type":"result","subtype":"success","is_error":False,"result":"Done",
                    "usage":{"input_tokens":9,"output_tokens":3}})
        run = agent_log.attach(self.app,"T-1",source,"claude")
        with self.app.db:
            self.app.db.execute("DELETE FROM usage_requests WHERE provider='openrouter'")
        self.assertEqual(agent_log.attach(self.app,"T-1",source,"claude"),run)
        item = self.receipt("legacy-receipt.json", {"id":"gen-legacy111111","model":"deepseek/v3.2","total_cost":0.001})
        self.assertEqual(openrouter_usage.attach(self.app.db,"T-1",item)["added"],1)
        with self.assertRaisesRegex(ValueError,"detach an imported"):
            agent_log.attach(self.app,"T-1",source,"codex")
        self.assertEqual(openrouter_usage.for_card(self.app.db,"T-1")[run]["usd"],"0.001")

    def test_stale_attach_snapshot_cannot_create_a_second_run(self):
        source = self.folder / "growing.jsonl"
        prefix = records({"type":"thread.started","thread_id":"old-prefix"})
        source.write_bytes(prefix)
        self.write(source, {"type":"turn.completed","usage":{"input_tokens":15,"output_tokens":2}})
        run = agent_log.attach(self.app,"T-1",source,"codex")
        with patch.object(Path,"read_bytes",return_value=prefix):
            with self.assertRaisesRegex(ValueError,"grew while it was read"):
                agent_log.attach(self.app,"T-1",source,"codex")
        self.assertEqual(self.fixture.runs(),1)
        self.assertEqual(self.fixture.run_row(run)["status"],"completed")

    def test_model_token_count_is_unknown_when_a_receipt_omits_it(self):
        source = self.folder / "partial-fields.jsonl"
        self.write(source, {"type":"system","subtype":"init","session_id":"mixed"},
                   {"type":"assistant","request_id":"gen-partial111111","message":{"content":[]}},
                   {"type":"assistant","request_id":"gen-partial222222","message":{"content":[]}})
        run = agent_log.attach(self.app,"T-1",source,"claude")
        item = self.receipt("partial-fields.json", [
            {"id":"gen-partial111111","model":"deepseek/v3.2","total_cost":0.001,"native_tokens_prompt":7},
            {"id":"gen-partial222222","model":"deepseek/v3.2","total_cost":0.002},
        ])
        self.assertEqual(openrouter_usage.attach(self.app.db,"T-1",item)["added"],2)
        model = openrouter_usage.for_card(self.app.db,"T-1")[run]["models"][0]
        self.assertEqual(model["usd"],"0.003")
        self.assertNotIn("input_tokens",model["usage"])

    def test_three_models_independent_live_runs_reported_cost_and_restart(self):
        codex_file, codex = self.watcher("codex.jsonl", "codex-session")
        claude_file, claude = self.watcher("claude.jsonl", "claude-session")
        deepseek_file, deepseek = self.watcher("deepseek.jsonl", "claude")
        self.write(codex_file,
                   {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "T-1"}},
                   {"type": "turn_context", "payload": {"model": "gpt-example"}},
                   {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
                       "input_tokens": 30, "output_tokens": 3}}}})
        self.write(claude_file, {"type": "assistant", "message": {
            "id": "claude-first", "model": "claude-example", "usage": {"input_tokens": 20, "output_tokens": 2}}})
        self.write(deepseek_file, {"type": "system", "subtype": "init", "session_id": "deepseek-session"},
                   {"type": "assistant", "request_id": "gen-deepseek1111", "message": {
                       "id":"message-a","model":"deepseek/deepseek-v3.2","content":[],
                       "usage":{"input_tokens":0,"output_tokens":0}}},
                   {"type": "assistant", "request_id": "gen-kimi11111111", "message": {
                       "id":"message-b","model":"moonshotai/kimi","content":[],
                       "usage":{"input_tokens":0,"output_tokens":0}}},
                   {"type":"result","subtype":"success","is_error":False,"result":"Done",
                    "usage":{"input_tokens":15,"cache_read_input_tokens":2,"output_tokens":4}})
        for follower in (codex, claude, deepseek):
            follower.step()
        receipt = self.receipt("receipt.json", {"data":{"id":"gen-deepseek1111","model":"deepseek/v3.2",
            "total_cost":0.0015,"native_tokens_prompt":10,"native_tokens_cached":2,"native_tokens_completion":3}})
        self.assertEqual(openrouter_usage.attach(self.app.db, "T-1", receipt), {"added":1,"repeated":0})
        self.assertEqual(openrouter_usage.attach(self.app.db, "T-1", receipt), {"added":0,"repeated":1})
        self.assertRaisesRegex(ValueError,"does not match",openrouter_usage.attach,self.app.db,"T-2",receipt)
        report = self.app.status("T-1")
        self.assertEqual(report["reported_charge"], {"usd":"0.0015","runs_without_full_charge":3,"following_runs":2})
        self.assertEqual([report["runs"][i]["live"]["model"] for i in range(2)], ["gpt-example", "claude-example"])
        billed = report["runs"][-1]["reported_charge"]
        self.assertEqual((billed["receipts"], billed["requests"]), (1, 2))
        self.assertEqual(billed["models"][0]["model"], "deepseek/v3.2")
        self.assertEqual(report["usage"]["total"]["input_tokens"], 67)
        fourth = self.receipt("fourth.json", {"id":"gen-kimi11111111","model":"moonshotai/kimi",
                                             "total_cost":0.0023,"native_tokens_prompt":7})
        with closing(Acceptance(self.app.database).db) as conn:
            self.assertEqual(openrouter_usage.attach(conn,"T-1",fourth),{"added":1,"repeated":0})
        refreshed = self.app.status("T-1")
        self.assertEqual(refreshed["reported_charge"]["usd"], "0.0038")
        self.assertEqual(refreshed["reported_charge"]["runs_without_full_charge"], 2)
        models = refreshed["runs"][-1]["reported_charge"]["models"]
        self.assertEqual([row["model"] for row in models], ["deepseek/v3.2","moonshotai/kimi"])
        self.assertEqual(refreshed["usage"]["total"]["input_tokens"], 67)
