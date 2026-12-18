import unittest
from client_cases import replay, CASES


class ReplayTests(unittest.TestCase):
    def test_reference_and_resume(self):
        a = dict(version="1", branch="a", environment="X", method="fixture",
                 input="one", origin="simulation")
        for name, first, last in [
            ("codex-diff", dict(kind="diff",expected="x",displayed="y"), dict(expected="y")),
            ("claude-exit", dict(kind="process",reported=0,actual=1,environment="X",
                                 reference_environment="X"), dict(actual=0))]:
            data = dict(client_case=name, before=dict(a,events=[first]),
                        after=dict(a,version="2",events=[dict(first,**last)]))
            self.assertEqual(replay(data)["status"], "incomparable")
        op = dict(kind="operation",operation="x",arguments="a",result="r",files="f")
        self.assertEqual(replay(dict(client_case="gemini-final",before=dict(
            a,events=[op,dict(kind="timeout"),op])))["status"], "inconclusive")

    def test_library(self):
        op = dict(kind="operation", operation="read", arguments="a", result="b", files="A")
        final = dict(kind="final")
        process = dict(kind="process", reported=0, actual=1, environment="X", reference_environment="X")
        traces = {
            "codex-diff": ([dict(kind="diff", expected="x", displayed="y")],
                           [dict(kind="diff", expected="x", displayed="x")]),
            "claude-exit": ([process], [dict(process,reported=1)]),
            "gemini-final": ([op, dict(kind="timeout")], [op, final]),
            "grok-loop": ([op]*3+[final], [op, op, dict(op,files="B"), final]),
            "gemini-start": ([dict(kind="timeout", ms=30000)], [dict(kind="version", ms=100, output="2")]),
        }
        self.assertEqual(traces.keys(), CASES.keys())
        for case, (fail, ok) in traces.items():
            with self.subTest(case=case):
                a = dict(version="1",branch="a",environment="X",method="fixture",
                         input="--version",origin="simulation", events=fail)
                b = dict(a,version="2",events=ok)
                pair = dict(client_case=case,before=a,after=b)
                self.assertEqual(replay(pair)["status"], "no longer reproduced")
                self.assertEqual(replay(dict(pair,before=b,after=a))["status"], "new signal")
                self.assertEqual(replay(dict(pair,after=dict(b,method="shell")))["status"], "incomparable")
                self.assertEqual(replay(dict(pair,after=dict(b,origin="local")))["status"], "incomparable")
                self.assertEqual(replay(dict(pair,after=dict(b,version="1", events=ok if case!="gemini-start"
                                 else [dict(kind="version",ms=1,output="1")])))["status"], "unstable")
