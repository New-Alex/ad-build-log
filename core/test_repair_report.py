import sqlite3
from types import SimpleNamespace
import unittest
from database_schema import initialize
from repair_report import project, record


class RepairTests(unittest.TestCase):
    def test_mixed(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        initialize(db,"2026-12-01")
        app = SimpleNamespace(db=db)
        for i, cost in enumerate(["0.10","0.20","1.15",None,"100"],1):
            db.execute("INSERT INTO tasks VALUES (?,'goal',?,'base','missing-file','check')",
                       (str(i),"other" if i==5 else "same"))
            db.execute("""INSERT INTO runs(task,executor,status,started,argv,cwd,exe,prompt)
                       VALUES (?,'codex','completed','2026-12-01','[]','','','')""",(str(i),))
            if cost:
                db.execute("""INSERT INTO usage_requests(run,provider,scope,request_id,charge_amount,
                        charge_currency,source) VALUES (?,'X','S',?,?,?,'file')""",
                        (i,str(i),cost,"EUR" if i==3 else "USD"))
            db.commit()
            record(app,str(i),"A",dict(event="repair",ref="a",reason="import",run=i))
        record(app,"1","B",dict(event="repair",ref="b",reason="fixture",run=1))
        event = dict(event="return",ref="q",reason="import")
        for _ in range(2):
            record(app,"1","C",event)
        record(app,"2","A",dict(event,event="rejected"))
        with self.assertRaises(ValueError):
            record(app,"2","A",dict(event,event="repair",run=1))
        result = project(db,"1")
        self.assertEqual(result["recorded"], {"USD":"0.30","EUR":"1.15"})
        self.assertEqual(result["unknown_prices"], 1)
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "checks.json"
            db.execute("UPDATE tasks SET config=?", (str(config),))
            db.commit()
            for raw in ("[]", '{"executors":{"codex":null}}', '{"executors":1}'):
                config.write_text(raw)
                self.assertEqual(project(db,"1"),result)
        self.assertEqual(result["distinct_runs"], 4)
        self.assertEqual(result["returns"], 1)
        self.assertEqual(result["rejected_hypotheses"], 1)
        self.assertEqual(result["reasons"]["import"], 6)
        record(app,"1","D",dict(event,event="void"))
        self.assertEqual(project(db,"1")["returns"],0)
        record(app,"1","E",event)
        self.assertEqual(project(db,"1")["returns"],1)
