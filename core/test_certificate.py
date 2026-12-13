import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import sys

import certificate
import github_delivery
import history_chain
from acceptance import Acceptance


class CertificateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "example"))
        import make_example
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.root = Path(cls.folder.name)
        repo = make_example.demo(cls.root / "demo")
        make_example.git(repo, "switch", "fix")
        cls.app = Acceptance(cls.root / "demo.cards.sqlite")
        cls.db = cls.app.db
        cls.addClassCleanup(cls.db.close)
        cls.app.run("T-12")
        cls.config = cls.root / "demo.checks.json"
        settings = json.loads(cls.config.read_text())
        settings["github"] = {"comment": True, "check_run": True, "pr": "example/demo#3"}
        cls.config.write_text(json.dumps(settings))
        with patch.object(github_delivery, "api", side_effect=OSError("private text")):
            cls.app.close("T-12", "Owner", "<script>changed</script>", ["C1", "C2"])

    def test_delivery_error_does_not_reopen(self):
        report = self.app.snapshot("T-12")
        self.assertTrue(report["closed"])
        self.assertIn("failed", report["publications"][0]["result"])
        self.assertNotIn("private text", str(report["publications"]))

    def test_redelivery(self):
        head = certificate.export(self.app, "T-12")["commit"]
        with patch.object(github_delivery, "api", side_effect=[
                {"head":{"sha":head}}, {"id":12}, {"id":13},
                {"head":{"sha":head}}, {"id":12}, {"id":13}]) as api:
            github_delivery.publish(self.app, "T-12")
            github_delivery.publish(self.app, "T-12")
        self.assertEqual([call.args[0] for call in api.call_args_list],
                         ["GET","POST","POST","GET","PATCH","PATCH"])
        self.assertTrue(api.call_args_list[-2].args[1].endswith("/comments/12"))
        self.assertTrue(api.call_args_list[-1].args[1].endswith("/check-runs/13"))

    def test_export(self):
        data = certificate.export(self.app, "T-12")
        self.assertTrue(data["accepted"])
        self.assertIn("mutations", str(data["criteria"]))
        self.assertNotIn("<script>", certificate.render(data, "html"))
        self.assertIn(data["history"], certificate.render(data, "md"))
        path = self.root / "cert.json"
        path.write_text(certificate.render(data, "json"), encoding="utf-8")
        certificate.verify(self.app, path)
        data["goal"] = "Edited"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "differs"):
            certificate.verify(self.app, path)

    def test_external_change(self):
        for table, sql in [
            ("tasks", "UPDATE tasks SET goal='changed'"),
            ("criteria", "DELETE FROM criteria WHERE id='C1'"),
            ("decisions", "UPDATE decisions SET who='someone'"),
            ("attempts", "UPDATE attempts SET exit_code=8"),
            ("evidence", "UPDATE evidence SET passed=0"),
            ("tasks", "UPDATE history SET seq=0 WHERE seq=1"),
            ("tasks", "UPDATE history SET hash='x' WHERE seq=1")]:
            with self.subTest(table=table):
                db = sqlite3.connect(":memory:")
                try:
                    self.db.backup(db)
                    db.execute(sql)
                    with self.assertRaisesRegex(ValueError, table+" ID .* at "):
                        history_chain.verify(db)
                finally:
                    db.close()
