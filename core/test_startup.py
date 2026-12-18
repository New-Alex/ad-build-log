"""First run diagnostics from the public CLI."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import tomllib
import unittest


class StartupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="проба beta ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "cards.sqlite"

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, "-B", "-m", "ad_build_log", *args],
                              capture_output=True, timeout=25, encoding="utf8",
                              env=dict(os.environ, **env))

    def test_git_required_before_creating_sample(self):
        for command in ("booking", "example"):
            with self.subTest(command=command):
                target = self.root / command
                result = self.cli(command, target, PATH="", PYTHONUTF8="1")
                self.assertIn("Git is required", result.stderr)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(target.exists())

    def test_occupied_port(self):
        with socket.socket() as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            sock.bind(("127.0.0.1",0))
            sock.listen()
            port = str(sock.getsockname()[1])
            result = self.cli("panel","--db",self.db,"--port",port)
        self.assertNotIn("Traceback",result.stderr)
        self.assertIn(port,result.stderr)
        self.assertIn("--port 0",result.stderr)
        self.assertEqual(result.returncode,2)

    def test_settings_pipe(self):
        for agent in ("claude-code","gemini","cursor","codex"):
            with self.subTest(agent=agent):
                result = self.cli("mcp-config","--agent",agent,"--db",self.db,
                                  PYTHONIOENCODING="ascii")
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertIn("проба",result.stdout)
                self.assertIn("# ",result.stderr)
                cfg = (tomllib.loads(result.stdout)["mcp_servers"] if agent=="codex"
                       else json.loads(result.stdout)["mcpServers"])
                self.assertIn(str(self.db.resolve()),cfg["build-log"]["args"])
