import os
from pathlib import Path
import subprocess
import sys
import unittest


@unittest.skipUnless(os.name == "nt", "Windows Job Object")
class ProcessTreeTests(unittest.TestCase):
    def test_check_finishes_when_parent_is_detached(self):
        script = """
import sys
import tempfile
from process_tree import run_command
with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
    result = run_command({
        'argv': [sys.executable, '-c', 'print("validator ready")'],
        'cwd': '.', 'timeout': 20,
    }, stdout, stderr)
    stdout.seek(0)
    print(repr(result), stdout.read().decode("utf-8").strip())
"""
        child = subprocess.run(
            [sys.executable, "-B", "-c", script], cwd=Path(__file__).resolve().parent,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.DETACHED_PROCESS, check=True, text=True, timeout=30,
        )
        self.assertEqual(child.stdout.strip(), "(0, 'completed', None, None) validator ready")
