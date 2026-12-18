"""Run the twelve open comparison pairs from a trusted source checkout."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "core"), str(ROOT)]
import test_base_diagnostics
import test_investigation
import junit_report
import proof_changes
from pairs import compare
from review_sources import github
from client_cases import replay


class OpenPairs(unittest.TestCase):
    def test_01_second_booking(self):
        test_investigation.ReviewInputs().test_booking_history_and_replay()

    def diagnostic(self, name):
        fixture = test_base_diagnostics.BaseDiagnosticsTests()
        self.addCleanup(fixture.doCleanups)
        return fixture.run_case("unittest", name)

    def test_02_api_is_not_behavior(self):
        _, report = self.diagnostic("api")
        presence, behavior = report["criteria"]
        self.assertIn("api_presence", presence["evidence"]["details"])
        self.assertNotIn("api_presence", behavior["evidence"]["details"])
        self.assertEqual([presence["state"],behavior["state"]], ["confirmed"]*2)

    def test_03_docstring(self):
        app, report = self.diagnostic("doc_single")
        self.assertIn("ImportError", report["criteria"][0]["reason"])
        with self.assertRaises(ValueError):
            app.close("API","reviewer","",by_policy=True)
        control, result = self.diagnostic("doc_control")
        self.assertEqual(result["criteria"][0]["state"], "confirmed")
        control.close("API","reviewer","",by_policy=True)

    def test_04_ci(self):
        pr = dict(head=dict(sha="b", repo=dict(full_name="sample/repo"), ref="topic"),
                  base=dict(sha="a"), title="fix", merged=False, changed_files=0)
        for sha in ("old","b"):
            with patch("review_sources.read", side_effect=[pr, {"merge_base_commit":{"sha":"a"}},
                    [], [], [], {"check_runs":[{"head_sha":sha,"conclusion":"success"}]}, [], pr]):
                report = github("https://github.com/sample/repo/pull/1")
                self.assertEqual(report["checks"][0]["stale"], sha != "b")

    def test_05_weakening(self):
        good = b"def test_value():\n    assert value == 2\n"
        for new in (good.replace(b"value == 2", b"True"),good):
            self.assertEqual(bool(list(proof_changes.weakened("test_a.py",good,new,"test_value"))),new != good)

    def response(self, value, wrong):
        side = dict(revision="A",environment="fixture",warmup=1,dependencies=0,
                    inputs=[1],outputs=[value],ms=[1]*5)
        for output in (wrong,value):
            result = compare(dict(title="Compare",limit_percent=20,before=side,
                             after=dict(side, revision="B",outputs=[output]),
                             cases=[dict(name="case", input=1,expected=value)]))
            self.assertEqual(result["cases"][0]["result"],"preserved" if output==value else "regression")

    def test_06_missing_order(self):
        self.response(["R1","R2"],["R1"])

    def test_07_units(self):
        self.response({"error":"seconds required"},{"seconds":1000})

    def test_08_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"report.xml"
            full = '<testsuite><testcase name="test_x" classname="test_x"/></testsuite>'
            path.write_text(full[:-1])
            with self.assertRaises(junit_report.ReportError):
                junit_report.read_report(path)
            path.write_text(full)
            self.assertTrue(junit_report.read_report(path))

    def check_client(self, key, events, control):
        item = dict(version="1", branch="a", method="fixture", input="X", environment="local",
                    origin="simulation", events=events)
        result = replay(dict(client_case=key, before=item, after=dict(item,version="2",events=control)))
        self.assertEqual((result["before"],result["after"]),("reproduced","not reproduced"))

    def test_09_diff(self):
        event = dict(kind="diff",expected="x",displayed="x+y")
        self.check_client("codex-diff",[event],[dict(event,displayed="x")])

    def test_10_exit(self):
        event = dict(kind="process",reported=0,actual=1,environment="local",reference_environment="local")
        self.check_client("claude-exit",[event],[dict(event,reported=1)])

    op = dict(kind="operation",operation="query",arguments="id",result="same",files="X")

    def test_11_incomplete(self):
        self.check_client("gemini-final",[self.op,dict(kind="timeout")],[self.op,dict(kind="final")])

    def test_12_loop(self):
        self.check_client("grok-loop",[self.op]*3+[dict(kind="final")],[self.op,self.op,dict(self.op,files="Y"),dict(kind="final")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
