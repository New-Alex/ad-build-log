"""MCP, revision-bound reviews and cost snapshots over a real Git repository."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import agent_log
from acceptance import Acceptance
import collaboration
import cost_report
from check_evidence import git
import panel_feed
import review_variants

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "example"))
from make_example import build


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = build(self.root / "sample")
        self.database = self.root / "cards.sqlite"
        self.config = self.root / "checks.json"
        self.config.write_text(json.dumps({"checks": {"default": {"version": "1", "cwd": ".", "timeout": 90,
          "argv": ["{python}", "-B", "-m", "unittest", "-v"]}}}), encoding="utf-8")
        self.app = Acceptance(self.database)
        self.addCleanup(self.app.db.close)
        self.app.create({"id": "T-1", "repo": str(self.repo), "base": "main", "config": str(self.config),
                         "goal": "Show zero as 0%", "check": "default",
                         "risk": {"default": "low", "low_paths": ["progress.py"]},
                         "criteria": [{"id": "C1", "label": "Zero", "test": "test_zero_is_not_missing"}]}, self.root)

    def stdio(self, messages, role="reviewer", model="review model"):
        command = [sys.executable, "-B", "-m", "ad_build_log", "mcp", "--db", str(self.database),
                   "--role", role, "--model", model]
        raw = b"".join((json.dumps(item) + "\n").encode("utf-8") for item in messages)
        response = subprocess.run(command, cwd=ROOT, input=raw, capture_output=True, timeout=100)
        self.assertEqual(response.returncode, 0, response.stderr.decode("utf-8", errors="replace"))
        return {item["id"]: item for line in response.stdout.splitlines() if (item := json.loads(line))}

    @staticmethod
    def request(ident, method, params=None):
        return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}

    def call(self, ident, tool, **arguments):
        return self.request(ident, "tools/call", {"name": tool, "arguments": arguments})

    def legacy(self):
        return [self.request(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                               "clientInfo": {"name": "test client", "version": "1"}}),
                {"jsonrpc": "2.0", "method": "notifications/initialized"}]

    @staticmethod
    def content(item):
        return json.loads(item["result"]["content"][0]["text"])

    def test_real_stdio_current_and_legacy_and_boundaries(self):
        outside = self.root / "outside.jsonl"
        outside.write_text("{}", encoding="utf-8")
        report = self.app.status("T-1")
        announced = report["fingerprint"]
        with self.app.db:
            collaboration.record(self.app.db, "T-1", None, announced, "proposal",
                                 ("executor client", "executor model", "executor"), {"body": "hidden advice"})
        result = self.stdio([*self.legacy(), self.request(2, "tools/list"),
          self.call(3, "get_card", task="T-1"),
          self.call(4, "submit_evidence", task="T-1", path=str(outside), protocol="codex"),
          self.call(5, "close", task="T-1"), self.call(6, "edit_criteria", task="T-1"),
          self.call(7, "ask_owner", task="T-1", question="x" * 132000),
          self.call(8, "ask_owner", task="T-1", question="Can you confirm the boundary?"),
          self.call(9, "propose_card", task="T-1", title="Document the boundary"),
          self.call(10, "get_card", task="T-1")])
        expected = {"list_cards", "get_card", "why", "run_check", "submit_evidence",
                    "submit_review", "propose_card", "ask_owner"}
        self.assertEqual({tool["name"] for tool in result[2]["result"]["tools"]}, expected)
        for index in (4, 5, 6):
            self.assertTrue(result[index]["result"]["isError"])
        self.assertIn("128 KiB", result[None]["error"]["message"])
        self.assertTrue(self.content(result[3])["blind"])
        self.assertNotIn("hidden advice", str(result[10]))
        self.assertTrue(self.app.db.execute("SELECT 1 FROM proposals WHERE task='T-1'").fetchone())
        self.assertTrue(self.app.db.execute("SELECT 1 FROM review_messages WHERE kind='question'").fetchone())
        modern = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                  "io.modelcontextprotocol/clientInfo": {"name": "modern client", "version": "1"}}
        discovered = self.stdio([self.request(21, "server/discover", {"_meta": modern}),
                                 self.request(22, "tools/list", {"_meta": modern})])
        modern_result = discovered[21]["result"]
        self.assertEqual(modern_result["resultType"], "complete")
        self.assertEqual(modern_result["supportedVersions"], ["2026-07-28"])
        self.assertEqual(modern_result["serverInfo"], modern_result["_meta"]["io.modelcontextprotocol/serverInfo"])
        self.assertEqual((modern_result["ttlMs"], modern_result["cacheScope"]), (0, "private"))
        self.assertEqual((discovered[22]["result"]["ttlMs"], discovered[22]["result"]["cacheScope"]), (0, "private"))
        self.assertEqual({tool["name"] for tool in discovered[22]["result"]["tools"]}, expected)

    def test_closed_card_rejects_questions_and_proposals(self):
        git(self.repo, "switch", "fix")
        self.app.run("T-1")
        self.app.close("T-1", "Owner", "Reviewed")
        result = self.stdio([*self.legacy(),
            self.call(2, "ask_owner", task="T-1", question="Proceed?"),
            self.call(3, "propose_card", task="T-1", title="Another card")])
        for index in (2, 3):
            self.assertTrue(result[index]["result"]["isError"])
            self.assertIn("already accepted", str(result[index]))

    def test_two_rounds_stale_verdict_and_owner_boundary(self):
        executor = ("writer", "executor model", "executor")
        reviewer = ("reviewer", "review model", "reviewer")
        git(self.repo, "switch", "fix")
        path = self.repo / "progress.py"
        base_code = path.read_text(encoding="utf-8")
        current = self.app.status("T-1")["fingerprint"]
        verdict = {"criterion": "C1", "body": "Reviewed", "verdict": "pass",
                   "references": [{"test": "test_zero_is_not_missing"}], "reproduction": "Run unittest"}
        finding = {"criterion": "C1", "kind": "finding", "body": "Boundary issue",
                   "references": [{"file": "progress.py", "line": 16}], "severity": "high",
                   "reproduction": "Inspect the changed condition"}
        original = current
        for phase in (1, 2):
            issue = collaboration.submit(self.app, "T-1", current, reviewer, finding)
            path.write_text(base_code.replace("if fraction is None:", f"if fraction is None:  # {phase}"),
                            encoding="utf-8", newline="\n")
            current = self.app.status("T-1")["fingerprint"]
            collaboration.submit(self.app, "T-1", current, executor, {"kind": "fix", "criterion": "C1",
                               "body": f"Revision {phase}", "reply_to": issue["id"]})
        self.assertEqual(self.app.status("T-1")["collaboration"]["waiting"], ["C1"])
        self.assertFalse(collaboration.submit(self.app, "T-1", original, reviewer, verdict)["current"])
        self.assertEqual(self.app.status("T-1")["collaboration"]["waiting"], ["C1"])
        collaboration.submit(self.app, "T-1", current, reviewer, verdict)
        report = self.app.status("T-1")
        self.assertEqual(report["collaboration"]["waiting"], [])
        self.assertFalse(report["risk"]["ready"])
        self.assertFalse(report["closed"])
        with self.assertRaises(ValueError):
            self.app.close("T-1", "Owner", "Looked at the review", by_policy=True)

    def test_role_tokens_and_two_variant_snapshots(self):
        git(self.repo, "switch", "fix")
        for index, role in enumerate(("executor", "reviewer"), 1):
            if index == 2:
                code = self.repo / "progress.py"
                code.write_text(code.read_text(encoding="utf-8").replace(
                    "if fraction is None:", "if fraction is None:  # alternative"), encoding="utf-8", newline="\n")
            self.app.run("T-1")
            status = self.app.status("T-1")
            log = self.root / f"run-{index}.jsonl"
            log.write_text(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10 * index,
                           "cached_input_tokens": 2, "output_tokens": 5}}) + "\n", encoding="utf-8")
            run = agent_log.attach(self.app, "T-1", log, "codex")
            with self.app.db:
                collaboration.assign_run(self.app.db, "T-1", run, status["fingerprint"], role)
            review_variants.capture(self.app, "T-1", role, status["fingerprint"])
        variants = review_variants.list_variants(self.app.db, "T-1")
        self.assertEqual(len(variants), 2)
        self.assertEqual([item["detail"]["confirmed"] for item in variants], [["C1"], ["C1"]])
        expected = dict(self.app.db.execute("""SELECT rr.role,SUM(ur.input) FROM usage_requests ur
             JOIN review_run_roles rr ON rr.run=ur.run WHERE ur.provider='@run' GROUP BY rr.role"""))
        grouped = {item["group"]: item["observed_usage"]["tokens"]["input_tokens"]
                   for item in cost_report.report(self.app.db, "role")["rows"]}
        self.assertEqual(grouped, expected)
        self.assertEqual({row["section"] for row in panel_feed.since(self.app.db, "T-1", 0)}, {"run", "check", "variant"})


if __name__ == "__main__":
    unittest.main()
