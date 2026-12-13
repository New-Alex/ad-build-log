"""Portable byte fingerprints, session paths and practice checks."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from check_evidence import fingerprint_from_paths, worktree_paths
from session_usage import source_dir


class PlatformTests(unittest.TestCase):
    def test_byte_fingerprint(self):
        expected = "56d34d51e54ce9f0f9b1c234940b47c11d6e0fb147abf45d64f77e6debde31f2"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            subprocess.run(["git", "init", "-q"], check=True, cwd=root)
            file = root / "demo.py"
            file.write_bytes(b"x = 1\r\n")

            def digest():
                return fingerprint_from_paths(root, {"argv": ["{python}"], "cwd": "."},
                                              "a" * 40, worktree_paths(root)[0], set())[0]

            for mode in ("true", "input", "false"):
                subprocess.run(["git", "config", "core.autocrlf", mode], cwd=root, check=True)
                self.assertEqual(digest(), expected)
            file.write_bytes(b"x = 1\n")
            self.assertNotEqual(digest(), expected)

    def test_host_case_rules(self):
        from check_evidence import protected_names
        names = ["Tests/test_a.py", "tests/test_b.py"]
        expected = names if os.name == "nt" else names[1:]
        self.assertEqual(list(protected_names(names, ["tests/**"])), expected)

    def test_default_paths(self):
        with patch.object(os, "environ", {}), patch.object(Path, "home", return_value=Path.cwd()):
            for name in ("codex", "claude", "gemini"):
                self.assertEqual(source_dir(name), Path.cwd() / ("." + name))
            self.assertEqual(source_dir("cursor").name, "Cursor")
            with patch.object(sys, "platform", "darwin"):
                self.assertEqual(source_dir("cursor"), Path.cwd() / "Library/Application Support/Cursor")

    @unittest.skipUnless(os.environ.get("ADBL_PRACTICE") == "1", "Set ADBL_PRACTICE=1 for installed tools")
    def test_examples(self):
        for lang, tool in (("python", sys.executable), ("node", "node"), ("go", "go"), ("rust", "cargo")):
            if not shutil.which(tool):
                print("Unavailable:", lang)
                continue
            with self.subTest(lang=lang), tempfile.TemporaryDirectory() as folder:
                repo = Path(folder) / "sample"
                def cli(*args):
                    print(lang, *args, flush=True)
                    subprocess.run(["ad-build-log", *args], check=True, timeout=600)

                cli("example", repo, "--lang", lang)
                cli("init", repo, "--yes", "--config", repo.with_suffix(".generated.json"))
                subprocess.run(["git", "-C", repo, "switch", "fix"], check=True)
                db = repo.with_suffix(".cards.sqlite")
                cli("--db", db, "check", "T-12")
                import json
                status = json.loads(subprocess.check_output(
                    ["ad-build-log", "--db", db, "status", "T-12"]))
                manual = []
                for c in status["criteria"]:
                    self.assertIn(c["state"], ("confirmed", "protected"))
                    if c["state"] == "protected" or c.get("risk_reasons"):
                        manual.extend(["--manual", c["id"]])
                cli("--db", db, "close", "T-12", "--who", "Tester", "--basis", "Reviewed the change", *manual)
                cli("--db", db, "verify-history", "T-12")
