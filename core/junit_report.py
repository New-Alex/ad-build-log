"""Read pytest evidence from a JUnit XML report."""

import ast
from pathlib import Path
import re
from xml.etree import ElementTree


MAX_REPORT_BYTES = 20_000_000
PYTEST_EXIT_REASONS = {
    2: "interrupted",
    3: "internal error",
    4: "command-line usage error",
    5: "no tests collected",
}
TRACE_LOCATION = re.compile(r"^(.+?\.py):([1-9]\d*):(?:\s|$)", re.MULTILINE)
ASSERTION = re.compile(r"^\s*(?:E\s+)?(?:AssertionError:\s*)?(assert [^\r\n]+)", re.MULTILINE)


class ReportError(ValueError):
    pass


class NoDoctype(ElementTree.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ReportError("JUnit report contains a forbidden DOCTYPE or ENTITY declaration")


def read_report(path, *, with_count=False):
    if path.is_symlink():
        raise ReportError("JUnit report must be a regular file")
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_REPORT_BYTES + 1)
    except FileNotFoundError as error:
        raise ReportError("JUnit report missing") from error
    except OSError as error:
        raise ReportError("JUnit report could not be read") from error
    if len(data) > MAX_REPORT_BYTES:
        raise ReportError(f"JUnit report exceeds {MAX_REPORT_BYTES:,} bytes")
    try:
        root = ElementTree.fromstring(data, parser=ElementTree.XMLParser(target=NoDoctype()))
    except ReportError:
        raise
    except (ElementTree.ParseError, LookupError, ValueError) as error:
        raise ReportError("JUnit report could not be read as XML") from error
    if root.tag not in ("testsuite", "testsuites"):
        raise ReportError("JUnit report could not be read as a test suite")
    cases = {}
    for case in root.iter("testcase"):
        name = case.get("name")
        if not name:
            raise ReportError("JUnit report contains a test case without a name")
        key = case.get("classname", ""), name.partition("[")[0], case.get("file", "")
        cases.setdefault(key, []).append(case)
    if not with_count:
        return cases
    counts = [root.get("tests")] if "tests" in root.attrib else [
        suite.get("tests") for suite in root if suite.tag == "testsuite"
    ]
    if counts and any(count is not None for count in counts):
        if any(not count or not re.fullmatch(r"\d{1,9}", count) for count in counts):
            raise ReportError("JUnit report has an invalid test count")
        return cases, sum(map(int, counts))
    return cases, None


def relative_cases(cases, repo):
    repo = repo.resolve()
    normalized = {}
    for (classname, name, filename), rows in cases.items():
        if filename and Path(filename).is_absolute():
            path = Path(filename).resolve()
            if not path.is_relative_to(repo):
                raise ReportError("JUnit test file is outside the repository")
            filename = path.relative_to(repo).as_posix()
            for row in rows:
                row.set("file", filename)
        normalized.setdefault((classname, name, filename), []).extend(rows)
    return normalized


def pack_cases(cases):
    return [[key, [ElementTree.tostring(row, encoding="unicode") for row in rows]]
            for key, rows in cases.items()]


def unpack_cases(data):
    return {tuple(key): [ElementTree.fromstring(row) for row in rows] for key, rows in data}


def split_test(name):
    return name.partition("[")[0].replace("::", ".").rsplit(".", 1)[-1]


def local_files(filename, cwd, repo, known_files=None):
    if not filename:
        return []
    matches = []
    for folder in dict.fromkeys((cwd, repo)):
        try:
            path = (folder / filename).resolve()
            if path.is_relative_to(repo):
                exists = (path.is_file() if known_files is None
                          else path.relative_to(repo).as_posix() in known_files)
                if exists:
                    matches.append(path)
        except (OSError, ValueError, RuntimeError):
            continue
    return matches


def reported_module(classname, cwd, repo, known_files):
    # Pytest's default xUnit format omits file. Find the longest module
    # prefix that is a source file, leaving any class names at the end.
    parts = classname.split(".")
    for count in range(len(parts), 0, -1):
        prefix = parts[:count]
        if all(prefix) and local_files(Path(*prefix[:-1], prefix[-1] + ".py"), cwd, repo, known_files):
            return ".".join(prefix)
    return None


def match_suite(selector, classname, base_name, filename, cwd, repo, known_files):
    if "::" not in selector:
        return selector in (base_name, f"{classname}.{base_name}")
    file, *classes, name = selector.split("::")
    if name != base_name:
        return False
    requested = local_files(file, cwd, repo, known_files)
    if not file.endswith(".py"):
        return bool(filename and not classes
                    and set(requested).intersection(local_files(filename, cwd, repo, known_files)))
    if not requested:
        return False
    if filename and not set(requested).intersection(local_files(filename, cwd, repo, known_files)):
        return False
    reported = reported_module(classname, cwd, repo, known_files) if not filename else None
    for path in requested:
        for folder in dict.fromkeys((cwd, repo)):
            if not path.is_relative_to(folder):
                continue
            module = ".".join(path.relative_to(folder).with_suffix("").parts)
            if reported and reported != module:
                continue
            if classes and classname == ".".join((module, *classes)):
                return True
            if not classes and (classname == module or classname.startswith(module + ".")):
                return True
    return False


def local_location(filename, line, cwd, repo, known_files):
    if not line or not re.fullmatch(r"[1-9]\d*", line):
        return None
    candidates = local_files(filename, cwd, repo, known_files)
    if candidates:
        return f"{candidates[0].relative_to(repo).as_posix()}:{line}"
    return None


def comparison_values(comparison, operation, source):
    if not (isinstance(comparison, ast.Compare) and len(comparison.ops) == 1
            and isinstance(comparison.ops[0], operation)):
        return {}
    left, right = comparison.left, comparison.comparators[0]
    try:
        ast.literal_eval(left)
        ast.literal_eval(right)
    except (SyntaxError, ValueError):
        return {}
    return {"actual": ast.get_source_segment(source, left), "expected": ast.get_source_segment(source, right)}


def assertion_values(message):
    for line in ASSERTION.findall(message):
        if len(line) > 1024:
            continue
        try:
            statement = ast.parse(line).body[0]
        except (SyntaxError, ValueError):
            continue
        if not isinstance(statement, ast.Assert):
            continue
        values = comparison_values(statement.test, ast.Eq, line)
        if values:
            return values
    mismatch = re.search(r"^AssertionError: ([^\r\n]{1,1024})$", message, re.MULTILINE)
    if mismatch:
        line = mismatch[1]
        try:
            return comparison_values(ast.parse(line, mode="eval").body, ast.NotEq, line)
        except (SyntaxError, ValueError):
            pass
    return {}


def case_problem(case):
    for tag, status in (("error", "ERROR"), ("failure", "FAIL"), ("skipped", "skipped")):
        problem = case.find(tag)
        if problem is not None:
            if tag == "skipped" and problem.get("type") == "pytest.xfail":
                status = "xfail"
            return status, problem
    return "ok", None


def inventory(cases):
    order = {"skipped": 0, "xfail": 1, "ok": 2, "FAIL": 3, "ERROR": 4}
    results = {}
    for (classname, _, filename), rows in cases.items():
        for case in rows:
            name = case.get("name")
            if classname:
                name = f"{classname}.{name}"
            if filename:
                name = f"{filename}::{name}"
            status, _ = case_problem(case)
            # Pytest can report a call failure and a teardown error for one test.
            if name not in results or order[status] > order[results[name]]:
                results[name] = status
    return results


def case_details(case, cwd, repo, known_files):
    status, problem = case_problem(case)
    details = {"test": case.get("name"), "status": status}
    if problem is None:
        return details
    details["message"] = problem.get("message") or status
    trace = problem.text or ""
    for filename, line in reversed(TRACE_LOCATION.findall(trace)):
        location = local_location(filename, line, cwd, repo, known_files)
        if location:
            details["location"] = location
            break
    line = case.get("line", "")
    if "location" not in details and re.fullmatch(r"\d{1,9}", line):
        # Pytest's xUnit 1 file/line attributes use zero-based lines.
        location = local_location(case.get("file"), str(int(line) + 1), cwd, repo, known_files)
        if location:
            details["location"] = location
    details.update(assertion_values(details["message"]))
    return details


def evidence(cases, test, cwd, repo, known_files=None):
    # Cached base checks retain relative file names after their temporary tree is removed.
    cwd, repo = cwd.resolve(), repo.resolve()
    selector, bracket, arguments = test.partition("[")
    groups = []
    for (classname, base_name, filename), rows in cases.items():
        if match_suite(selector, classname, base_name, filename, cwd, repo, known_files):
            selected = [case for case in rows if not bracket or case.get("name") == base_name + bracket + arguments]
            if selected:
                groups.append(selected)
    if len(groups) != 1:
        status = "ambiguous" if groups else "missing"
        return {"test": test, "status": status,
                "reason": f"Test name is {status} in the JUnit report"}
    rows = groups[0]
    details = [case_details(row, cwd, repo, known_files) for row in rows]
    failed = [item for item in details if item["status"] != "ok"]
    result = {**(failed or details)[0], "test": test}
    names = {row.get("name") for row in rows}
    if any("[" in name for name in names):
        # Pytest can emit separate call and teardown rows for the same case.
        result["parameters"] = len(names)
        result["failed_parameters"] = list(dict.fromkeys(item["test"] for item in failed))
    if failed and result["status"] in ("skipped", "xfail"):
        result["reason"] = "JUnit test " + result["status"]
    return result
