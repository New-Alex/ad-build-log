"""Regression cases for projects using JavaScript test runners and Git links."""
from pathlib import Path
import os
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

import check_evidence as checks
import junit_report
import runner_results


class ProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.file = self.root / "one.test.js"
        self.file.write_text("it('adds', () => expect(x).toBe(2));\n", encoding="utf8")

    def lookup(self, *rows, runner="vitest"):
        xml = ET.Element("testsuite")
        xml.extend(rows)
        report = self.root / "test.xml"
        ET.ElementTree(xml).write(report)
        check = {"runner": runner, "report": "junit", "cwd": str(self.root)}
        cases, _ = checks.read_test_results(check, self.root, (), report, int(bool(xml.findall(".//failure"))))
        return checks.test_lookup(cases, check, self.root)

    def row(self, name="outer > inner > adds", file="one.test.js"):
        return ET.Element("testcase", classname=file, name=name)

    def test_vitest_selectors(self):
        lookup = self.lookup(self.row())
        for title in ("adds", "outer > inner > adds"):
            for prefix in ("", "one.test.js::"):
                self.assertEqual(lookup(prefix + title)["status"], "ok")
        self.assertIn("one.test.js::outer > inner > adds", lookup("add")["reason"])
        self.assertEqual(lookup("other.js::adds")["status"], "missing")

    def test_ambiguous_names(self):
        for other in (self.row("other > adds"), self.row(file="two.test.js")):
            result = self.lookup(self.row(), other)("adds")
            self.assertEqual(result["status"], "ambiguous")
            self.assertIn("one.test.js::outer > inner > adds", result["reason"])
            self.assertIn(other.get("classname") + "::" + other.get("name"), result["reason"])

    def test_jest_and_node(self):
        node = ET.Element("testcase", classname="test", file=str(self.file), name="adds")
        self.assertEqual(self.lookup(node, runner="node")("adds")["status"], "ok")
        report = self.root / "result.json"
        case = dict(title="adds", fullName="suite adds", status="passed")
        report.write_text(json.dumps(dict(numTotalTests=1, testResults=[
            dict(name=str(self.file), assertionResults=[case])])), encoding="utf8")
        results = runner_results.jest(report, self.root, self.root)
        lookup = checks.test_lookup(results, {"runner": "jest"}, self.root)
        self.assertEqual(lookup("one.test.js::adds")["status"], "ok")

    def test_vitest_assertion(self):
        row = self.row()
        ET.SubElement(row, "failure", type="AssertionError", message="expected 1 to be 2").text = (
            "AssertionError: expected 1 to be 2\n ❯ one.test.js:1:24")
        self.assertEqual(self.lookup(row)(row.get("name")).get("classification"), "assertion")
        self.file.write_text("beforeEach(() => expect(x).toBe(2));", encoding="utf8")
        self.assertNotIn("classification", self.lookup(row)(row.get("name")))

    def test_other_failures_stay_manual(self):
        for kind in ("TypeError", "ReferenceError", "SyntaxError", "ImportError", "ProjectError"):
            row = self.row()
            ET.SubElement(row, "failure", type=kind, message="expected result").text = (
                kind + ": expected result\n ❯ one.test.js:1:24")
            self.assertNotIn("classification", self.lookup(row)(row.get("name")))

    def git(self, *args, data=None):
        return subprocess.check_output(["git", *args], cwd=self.root, input=data).decode().strip()

    def test_git_link_and_fallback(self):
        self.git("init", "-q")
        self.git("add", self.file.name)
        blob = self.git("hash-object", "-w", "--stdin", data=b"one.test.js")
        self.git("update-index", "--add", "--cacheinfo", "120000," + blob + ",alias")
        tree = self.git("write-tree")
        modes = checks.base_tree(self.root, tree)
        dest = self.root / "base"
        dest.mkdir()
        notes = []
        with patch.object(Path, "symlink_to", side_effect=PermissionError):
            checks.materialize_base(self.root, tree, dest, modes, {}, replacements=notes)
        self.assertEqual((dest / "alias").read_bytes(), b"one.test.js")
        self.assertEqual(notes, ["alias"])
        with self.assertRaises(ValueError):
            checks.base_overlay(self.root, tree, modes, ["alias"], [])

    def test_link_boundaries(self):
        for links in ({"a": "/tmp/x"}, {"a": "../x"}, {"a": "C:/x"}, {"a": "a"},
                      {"a": "b", "b": "a"}, {"a": "b/x", "b": "../out"}):
            with self.subTest(links=links), self.assertRaises(ValueError):
                with patch.object(checks, "baseline_files", return_value={
                    k: v.encode() for k, v in links.items()
                }):
                    with tempfile.TemporaryDirectory() as dest:
                        checks.materialize_base(self.root, "base", Path(dest), dict.fromkeys(links, "120000"), {})

    def test_live_link_fingerprint(self):
        alias = self.root / "alias"
        try:
            alias.symlink_to("one.test.js")
        except OSError as error:
            self.skipTest(str(error))
        def fingerprint():
            return checks.fingerprint_from_paths(self.root, {}, "head", {"alias"}, set())[0]
        first = fingerprint()
        alias.unlink()
        alias.symlink_to("two.test.js")
        self.assertNotEqual(first, fingerprint())

    def test_fingerprint_uses_link_text_even_without_link_privileges(self):
        real = os.readlink
        with patch.object(Path, "is_symlink", return_value=True), patch("os.readlink") as read:
            def digest(target):
                read.side_effect = lambda path, **kw: target if Path(path).name == "alias" else real(path, **kw)
                return checks.fingerprint_from_paths(self.root, {}, "head", {"alias"}, set())[0]
            self.assertNotEqual(digest("one"), digest("two"))

    def test_duplicate_titles_do_not_hide_a_failed_test(self):
        row = self.row("adds")
        failed = self.row("group > adds")
        ET.SubElement(failed, "failure", type="TypeError", message="broken")
        lookup = self.lookup(row, failed)
        self.assertEqual(lookup("adds")["status"], "ambiguous")
        self.assertEqual(lookup("one.test.js::group > adds")["status"], "FAIL")

    def test_submodules_still_block_comparison(self):
        with patch.object(checks, "git", return_value=b"160000 commit deadbeef\tmodule\0"):
            with self.assertRaisesRegex(ValueError, "Unsupported file"):
                checks.base_tree(self.root, "HEAD")

    def test_missing_lists_at_most_three_names(self):
        lookup = self.lookup(*(self.row(f"group > test {i}") for i in range(6)))
        result = lookup("unknown")
        self.assertEqual(result["status"], "missing")
        self.assertEqual(result["reason"].count("one.test.js::"), 3)

    def test_nested_base_and_probe_links_use_native_target(self):
        with patch.object(Path, "symlink_to", autospec=True) as create:
            checks.write_links(self.root, {"web/util.js": "../shared/util.js"}, [])
            create.assert_called_once_with(self.root / "web/util.js", os.path.join("..", "shared", "util.js"),
                                           target_is_directory=False)
            with self.assertRaises(ValueError):
                checks.write_links(self.root, {"web/bad": r"..\shared\util.js"}, [])

    def fake_link(self, name, target):
        link = self.root / name
        link.parent.mkdir(parents=True, exist_ok=True)
        original, read = Path.is_symlink, os.readlink
        self.enterContext(patch.object(Path, "is_symlink", lambda p: p == link or original(p)))
        self.enterContext(patch("os.readlink", side_effect=lambda p, **kw: target if Path(p) == link else read(p, **kw)))

    def test_checkout_link_matches_git_blob(self):
        target = os.path.join("..", "one.test.js")
        name = "web/test.js"
        self.fake_link(name, target)
        checks.fingerprint_from_paths(self.root, {}, "head", {name, self.file.name}, set())
        self.assertEqual(checks.marked_changes(self.root, {name}, {name: b"../one.test.js"}), set())

    def test_hidden_directory_escape(self):
        self.fake_link("leak", "cache/x")
        resolve = Path.resolve
        def through_cache(path, *args, **kwargs):
            if path in (self.root / "leak", self.root / "cache/x"):
                return self.root.parent / "outside/x"
            return resolve(path, *args, **kwargs)
        with patch.object(Path, "resolve", through_cache), self.assertRaisesRegex(ValueError, "outside"):
            checks.fingerprint_from_paths(self.root, {}, "head", {"leak"}, {"cache"})

    def test_hidden_file_content_invalidates_link_evidence(self):
        self.fake_link("alias", "config.txt")
        def digest(text):
            (self.root / "config.txt").write_text(text, encoding="utf8")
            return checks.fingerprint_from_paths(self.root, {}, "head", {"alias"}, {"config.txt"})[0]
        self.assertNotEqual(digest("one"), digest("two"))
