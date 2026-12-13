import concurrent.futures
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from process_tree import process_alive, run_command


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


class CheckIsolationTests(unittest.TestCase):
    def test_denied_group_probe_checks_for_live_members(self):
        from unittest.mock import Mock, patch
        from process_tree import _empty
        process = Mock(pid=123)
        # create=True also exercises the decision on Windows.
        with patch("os.killpg", side_effect=PermissionError, create=True):
            for members, expected in ((False, True), (True, False), (None, False)):
                with patch("process_tree._live_members", return_value=members):
                    self.assertEqual(_empty(process, 0), expected)

    def test_private_temp_and_port(self):
        program = """
import os, socket, tempfile, time
port = int(os.environ["ADBL_PORT"])
folder = tempfile.gettempdir()
assert all(os.environ[key] == folder for key in ("TEMP", "TMPDIR", "TMP"))
with socket.socket() as server:
    server.bind(("127.0.0.1", port))
    print(port, folder)
    time.sleep(0.35)
"""
        def check(i):
            with tempfile.TemporaryFile() as output:
                result = run_command({"argv": [sys.executable, "-c", program], "cwd": ".", "timeout": 30},
                                     output, output)
                output.seek(0)
                data = output.read().decode("utf-8").strip()
                self.assertEqual(result, (0, "completed", None, None), data)
                return data.split(" ", 1)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(check, range(2))
        self.assertNotEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1])
        self.assertFalse(any(Path(item[1]).exists() for item in (first, second)))

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_timeout_stops_child_and_term_resistant_grandchild(self):
        grandchild = """
import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), os.getpgrp(), flush=True)
time.sleep(60)
"""
        child = f"""
import os, sys, subprocess
print(os.getpid(), os.getpgrp(), flush=True)
subprocess.call([sys.executable, "-c", {grandchild!r}])
"""
        with tempfile.TemporaryFile() as log:
            result = run_command({"argv": [sys.executable, "-c", child], "cwd": ".", "timeout": 3}, log, log)
            log.seek(0)
            leader, descendant = [list(map(int, line.split())) for line in log.readlines()]
        self.assertEqual(result[1], "timeout")
        self.assertTrue(result[3])
        self.assertEqual(leader[0], leader[1])
        self.assertEqual(leader[1], descendant[1])
        self.assertNotEqual(leader[1], os.getpgrp())
        self.assertFalse(process_alive(leader[0]))
        self.assertFalse(process_alive(descendant[0]))
