"""Repository fingerprints and test evidence for a card."""

import ast
import difflib
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from itertools import batched
from datetime import datetime, timezone
from process_tree import run_command
import junit_report
import js_evidence
import runner_results
from runner_diagnostics import base_diagnostic_review, classify_failure, diagnostic, unittest_sections


STATES = {
    "unchecked": "not checked",
    "failed": "failed",
    "confirmed": "confirmed",
    "stale": "needs a new check",
    "protected": "test changed, manual review needed",
}
TEST_LINE = re.compile(
    r"^(\S+) \(([^()]+)\)(?:\n[^\n]*?)? \.\.\. "
    r"(ok|FAIL|ERROR|skipped [^\n]*|expected failure|unexpected success)$", re.M,
)
TEST_FAILURE = re.compile(
    r"^={70}\r?\n(FAIL|ERROR): (\S+) \(([^()]+)\)\r?\n(?:[^\n]+\n)?-{70}\r?\n(.*?)"
    r"(?=^={70}\r?\n(?:FAIL|ERROR|UNEXPECTED SUCCESS): |\Z)",
    re.M | re.S,
)
TEST_BLOCK = re.compile(r"^={70}\r?\n(?:FAIL|ERROR|UNEXPECTED SUCCESS): ", re.M)
TEST_FOOTER = re.compile(
    r"^Ran (\d+) tests? in [^\n]+\n(?:\s*\n)*(?:OK|FAILED)(?: \(([^\n]*)\))?$",
    re.M,
)


def unittest_blocks(output):
    """Return the text before the footer and whether its failure blocks match the footer's totals.

    A message can contain a separator or a whole fake block. unittest does not escape it, so the
    totals are the only way to notice that a block was added or cut short.
    """
    footers = list(TEST_FOOTER.finditer(output))
    if len(footers) != 1:
        return output, False
    body = output[:footers[0].start()]
    totals = {name: int(count) for name, count in re.findall(r"([a-z ]+)=(\d+)", footers[0][2] or "")}
    totals = {name.strip(): count for name, count in totals.items()}
    expected = (totals.get("failures", 0) + totals.get("errors", 0)
                + bool(totals.get("unexpected successes", 0)))
    return body, len(TEST_BLOCK.findall(body)) == expected


def pr_of(row):
    """PR reference of a criterion; databases made before PR criteria have no such column."""
    return row["pr"] if "pr" in row.keys() else None


def now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def require_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}: a non-empty string is required")
    return value


def outside_repo(path, repo):
    if path.resolve().is_relative_to(repo.resolve()):
        raise ValueError("The database and logs must be outside the checked repository")


def git(repo, *args, input=None):
    stdin = {"stdin": subprocess.DEVNULL} if input is None else {"input": input}
    return subprocess.run(
        ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(repo), *args], capture_output=True, check=True,
        **stdin,
    ).stdout


def git_paths(output):
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


# Files that can turn a run green without touching a test file: shared fixtures, pytest
# options such as -k filters or skip rules. A change to any of them needs the owner's review.
ALWAYS_PROTECTED = ("tests/**", "conftest.py", "*/conftest.py", "pytest.ini", "*/pytest.ini",
                    "pyproject.toml", "setup.cfg", "tox.ini")


def worktree_paths(repo):
    """List paths for the fingerprint, and identify untracked and specially marked paths."""
    files, untracked, marked = set(), set(), set()
    for item in git_paths(git(repo, "ls-files", "-v", "-co", "--exclude-standard", "-z")):
        tag, filename = item.split(" ", 1)
        files.add(filename)
        if tag == "?":
            untracked.add(filename)
        if tag.islower() or tag == "S":
            marked.add(filename)
    return files, untracked, marked


def base_changes(repo, base):
    return set(git_paths(git(repo, "diff", "--no-renames", "--name-only", "-z", base, "--")))


def worktree_link(repo, name):
    """Use Git spelling for links read from disk, never repair malformed Git blobs."""
    path = repo / name
    if not path.parent.resolve().is_relative_to(repo):
        raise ValueError(f"Path outside the repository: {name}")
    target = os.readlink(path).replace(os.sep, "/")
    if Path(target).anchor:
        raise ValueError(f"Unsafe symbolic link target: {name}")
    # A component absent from the Git inventory may itself be an ignored link.
    actual = (path.parent / target).resolve()
    if not actual.is_relative_to(repo) or not path.resolve().is_relative_to(repo):
        raise ValueError(f"Symbolic link outside the repository: {name}")
    if any(part.lower() == ".git" for part in actual.relative_to(repo).parts):
        raise ValueError(f"Unsafe symbolic link target: {name}")
    return target, actual


def marked_changes(repo, marked, baselines):
    # Git diff can omit paths marked assume-unchanged or skip-worktree.
    changed = set()
    for filename in marked:
        if (repo / filename).is_symlink():
            actual = os.fsencode(worktree_link(repo, filename)[0])
        else:
            path = path_in_repo(repo, filename)
            actual = path.read_bytes() if path.is_file() else None
        if actual != baselines[filename]:
            changed.add(filename)
    return changed


def changed_paths(repo, base):
    _, untracked, marked = worktree_paths(repo)
    paths = base_changes(repo, base) | untracked
    hidden = marked - paths
    return sorted(paths | marked_changes(repo, hidden, baseline_files(repo, base, hidden)))


PYTEST_FILES = {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}
CACHE_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def protected_names(paths, patterns):
    # Match using host path conventions, retain the original spelling for Git.
    patterns = tuple(os.path.normcase(pattern) for pattern in patterns)
    for name in paths:
        key = os.path.normcase(name)
        if any(fnmatch.fnmatchcase(key, pattern) for pattern in patterns):
            yield name


def ignored_paths(repo):
    """Files Git ignores. They are not in the diff, yet pytest still loads an ignored conftest.py.

    Caches that every test run writes (__pycache__, .pytest_cache, *.pyc) are left out.
    """
    return [name for name in git_paths(git(repo, "ls-files", "-o", "-i", "--exclude-standard", "-z"))
            if not CACHE_PARTS.intersection(name.split("/")) and not name.endswith((".pyc", ".pyo"))]


def baseline_bytes(repo, base, filename):
    kind = git(repo, "ls-tree", base, "--", filename)
    if not kind:
        return None
    if kind.split(b" ", 2)[1] != b"blob":
        raise ValueError(f"Expected a file in the base revision: {filename}")
    return git(repo, "show", f"{base}:{filename}")


def baseline_files(repo, base, filenames):
    """Read baseline blobs together, preserving literal paths and arbitrary blob contents."""
    if not filenames:
        return {}
    requests = {name: os.fsencode(f"{base}:{name}") for name in sorted(filenames)}
    try:
        output = git(repo, "cat-file", "--batch", "-Z", input=b"\0".join(requests.values()) + b"\0")
    except subprocess.CalledProcessError as error:
        if error.returncode != 129:
            raise
        # Older Git versions have no NUL-terminated output mode.
        return {name: baseline_bytes(repo, base, name) for name in requests}

    files, offset = {}, 0
    for name, query in requests.items():
        end = output.index(b"\0", offset)
        header = output[offset:end]
        offset = end + 1
        if header == query + b" missing":
            files[name] = None
            continue
        _, kind, size = header.split(b" ")
        if kind != b"blob":
            raise ValueError(f"Expected a file in the base revision: {name}")
        end = offset + int(size)
        files[name] = output[offset:end]
        offset = end + 1
    return files


def path_in_repo(repo, filename):
    repo = repo.resolve()
    relative = Path(filename)
    path = (repo / relative).resolve()
    if (not filename or relative.is_absolute() or relative.as_posix() != filename
            or any(part in ("..", ".git") for part in relative.parts)
            or not path.is_relative_to(repo) or path == repo
            or any(part.lower() == ".git" for part in path.relative_to(repo).parts)):
        raise ValueError("The path must be inside the Git working tree")
    return path


def diff_for_path(repo, base, filename):
    path = path_in_repo(repo, filename)
    diff = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", base, "--", filename)
    if not diff and path.is_file() and filename in git_paths(
        git(repo, "ls-files", "-o", "--exclude-standard", "-z", "--", filename)
    ):
        result = subprocess.run(
            ["git", "-C", str(repo), "diff", "--no-index", "--no-ext-diff",
             "--no-textconv", "--", "/dev/null", filename],
            capture_output=True, stdin=subprocess.DEVNULL,
        )
        if result.returncode not in (0, 1):
            result.check_returncode()
        diff = result.stdout
    if not diff and filename in changed_paths(repo, base):
        baseline = baseline_bytes(repo, base, filename)
        current = path.read_bytes() if path.is_file() else b""
        return "".join(difflib.unified_diff(
            (baseline or b"").decode("utf-8", errors="replace").splitlines(keepends=True),
            current.decode("utf-8", errors="replace").splitlines(keepends=True),
            fromfile=f"a/{filename}", tofile=f"b/{filename}",
        ))
    return diff.decode("utf-8", errors="replace")


def can_contain_tests(name):
    return Path(name).suffix in {".py", ".rs", ".go", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}


def named_test_paths(repo, files, names, baselines):
    matches = {name: set() for name in names}
    if not names:
        return matches
    for filename in files:
        if not can_contain_tests(filename):
            continue
        if (repo / filename).is_symlink():
            raise ValueError(f"Cannot use a symbolic link as a changed test source: {filename}")
        path = path_in_repo(repo, filename)
        baseline = baselines[filename] or b""
        current = path.read_bytes() if path.is_file() else b""
        for content in (baseline, current):
            if not filename.endswith(".py"):
                source = content.decode("utf-8", errors="replace")
                for name in names:
                    short = name.rsplit("::", 1)[-1].rsplit("/", 1)[-1]
                    if name.startswith(filename + "::") or re.search(
                        r"(?:\b(?:func|fn)\s+|\b(?:it|test)\s*\(\s*['\"])" + re.escape(short)
                        + r"(?:\b|(?=['\"]))", source
                    ):
                        matches[name].add(filename)
                continue
            try:
                tree = ast.parse(content)
            except (SyntaxError, ValueError):
                continue
            defined = {node.name for node in ast.walk(tree)
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for name in names:
                if junit_report.split_test(name) in defined:
                    matches[name].add(filename)
    return matches


def content_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(repo, check):
    return fingerprint_details(repo, check)[0]


def manifest_changes(old, new_head, new_check, new_records):
    """Describe what differs between a stored manifest and the current tree."""
    changes = []
    if old["head"] != new_head:
        changes.append(f"HEAD {old['head'][:12]} → {new_head[:12]}")
    if old["check_json"] != json.dumps(new_check, ensure_ascii=True, sort_keys=True):
        changes.append("check set changed")
    before = dict(json.loads(old["files"]))
    after = dict(new_records)
    for name in sorted(set(before) | set(after)):
        if name not in after or after[name] is None and before.get(name) is not None:
            changes.append(f"deleted {name}")
        elif name not in before:
            changes.append(f"added {name}")
        elif before[name] != after[name]:
            changes.append(f"modified {name}")
    return changes


def head_revision(repo):
    return git(repo, "rev-parse", "HEAD").strip().decode("ascii")


def fingerprint_details(repo, check):
    files, _, _ = worktree_paths(repo)
    return fingerprint_from_paths(repo, check, head_revision(repo), files, ignored_paths(repo))


def fingerprint_from_paths(repo, check, head, files, ignored):
    repo = repo.resolve()
    # pytest loads these even when Git ignores them, so their content is part of what was checked.
    pytest_files = {name for name in ignored if os.path.normcase(name.rsplit("/", 1)[-1]) in PYTEST_FILES}
    records = []
    links = {}
    included = files | pytest_files
    for name in sorted(included):
        path = repo / name
        if path.is_symlink():
            links[name], target = worktree_link(repo, name)
            digest = hashlib.sha256(b"link\0" + os.fsencode(links[name]))
            relative = target.relative_to(repo).as_posix()
            if relative not in included and target.is_file():
                digest.update(b"\0file\0" + content_hash(target).encode("ascii"))
            elif target.is_dir() and any(p.startswith(relative + "/") and p not in included for p in ignored):
                raise ValueError(f"Symbolic link to directory with ignored files: {name}")
            records.append([name, digest.hexdigest()])
            continue
        if not path.resolve().is_relative_to(repo):
            raise ValueError(f"Path outside the repository: {name}")
        if path.is_dir():
            raise ValueError(f"Nested repository or a folder instead of a file: {name}")
        try:
            digest = content_hash(path)
        except FileNotFoundError:
            digest = None
        records.append([name, digest])
    validate_links(links)
    digest = hashlib.sha256(
        json.dumps([head, check, records], ensure_ascii=True, sort_keys=True).encode("ascii")
    ).hexdigest()
    return digest, head, records


def read_check(task):
    repo = Path(task["repo"]).resolve()
    source = Path(task["config"]).resolve()
    if source.is_relative_to(repo):
        raise ValueError("The check configuration must be outside the repository")
    raw = read_json(source)["checks"][task["check_id"]]
    return validate_check(raw, repo)


def validate_check(raw, repo):
    repo = repo.resolve(strict=True)
    require_text(raw["version"], "version")
    cwd = (repo / require_text(raw["cwd"], "cwd")).resolve(strict=True)
    if not cwd.is_relative_to(repo) or not cwd.is_dir():
        raise ValueError("The working folder must be inside the repository")
    argv = raw["argv"]
    if not isinstance(argv, list) or not argv or any(
        not isinstance(arg, str) or "\0" in arg for arg in argv
    ):
        raise ValueError("argv: a non-empty list of strings is required")
    executable = Path(sys.executable if argv[0] == "{python}" else argv[0])
    if not executable.is_absolute():
        raise ValueError("The executable must be an absolute path or {python}")
    if os.name == "posix":
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("Check command needs an executable file")
    else:
        try:
            executable = executable.resolve(strict=True)
        except OSError as exc:
            # Windows Store can launch this interpreter through an app execution
            # alias even when GetFinalPathNameByHandle fails with ERROR_CANT_ACCESS_FILE.
            if (executable != Path(sys.executable) or getattr(exc, "winerror", None) != 1920
                    or executable.stat().st_reparse_tag != stat.IO_REPARSE_TAG_APPEXECLINK):
                raise
    if not executable.is_file() or (os.name == "nt" and executable.suffix.lower() != ".exe"):
        raise ValueError("Windows needs an .exe executable")
    timeout = raw["timeout"]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout: a positive number of seconds is required")
    check = {"version": raw["version"], "argv": [str(executable), *argv[1:]],
             "cwd": str(cwd), "timeout": timeout}
    runner = raw.get("runner")
    if runner is not None:
        if runner not in runner_results.RUNNERS or raw.get("report") != runner_results.REPORTS.get(runner):
            raise ValueError("runner and report do not match")
        check["runner"] = runner
    if "report" in raw:
        if raw["report"] not in {"junit", "jest"} or (raw["report"] == "jest" and runner != "jest"):
            raise ValueError("report: expected junit or a Jest runner")
        if not any("{report}" in arg for arg in argv[1:]):
            raise ValueError("report requires {report} in argv")
        check["report"] = raw["report"]
    return check


def parse_unittest(output, cwd, repo, *, include_message=False, test_files=()):
    cwd, repo = cwd.resolve(), repo.resolve()
    results = {}
    failures = set()
    body, complete = unittest_blocks(output)

    def repository_frames(frames):
        paths = [((cwd / filename).resolve(), line, method) for filename, line, method in frames]
        return [(f"{path.relative_to(repo).as_posix()}:{line}", method)
                for path, line, method in paths if path.is_relative_to(repo)]

    for name, qualified, status in TEST_LINE.findall(output):
        if status.startswith("skipped "):
            status = "skipped"
        key = qualified if qualified.endswith(f".{name}") else f"{qualified}.{name}"
        results[key] = {"test": name, "status": status}
    for status, name, qualified, trace in TEST_FAILURE.findall(body):
        details = {"test": name, "status": status}
        loader = "._FailedTest" in qualified
        sections = [(head, repository_frames(frames)) for head, frames in unittest_sections(trace, loader=loader)]
        message, local_frames = sections[-1]
        if local_frames:
            details["location"] = local_frames[-1][0]
        if include_message:
            scope = {"setUpClass": "setup", "setUpModule": "setup",
                     "tearDownClass": "teardown", "tearDownModule": "teardown"}.get(name)
            fixture = next((phase for _, frames in sections if frames
                            and (phase := {"setUp": "setup", "tearDown": "teardown"}.get(frames[0][1]))), None)
            phase = "collection" if loader else scope or fixture
            if phase:
                details.update(diagnostic(message, phase))
            else:
                module = qualified.rsplit(".", 2)[0]
                verdicts = [classify_failure(status, head, frames[-1][0] if frames else None, module,
                                             assertion=status == "FAIL" and bool(head) and index == len(sections),
                                             test_files=test_files)
                            for index, (head, frames) in enumerate(sections, 1)]
                # Every exception in the chain must count as evidence. One that does not decides the result.
                details.update(next((verdict for verdict in reversed(verdicts) if "diagnostic" in verdict),
                                    verdicts[-1] if complete and all(verdicts) else {}))
            if loader or scope:
                details["blocks_inventory"] = True
                if scope:
                    details["fixture_scope"] = qualified
        if include_message and message:
            details["message"] = message
        mismatch = re.match(r"^AssertionError: (.+?) != (.+)$", message or "")
        if mismatch:
            details["actual"], details["expected"] = mismatch.groups()
        key = qualified if qualified.endswith(f".{name}") else f"{qualified}.{name}"
        # unittest can emit both a teardown error and an assertion failure for one test.
        # A later block never upgrades a failure that was not accepted as evidence.
        if (not include_message or "diagnostic" in details or key not in failures
                or "classification" in results[key]):
            results[key] = details
        failures.add(key)
    return results


def unittest_evidence(results, test):
    matches = [results[test]] if test in results else [
        value for value in results.values() if value["test"] == test or value["test"].rsplit("::", 1)[-1] == test
    ]
    # Ambiguous abbreviations and missing tests cannot confirm a criterion.
    return matches[0] if len(matches) == 1 else {
        "test": test, "status": "missing" if not matches else "ambiguous",
    }


def read_test_results(check, repo, sources, report, exit_code, *, include_message=False, test_files=()):
    if check.get("runner") in {"jest", "go", "rust"}:
        try:
            return runner_results.read(check, repo, sources, report, exit_code)
        except (KeyError, TypeError) as exc:
            raise ValueError("Invalid test runner report") from exc
    if report is None:
        output = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in sources)
        footer = TEST_FOOTER.search(output)
        # Some unittest versions exit 5 when module setup fails before the
        # first test. Keep the explanation, never a test result or proof.
        if exit_code == 5 and include_message and footer and footer[1] == "0":
            errors = parse_unittest(output, Path(check["cwd"]), repo, include_message=True,
                                    test_files=test_files)
            if errors and all(row.get("blocks_inventory") and row.get("diagnostic")
                              for row in errors.values()):
                return errors, 0
        if exit_code not in (0, 1) or not footer or (footer[1] == "0" and not include_message):
            raise ValueError(f"unittest did not report a completed run (exit code {exit_code})")
        return parse_unittest(output, Path(check["cwd"]), repo, include_message=include_message,
                              test_files=test_files), int(footer[1])
    if exit_code not in (0, 1):
        meaning = junit_report.PYTEST_EXIT_REASONS.get(exit_code, "unsupported result")
        runner = check.get("runner", "pytest")
        if runner != "pytest":
            meaning = "unsupported result"
        raise junit_report.ReportError(f"{runner} exited with code {exit_code} ({meaning})")
    cases, count = junit_report.read_report(report, with_count=True)
    if check.get("runner") in {"node", "vitest"}:
        cases = junit_report.relative_cases(cases, repo)
        if check["runner"] == "vitest":
            js_evidence.mark_assertions(cases, Path(check["cwd"]), repo.resolve())
    return cases, count


def test_lookup(results, check, repo, known_files=None, test_files=()):
    if check.get("runner") in {"node", "vitest", "jest"}:
        return js_evidence.lookup(results, check["runner"], Path(check.get("cwd", repo)), repo)
    if check.get("report") == "junit":
        cwd = Path(check["cwd"])
        return lambda test: junit_report.evidence(results, test, cwd, repo, known_files, test_files=test_files)
    return lambda test: unittest_evidence(results, test)


def test_inventory(results, expected_count, *, junit):
    if junit:
        inventory = junit_report.inventory(results)
        if not inventory:
            raise ValueError("The JUnit report contains no test cases")
        if expected_count is not None and expected_count not in {
            len(inventory), len(inventory) + junit_report.teardown_duplicates(results),
        }:
            raise ValueError(f"JUnit listed {len(inventory)} distinct tests but reports {expected_count}")
        return inventory
    if len(results) != expected_count:
        raise ValueError(f"unittest listed {len(results)} of {expected_count} tests. Use verbose output (-v)")
    return {name: details["status"] for name, details in results.items()}


def failed_tests(results, *, junit):
    inventory = (junit_report.inventory(results) if junit else
                 {name: details["status"] for name, details in results.items()})
    return sorted(name for name, status in inventory.items() if status in {"FAIL", "ERROR"})


def saved_run_failures(attempt, comparison, check, repo):
    if attempt["status"] != "completed":
        return []
    if comparison is not None and "run_failures" in comparison:
        return comparison["run_failures"]
    # v0.2.0 kept the logs and JUnit files, but did not store the names in SQLite.
    try:
        stdout, stderr = (Path(attempt[channel]) for channel in ("stdout", "stderr"))
        report = stdout.with_name(f"{attempt['id']}.junit.xml") if check.get("report") else None
        results, _ = read_test_results(check, repo, (stdout, stderr), report, attempt["exit_code"])
        return failed_tests(results, junit=check.get("report") == "junit")
    except (OSError, ValueError, TypeError):
        return [] if comparison is None and not check.get("report") else None


def current_test_results(check, repo, sources, report, exit_code):
    try:
        results, count = read_test_results(check, repo, sources, report, exit_code)
    except (ValueError, OSError) as error:
        reason = str(error)
        if report is None and not check.get("runner"):
            return lambda test: unittest_evidence({}, test), None, reason, []
        return lambda test: {"test": test, "status": "report_error", "reason": reason}, None, reason, []
    lookup = test_lookup(results, check, repo)
    failures = failed_tests(results, junit=check.get("report") == "junit")
    try:
        return lookup, test_inventory(results, count, junit=check.get("report") == "junit"), None, failures
    except ValueError as error:
        return lookup, None, str(error), failures


def test_comparison(current, current_problem, base, base_attempt, base_problem):
    result = {"base_attempt": base_attempt, "base_count": None if base is None else len(base),
              "current_count": None if current is None else len(current), "missing": [],
              "newly_skipped": [], "reason": None, "base_problem": base_problem,
              "current_problem": current_problem}
    problems = []
    if base_problem:
        problems.append(f"Could not list the tests of the base revision: {base_problem}")
    if current_problem:
        problems.append(f"Could not list the tests of the current revision: {current_problem}")
    if not problems:
        skips = {"skipped", "xfail", "expected failure"}
        active = {name for name, status in base.items() if status not in skips}
        result["missing"] = sorted(active - current.keys())
        result["newly_skipped"] = sorted(name for name in active & current.keys() if current[name] in skips)
        for field, label in (("missing", "Tests missing since the base"), ("newly_skipped", "Tests skipped since the base")):
            names = result[field]
            if names:
                suffix = f" and {len(names) - 12} more" if len(names) > 12 else ""
                problems.append(f"{label}: " + ", ".join(names[:12]) + suffix)
    result["reason"] = ". ".join(problems) or None
    return result


def configured_command(check, cwd, report):
    argv = check["argv"]
    if report is not None:
        argv = [arg.replace("{report}", str(report)) for arg in argv]
    return {**check, "argv": argv, "cwd": str(cwd)}


def run_logged_check(check, stdout, stderr, report):
    try:
        if report is not None and (report.exists() or report.is_symlink()):
            raise FileExistsError(f"JUnit report already exists: {report.name}")
        with stdout.open("xb") as out, stderr.open("xb") as err:
            exit_code, status, reason, stopped = run_command(check, out, err)
        return exit_code, "stop_unconfirmed" if stopped is False else status, reason
    except OSError as error:
        return None, "launch_error", str(error)


def base_tree(repo, revision):
    files = {}
    for entry in git_paths(git(repo, "ls-tree", "-r", "-z", revision)):
        metadata, name = entry.split("\t", 1)
        mode, kind, _ = metadata.split(" ", 2)
        if kind != "blob" or mode not in ("100644", "100755", "120000"):
            raise ValueError(f"Unsupported file in the base revision: {name}")
        files[name] = mode
    return files


def base_overlay(repo, revision, tree, patterns, names):
    files, untracked, marked = worktree_paths(repo)
    ignored = ignored_paths(repo)
    all_paths = files.union(tree, ignored)
    selected = set(protected_names(all_paths, patterns))
    selected.update(name for name in ignored if os.path.normcase(name.rsplit("/", 1)[-1]) in PYTEST_FILES)
    candidates = {name for name in files.union(tree) - selected if names and can_contain_tests(name)
                  and tree.get(name) != "120000" and not (repo / name).is_symlink()}
    changed = base_changes(repo, revision) | untracked | marked
    old = baseline_files(repo, revision, candidates.intersection(tree, changed))
    contents = {name: old.get(name) for name in candidates}
    for paths in named_test_paths(repo, sorted(candidates), names, contents).values():
        selected.update(paths)
    overlay = {}
    for name in sorted(selected):
        if tree.get(name) == "120000" or (repo / name).is_symlink():
            raise ValueError(f"Protected file is a symbolic link: {name}")
        path = path_in_repo(repo, name)
        overlay[name] = path.read_bytes() if path.is_file() else None
    return overlay


def base_log_paths(logs, attempt, has_report, suffix="base"):
    stem = f"{attempt}.{suffix}"
    return (logs / f"{stem}.stdout.log", logs / f"{stem}.stderr.log",
            logs / f"{stem}.junit.xml" if has_report else None)


def reserved_windows_name(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    # Python 3.12 lacks isreserved. Check individual components, including
    # alternate data streams and device names with a file extension.
    stem = part.partition(".")[0].rstrip(" ").upper()
    return (part.endswith((" ", ".")) or bool(re.search(r'[\x00-\x1f"*?:<>|]', part))
            or stem in {"CON", "PRN", "NUL", "AUX", "CONIN$", "CONOUT$"}
            or bool(re.fullmatch(r"(?:COM|LPT)[1-9¹²³]", stem)))


def validate_links(links):
    """Resolve virtual Git paths component by component, before creating any links."""
    targets = {os.path.normcase(name): target for name, target in links.items()}
    resolved = {}
    for name, target in links.items():
        if any(os.path.normcase(parent.as_posix()) in targets for parent in Path(name).parents):
            raise ValueError(f"Symbolic link inside another link: {name}")
        parts = name.split("/")[:-1]
        pending = target.split("/")[::-1]
        seen = {os.path.normcase(name)}
        while pending:
            part = pending.pop()
            if not part or "\\" in part or ":" in part or "\0" in part or part.lower() == ".git" or (
                    os.name == "nt" and part not in (".", "..") and reserved_windows_name(part)):
                raise ValueError(f"Unsafe symbolic link target: {name}")
            if part == ".":
                continue
            if part == "..":
                if not parts:
                    raise ValueError(f"Symbolic link outside the repository: {name}")
                parts.pop()
                continue
            key = os.path.normcase("/".join([*parts, part]))
            if key in targets:
                if key in seen:
                    raise ValueError(f"Symbolic link cycle: {name}")
                seen.add(key)
                pending.extend(targets[key].split("/")[::-1])
            else:
                parts.append(part)
        destination = "/".join(parts)
        if not destination or os.path.normcase(name).startswith(os.path.normcase(destination + "/")):
            raise ValueError(f"Symbolic link cycle: {name}")
        resolved[name] = destination
    return resolved


def write_links(directory, links, replacements):
    resolved = validate_links(links)
    for name, target in links.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.symlink_to(target.replace("/", os.sep), target_is_directory=(directory / resolved[name]).is_dir())
        except OSError as error:
            if not isinstance(error, PermissionError) and getattr(error, "winerror", None) != 1314:
                raise
            with path.open("xb") as stream:
                stream.write(os.fsencode(target))
            replacements.append(name)


def materialize_base(repo, revision, directory, tree, overlay, *, replacements=None):
    links = {}
    if any(tree.get(name) == "120000" for name in overlay):
        raise ValueError("Cannot overlay a protected symbolic link")
    names = tree.keys() - overlay.keys() | {name for name, data in overlay.items() if data is not None}
    destinations = {}
    for name in sorted(names):
        path = path_in_repo(directory, name)
        if os.name == "nt" and any(reserved_windows_name(part) for part in Path(name).parts):
            raise ValueError(f"Invalid path in the base revision: {name}")
        key = os.path.normcase(str(path))
        if key in destinations:
            raise ValueError(f"Paths collide in the base revision: {name}")
        destinations[key] = path
    for group in batched(sorted(names), 64):
        data = baseline_files(repo, revision, [name for name in group if name not in overlay])
        for name in group:
            path = path_in_repo(directory, name)
            content = overlay[name] if name in overlay else data[name]
            if content is None:
                raise ValueError(f"Missing file in the base revision: {name}")
            if tree.get(name) == "120000":
                links[name] = os.fsdecode(content)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(content)
            if os.name != "nt" and tree.get(name) == "100755":
                path.chmod(0o755)
    write_links(directory, links, replacements if replacements is not None else [])
    return sorted(names)


def remove_base(directory):
    root = directory.resolve()
    def retry_readonly(remove, path, error):
        if (os.name != "nt" or not isinstance(error, PermissionError)
                or remove not in (os.unlink, os.rmdir)):
            raise error
        file = Path(path)
        if file.is_symlink() or not file.resolve().is_relative_to(root):
            raise error
        deadline = time.monotonic() + 0.5
        if getattr(error, "winerror", None) != 32:
            file.chmod(stat.S_IREAD | stat.S_IWRITE)
        # After a stopped process leaves its working directory, Windows can release it shortly after.
        while True:
            try:
                remove(path)
                return
            except PermissionError as failure:
                if getattr(failure, "winerror", None) != 32 or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    shutil.rmtree(directory, onexc=retry_readonly)


BASE_PASSED = "Test passes on the base revision"
BASE_DISABLED = "Base check disabled in the brief"


def api_presence(repo, base):
    """Recognize an API-presence-only Python test at its failing base assertion."""
    if (base["status"] != "FAIL" or not base.get("location")
            or base.get("classification") != "assertion"):
        return None
    filename, _, line = base["location"].rpartition(":")
    if not filename.endswith(".py") or not line.isdecimal():
        return None
    try:
        source = ast.parse(path_in_repo(repo, filename).read_bytes())
    except (OSError, SyntaxError, ValueError):
        return None
    line = int(line)
    name = re.split(r"::|\.", base["test"].split("[", 1)[0])[-1]
    for function in (node for node in ast.walk(source) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
        if function.name != name:
            continue
        body = function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body
        while body and isinstance(body[0], (ast.Import, ast.ImportFrom)):
            if any((alias.asname or alias.name.split(".")[0]) in {"hasattr", "self", "*"} for alias in body[0].names):
                break
            body = body[1:]
        if len(body) != 1 or not body[0].lineno <= line <= body[0].end_lineno:
            continue
        statement = body[0]
        if isinstance(statement, ast.Assert):
            check = statement.test
        elif (isinstance(statement, ast.Expr) and isinstance(assertion := statement.value, ast.Call)
              and isinstance(assertion.func, ast.Attribute) and assertion.func.attr == "assertTrue"
              and isinstance(assertion.func.value, ast.Name) and assertion.func.value.id == "self"
              and 1 <= len(assertion.args) <= 2 and not assertion.keywords):
            check = assertion.args[0]
        else:
            continue
        if (isinstance(check, ast.Call) and isinstance(check.func, ast.Name) and check.func.id == "hasattr"
                and len(check.args) == 2 and not check.keywords):
            owner, member = check.args
            if isinstance(owner, ast.Name) and isinstance(member, ast.Constant) and isinstance(member.value, str):
                return {"target": f"{owner.id}.{member.value}", "label": "API presence verified"}
    return None


def add_base_evidence(details, lookup, source_attempt, problem):
    if problem:
        base = (base_diagnostic_review({"status": "ERROR", **problem}) if isinstance(problem, dict) else
                {"status": "unavailable", "problem": problem,
                 "reason": f"Could not check the test on the base revision: {problem}"})
    else:
        base = base_diagnostic_review(lookup(details["test"]))
        if base["status"] == "ok":
            base = {**base, "reason": BASE_PASSED,
                    "hint": 'For a test that is expected to pass on both versions, set "must_fail_on_base": false.'}
        elif base["status"] not in ("FAIL", "ERROR", "unavailable"):
            base = {**base, "status": "unavailable", "reason":
                    f"Could not check the test on the base revision: test result is {base['status']}"}
    return {**details, "base": {**base, "attempt": source_attempt}}
