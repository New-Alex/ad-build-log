"""Windows Store Python can run through an app execution alias."""
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from check_evidence import materialize_base, validate_check
from process_tree import run_command


@unittest.skipUnless(sys.platform == "win32", "Windows launcher")
class PythonAliasTests(unittest.TestCase):
    def test_store_venv_cannot_report_a_false_stop(self):
        with patch.object(sys, "base_prefix", r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.Python.3.12_test"), \
                patch.object(sys, "prefix", r"C:\sample\.venv"), tempfile.TemporaryFile() as out:
            with self.assertRaisesRegex(OSError, "python.org"):
                run_command(dict(argv=[sys.executable, "-V"], cwd=".", timeout=10), out, out)

    def test_windows_base_names(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("nul.txt", "COM¹.txt", "CONOUT$", "sub/aux .py", "bad.", "bad ", "a?b", "ab:stream"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    materialize_base(root, "", root, {}, {name: b""})
            safe = {"sub/console.py": b"pass", "COM10.txt": b"example"}
            materialize_base(root, "", root, {}, safe)
            for name, content in safe.items():
                self.assertEqual((root / name).read_bytes(), content)

    def test_running_python_alias(self):
        resolve = Path.resolve
        python = Path(sys.executable)

        def strict_resolution(path, strict=False):
            if path == python and strict:
                error = OSError("Cannot resolve an app execution alias")
                error.winerror = 1920
                raise error
            return resolve(path, strict=strict)

        check = dict(argv=["{python}", "-V"], version="1", cwd=".", timeout=5)
        with patch.object(Path, "resolve", strict_resolution), \
                patch.object(stat, "IO_REPARSE_TAG_APPEXECLINK", python.stat().st_reparse_tag):
            result = validate_check(check, Path.cwd())
            self.assertEqual(result["argv"], [str(python), "-V"])
            self.assertEqual(validate_check(dict(check, argv=[str(python)]), Path.cwd())["argv"], [str(python)])
            with patch.object(stat, "IO_REPARSE_TAG_APPEXECLINK", -1), self.assertRaises(OSError):
                validate_check(dict(check, argv=[str(python)]), Path.cwd())
