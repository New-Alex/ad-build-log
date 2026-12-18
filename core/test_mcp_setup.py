"""Exercise the generated commands from an unrelated client directory."""
import json
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest

from mcp_server import CLIENTS, setup_preview


class SetupTests(unittest.TestCase):
    def test_active_older_than_last_hundred(self):
        import os
        import sqlite3
        from mcp_server import connections
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE review_clients(client,model,role,last_seen,connected,pid)")
        db.executemany("INSERT INTO review_clients VALUES (?, 'x', 'executor', ?, ?, ?)",
                       [(str(i),i,int(i == 0),os.getpid()) for i in range(102)])
        rows = connections(db)
        self.assertEqual(len(rows),100)
        self.assertTrue(rows[0]["connected"])
        self.assertEqual(rows[0]["client"],"0")

    def test_stdio_from_client_directory(self):
        with tempfile.TemporaryDirectory(prefix="проект MCP ") as folder:
            root = Path(folder)
            db = root / "cards.sqlite"
            (root / "ad_build_log.py").write_text("raise RuntimeError('shadowed')", encoding="utf8")
            for agent in CLIENTS:
                with self.subTest(agent=agent):
                    data = setup_preview(db, agent, "reviewer")
                    raw = data["snippet"]
                    config = (tomllib.loads(raw)["mcp_servers"] if agent == "codex"
                              else json.loads(raw)["mcpServers"])["build-log"]
                    messages = [
                        dict(id=1,method="initialize",params=dict(protocolVersion="2025-11-25",
                             clientInfo=dict(name=agent, version="fixture"),capabilities={})),
                        dict(method="notifications/initialized"),
                        dict(id=2,method="tools/list"),
                        dict(id=3,method="tools/call",params=dict(name="list_cards",arguments={})),
                    ]
                    stream = "".join(json.dumps(dict(m,jsonrpc="2.0"))+"\n" for m in messages)
                    p = subprocess.run([config["command"],*config["args"]],cwd=root,input=stream,
                                       text=True,encoding="utf8",capture_output=True,timeout=30)
                    self.assertEqual(p.returncode,0,p.stderr)
                    results = [json.loads(line)["result"] for line in p.stdout.splitlines()]
                    names = {t["name"] for t in results[1]["tools"]}
                    self.assertIn("list_cards",names)
                    self.assertFalse(names & {"close","accept"})
                    self.assertFalse(results[2].get("isError"))
                    self.assertTrue(db.exists())
