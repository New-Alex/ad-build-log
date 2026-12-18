import unittest
from pairs import compare, export


def sample():
    cases = [dict(name="Booking B", input="cancel A", expected=True),
             dict(name="Radar", input=["A", "B", "A"], expected=["A", "B"]),
             dict(name="Reject ms", input={"ms": 1}, expected="expected seconds")]
    a = dict(revision="main", warmup=1, environment="test", dependencies=3,
             ms=[10]*5, inputs=[c["input"] for c in cases],
             outputs=[False, ["A"], "expected seconds"])
    b = dict(a, revision="topic", dependencies=2, outputs=[True, ["A", "B"], 1])
    return dict(title="Review", cases=cases, before=a, after=b, limit_percent=20)


class PairTests(unittest.TestCase):
    def test_examples(self):
        pair = sample()
        result = compare(pair)
        self.assertEqual([x["result"] for x in result["cases"]], ["fixed","fixed","regression"])
        self.assertEqual(result["status"], "behavior changed")
        pair["after"]["outputs"][2] = "expected seconds"
        self.assertEqual(compare(pair)["status"], "matches examples")
        pair["after"]["outputs"][0] = 1
        self.assertEqual(compare(pair)["status"], "behavior changed")

    def test_conditions(self):
        for key, value in [("environment", "arm"), ("inputs", []), ("warmup", 2)]:
            p = sample()
            p["after"][key] = value
            self.assertEqual(compare(p)["status"], "incomparable")
        p = sample()
        p["after"]["ms"] = [1]*4
        with self.assertRaises(ValueError):
            compare(p)
        for samples, result in [([12]*5, "within limit"), ([13]*5,"slower"), ([10]*4+[90],"review noise")]:
            p["after"]["ms"] = samples
            self.assertEqual(compare(p)["timing"], result)

    def test_precision(self):
        import json
        from pairs import parse
        p = sample()
        p["cases"][2]["expected"] = 9007199254740992
        p["after"]["outputs"][2] = 9007199254740993
        self.assertEqual(compare(parse(json.dumps(p)))["status"], "behavior changed")
        p["before"]["ms"] = [1e-310]*5
        with self.assertRaises(ValueError):
            compare(p)
        for raw in ('{"id":1,"id":2}', '1.00000000000000001'):
            with self.assertRaises(ValueError):
                parse(raw)

    def test_offline(self):
        p = sample()
        p["title"] = "<script>bad()</script>"
        for side in ("before","after"):
            p[side].update(png="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", viewport=[1,1],browser="Chrome")
        output = export(p, compare(p))
        self.assertNotIn("<script>", output)
        self.assertEqual(output.count("<img "), 2)
        p["after"]["viewport"] = [2,1]
        with self.assertRaises(ValueError):
            compare(p)
