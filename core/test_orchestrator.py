"""Offline replay using the mco 0.13 invocation event shapes."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance import Acceptance
from check_evidence import git
import orchestrators

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "example"))
from make_example import build


class AdapterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Acceptance(self.root / "cards.sqlite")
        self.addCleanup(self.store.db.close)

    def test_no_access_when_off(self):
        with patch("subprocess.Popen") as process, patch("socket.socket") as connection, \
                patch("orchestrators.mco.Stream") as stream:
            self.assertEqual(orchestrators.poll(self.store)["state"], "disabled")
            for method in (process, connection, stream):
                method.assert_not_called()

    def test_parallel_jobs(self):
        (self.root / "checks.json").write_text(json.dumps({"checks": {"zero": {
            "version": "1", "cwd": ".", "timeout": 90,
            "argv": ["{python}", "-B", "-m", "unittest", "-v"]}}}), encoding="utf-8")
        routes = []
        sentinel = "PRIVATE_PROMPT_APIKEY_abc123"
        for task in ("A", "B"):
            repo = build(self.root / task)
            git(repo, "switch", "fix")
            (self.root / f"{task}.json").write_text(json.dumps({
                "id": task, "goal": "Render zero", "repo": task, "base": "main",
                "config": "checks.json", "check": "zero",
                "criteria": [{"id": "C1", "label": "Zero", "test": "test_zero_is_not_missing"}]
            }), encoding="utf-8")
            meta = dict(invocation_id=task, provider="codex", model="example-model")
            routes.append(dict(**meta, role="executor", log=f"{task}.jsonl", brief=f"{task}.json"))
            (self.root / f"{task}.jsonl").write_bytes((
                json.dumps(dict(**meta, type="invocation_started", stage="run")) + "\n" +
                json.dumps(dict(**meta, type="output_delta", delta=sentinel)) + "\n" +
                json.dumps(dict(**meta, type="invocation_finished", status="success", error=sentinel))
            ).encode())
        manifest = self.root / "routes.json"
        manifest.write_text(json.dumps(routes), encoding="utf-8")
        pending = orchestrators.enable(self.store, "mco", manifest)
        self.assertEqual(orchestrators.poll(self.store)["sessions"], [])
        with self.assertRaises(ValueError):
            orchestrators.confirm(self.store, "expired")
        orchestrators.confirm(self.store, pending["token"])
        sessions = orchestrators.poll(self.store)["sessions"]
        self.assertEqual({s["task"] for s in sessions}, {"A", "B"})
        self.assertEqual({s["state"] for s in sessions}, {"started"})
        with (self.root / "A.jsonl").open("ab") as handle:
            handle.write(b"\n")
        self.assertEqual({s["task"]: s["state"] for s in orchestrators.poll(self.store)["sessions"]},
                         {"A": "finished", "B": "started"})
        orchestrators.disable(self.store)
        with (self.root / "B.jsonl").open("ab") as handle:
            handle.write(b"\n")
        with patch("orchestrators.mco.Stream") as stream:
            self.assertEqual(orchestrators.poll(self.store)["sessions"], [])
            stream.assert_not_called()

        def run(task):
            app = Acceptance(self.store.database, initialize=False)
            try:
                app.run(task)
            finally:
                app.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, ("A", "B")))
        self.store.close("A", "Owner", "Checked A")
        self.assertTrue(self.store.status("A")["closed"])
        self.assertFalse(self.store.status("B")["closed"])
        self.store.close("B", "Owner", "Checked B")
        self.assertTrue(self.store.status("B")["closed"])
        self.assertNotIn(sentinel, "\n".join(self.store.db.iterdump()))
        for path in self.root.rglob("*"):
            if path.is_file() and path.name not in ("A.jsonl", "B.jsonl"):
                self.assertNotIn(sentinel.encode(), path.read_bytes())
