"""Read pytest evidence from a JUnit XML report."""

import ast
from pathlib import Path
import re
from xml.etree import ElementTree

from runner_diagnostics import FRAME, TRACEBACK, classify_failure, diagnostic, exception_head, unittest_exception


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


def collection_diagnostic(path):
    try:
        cases = read_report(path)
    except ReportError:
        return None
    return collection_issue(cases)


def collection_issue(cases):
    for rows in cases.values():
        for case in rows:
            error = case.find("error")
            if error is not None and error.get("message") == "collection failure":
                return pytest_diagnostic("ERROR", error.get("message"), error.text or "")
    return None


def teardown_duplicates(cases):
    count = 0
    for rows in cases.values():
        # A successful call followed by a teardown error can share one XML row.
        for row in rows:
            error = row.find("error")
            if (error is not None
                    and (fixture := PYTEST_FIXTURE.fullmatch(error.get("message", ""))) and fixture[1] == "teardown"):
                count += 1
    return count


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


PYTEST_FIXTURE = re.compile(r'^failed on (setup|teardown) with "(.*?)"$', re.S)
PYTEST_EXCEPTION = re.compile(r"^(?:builtins\.)?(?:ModuleNotFoundError|ImportError|"
                              r"AttributeError|SyntaxError|IndentationError|TabError)(?::.*)?$")


def pytest_diagnostic(status, message, trace):
    if status == "ERROR":
        if message == "collection failure":
            # Pytest prefixes exception headers in collection traces with E.
            headers = [head for line in trace.splitlines() if line.startswith("E ")
                       and (head := exception_head(line[1:]))]
            specific = next((head for head in headers if PYTEST_EXCEPTION.fullmatch(head)), None)
            return diagnostic(specific or (headers[0] if headers else message), "collection")
        if fixture := PYTEST_FIXTURE.fullmatch(message):
            return diagnostic(fixture[2].splitlines()[0] if fixture[2] else message, fixture[1])
        return diagnostic(exception_head(message) or message, "test")
    return {}


def label_assertion_subclasses(cases, cwd, repo, known_files):
    for rows in cases.values():
        for case in rows:
            case.attrib.pop("adbl-assertion-subclass", None)
            failure = case.find("failure")
            if failure is None:
                continue
            head = exception_head(failure.get("message"))
            if not head:
                continue
            name = head.partition(":")[0].rsplit(".", 1)[-1]
            paths = TRACE_LOCATION.findall(failure.text or "")
            for filename, line in reversed(paths):
                candidates = local_files(filename, cwd, repo, known_files)
                if candidates:
                    if is_local_assertion_subclass(candidates[0], name, int(line)):
                        case.set("adbl-assertion-subclass", "true")
                    break


def is_local_assertion_subclass(path, name, line):
    try:
        body = ast.parse(path.read_bytes()).body
    except (OSError, SyntaxError, ValueError):
        return False
    names = {"AssertionError"}
    for node in body:
        if isinstance(node, ast.ClassDef):
            if any(isinstance(base, ast.Name) and base.id in names for base in node.bases):
                names.add(node.name)
            else:
                names.discard(node.name)
    if name not in names or name == "AssertionError":
        return False
    for statement in body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Raise) and node.lineno == line:
                exception = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                if isinstance(exception, ast.Name) and exception.id == name:
                    return True
    return False


def pytest_failure(status, message, location, module, test_files, *, assertion_subclass=False):
    if status == "FAIL":
        head = exception_head(message)
        if not head and FRAME.match(message):
            # SyntaxError's rendered message starts with its source frame and caret.
            head = unittest_exception(f"{TRACEBACK}\n{message}")
        return classify_failure(status, head, location, module,
                                assertion=assertion_subclass or message.startswith(("assert ", "Failed: DID NOT RAISE ")),
                                test_files=test_files)
    return {}


def case_details(case, cwd, repo, known_files, *, test_files=(), vitest=False):
    status, problem = case_problem(case)
    details = {"test": case.get("name"), "status": status}
    if problem is None:
        return details
    details["message"] = problem.get("message") or status
    if vitest:
        if status == "FAIL" and case.get("adbl-vitest-assertion") == "true":
            details["classification"] = "assertion"
        return details
    trace = problem.text or ""
    details.update(pytest_diagnostic(status, details["message"], trace))
    for filename, line in reversed(TRACE_LOCATION.findall(trace)):
        location = local_location(filename, line, cwd, repo, known_files)
        if location:
            details["location"] = location
            break
    if status == "FAIL":
        # A test can catch an import failure and call fail(). Inspect only
        # pytest traceback sections before a chain separator, never stdout.
        sections = re.split(r"(?m)^(?:During handling of the above exception, another exception occurred:|"
                            r"The above exception was the direct cause of the following exception:)\s*$", trace)
        for section in sections[:-1]:
            headers = [exception_head(line[1:]) for line in section.splitlines() if line.startswith("E ")]
            head = next((h for h in headers if h), None)
            frames = TRACE_LOCATION.findall(section)
            last = local_location(*frames[-1], cwd, repo, known_files) if frames else None
            verdict = classify_failure("ERROR", head, last, test_files=test_files)
            if not verdict.get("classification"):
                details.update(verdict or diagnostic(head, "test"))
                break
    if "diagnostic" not in details:
        module = reported_module(case.get("classname", ""), cwd, repo, known_files)
        details.update(pytest_failure(status, details["message"], details.get("location"), module, test_files,
                                      assertion_subclass=case.get("adbl-assertion-subclass") == "true"))
    line = case.get("line", "")
    if "location" not in details and re.fullmatch(r"\d{1,9}", line):
        # Pytest's xUnit 1 file/line attributes use zero-based lines.
        location = local_location(case.get("file"), str(int(line) + 1), cwd, repo, known_files)
        if location:
            details["location"] = location
    details.update(assertion_values(details["message"]))
    return details


def evidence(cases, test, cwd, repo, known_files=None, *, test_files=()):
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
    details = [case_details(row, cwd, repo, known_files, test_files=test_files) for row in rows]
    failed = [item for item in details if item["status"] != "ok"]
    result = {**(failed or details)[0], "test": test}
    technical = next((item for item in failed if "diagnostic" in item), None)
    unresolved = next((item for item in failed if item["status"] in {"FAIL", "ERROR"}
                       and "classification" not in item), None)
    if blocked := technical or unresolved:
        result.pop("classification", None)
        for key in ("diagnostic", "phase", "import_error"):
            if key in blocked:
                result[key] = blocked[key]
    names = {row.get("name") for row in rows}
    if any("[" in name for name in names):
        # Pytest can emit separate call and teardown rows for the same case.
        result["parameters"] = len(names)
        result["failed_parameters"] = list(dict.fromkeys(item["test"] for item in failed))
    if failed and result["status"] in ("skipped", "xfail"):
        result["reason"] = "JUnit test " + result["status"]
    return result
