"""Check review inputs, Git snapshots and an actual partial fix."""
from pathlib import Path
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance import Acceptance
from card_guidance import explain
from certificate import export
from history_chain import verify
from investigation import action, save
from review_sources import diagnostics, github, inputs, merge, pages

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "example"))
import booking


class ReviewInputs(unittest.TestCase):
    def test_session_pairs(self):
        operation = dict(kind="operation", operation="query", arguments="id", result="same", files="A")
        for events, expected in [
            ([dict(kind="diff", expected="A", displayed="B")], ["diff"]),
            ([dict(kind="diff", expected="A", displayed="A")], []),
            ([dict(kind="process", actual=0, reported=1, environment="a", reference_environment="a")], ["exit"]),
            ([dict(kind="process", actual=1, reported=1)], []),
            ([operation, dict(kind="timeout")], ["incomplete"]),
            ([operation, dict(kind="final")], []),
            ([operation, dict(kind="timeout"), dict(kind="final")], []),
            ([operation] * 3 + [dict(kind="final")], ["loop"]),
            ([operation, operation, dict(operation, files="B"), dict(kind="final")], []),
            ([dict(operation, poll=True)] * 4 + [dict(kind="final")], []),
        ]:
            with self.subTest(events=events):
                self.assertEqual([k for k, _ in diagnostics(events)], expected)

    def test_ruff_and_claims(self):
        issue = dict(filename="a.py", code="F401", message="unused", location={"row": 4})
        source = {"ruff": [issue, dict(issue, code="F402")], "baseline": [issue]}
        self.assertEqual([r["state"] for r in inputs(source)], ["existing", "new"])
        claim = dict(source="ChatGPT", message="empty input", file="a.py", line=4)
        combined = merge([*inputs(claim), *inputs(dict(claim, source="Grok")),
                          *inputs(dict(claim, message="missing field"))])
        self.assertEqual(len(combined), 2)
        self.assertEqual(combined[0]["sources"], ["ChatGPT", "Grok"])

    @patch("review_sources.read")
    def test_github_paging_fork_stale_ci_and_incomplete_diff(self, read):
        pr = dict(head=dict(sha="b", repo=dict(full_name="fork/repo"), ref="b"),
                  base=dict(sha="a"), title="fix", merged=False, changed_files=2)
        read.side_effect = [pr, {"merge_base_commit": {"sha": "m"}}, [{"filename": "x"}],
                            [], [], {"check_runs": [{"head_sha": "old", "conclusion": "success"}]}, [], pr]
        result = github("https://github.com/user/repo/pull/2")
        self.assertEqual(result["fork"], "fork/repo")
        self.assertEqual(len(result["warnings"]), 3)
        read.side_effect = [list(range(100)), [101]]
        values, limited = pages("items")
        self.assertEqual((len(values), limited), (101, False))
        read.side_effect = [pr, {"merge_base_commit": {"sha": "m"}}, [], [], [], {"check_runs": []}, [],
                            dict(pr, head={"sha": "force-push"})]
        with self.assertRaisesRegex(ValueError, "changed"):
            github("https://github.com/user/repo/pull/2")
        with self.assertRaises(ValueError):
            github("https://elsewhere.invalid/person/app/pull/1")

    def test_booking_history_and_replay(self):
        with tempfile.TemporaryDirectory(prefix="проверка beta ") as folder:
            repo = booking.demo(Path(folder) / "booking")
            db = repo.with_name("booking.cards.sqlite")
            app = Acceptance(db)
            try:
                self.check_booking(app, repo)
            finally:
                app.db.close()
            db2 = sqlite3.connect(db)
            try:
                db2.execute("UPDATE observations SET body='{}'")
                db2.commit()
                with self.assertRaises(ValueError):
                    verify(db2, "BOOK")
            finally:
                db2.close()

    def check_booking(self, app, repo):
        def call(op="show", **kw):
            return action(app, {"task": "BOOK", "action": op, **kw})

        with self.assertRaises(ValueError):
            call("replay")
        first = call("replay", trusted=True)
        self.assertEqual(first["attempts"][0]["exit"], 0)
        self.assertEqual(explain(app.status("BOOK"))["action"], "write-test")
        with self.assertRaises(ValueError):
            app.close("BOOK", "owner", "", by_policy=True)
        booking.add_example(app)
        with self.assertRaisesRegex(ValueError, "inputs or command changed"):
            call("replay", trusted=True, attempt=first["attempts"][0]["attempt"])
        second = call("replay", trusted=True)
        self.assertEqual(second["attempts"][-1]["result"], "FAIL")
        before = call("snapshot", label="A")
        old = call("detail", id=before["observations"][0]["id"])
        self.assertIn("test_rebook", str(old))
        payload = dict(source="ChatGPT", message="Cannot rebook")
        for _ in range(2):
            updated = call("import", payload=payload)
        self.assertEqual(len(updated["observations"]), 2)
        stream = dict(source="Gemini", session="1", events=[
            dict(kind="operation", operation="read", arguments="x", result="ok", files="1"), dict(kind="timeout")])
        self.assertIn("incomplete", [x["rule"] for x in call("import", payload=stream)["findings"]])
        stream["events"].append({"kind": "final"})
        self.assertNotIn("incomplete", [x["rule"] for x in call("import", payload=stream)["findings"]])
        ids = [save(app, "BOOK", "github", before["fingerprint"],
                    dict(url="https://github.com/user/repo/pull/1", head=head, warnings=[]))
               for head in ("A", "A", "B", "A")]
        self.assertEqual(ids[0], ids[1])
        self.assertGreater(ids[-1], ids[2])
        path = repo / "calendar_app.py"
        stat = path.stat()
        raw = path.read_bytes()
        path.write_bytes(raw.replace(b"self.cancelled.add", b"self.cancelled.xyz"))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with self.assertRaises(ValueError):
            call("snapshot", expected=before["fingerprint"])
        path.write_bytes(raw)
        booking.git(repo, "switch", "fixed")
        final = call("replay", trusted=True, attempt=second["attempts"][-1]["attempt"])
        self.assertTrue(all(o["stale"] for o in final["observations"]))
        self.assertEqual(final["attempts"][-1]["result"], "ok")
        self.assertEqual(final["attempts"][-1]["inputs"], second["attempts"][-1]["inputs"])
        self.assertFalse(final["clean"])
        self.assertIn("Failure followed", final["comparisons"][-1]["message"])
        self.assertTrue(all(c["state"] == "protected" for c in final["criteria"]))
        self.assertEqual(call("detail", id=before["observations"][0]["id"]), old)
        self.assertFalse(export(app, "BOOK")["accepted"])
        app.close("BOOK", "owner", "Read the added second customer test", ["A", "B"])
        self.assertTrue(export(app, "BOOK")["accepted"])
