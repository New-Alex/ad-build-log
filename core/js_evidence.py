import difflib
import re
from pathlib import Path


def lookup(results, runner, cwd, repo):
    """Keep short names as aliases, never as keys that overwrite another test."""
    entries = []
    for key, rows in results.items():
        if runner == "jest":
            file, _, full = key.partition("::")
            entries.append((file, full, rows["test"], rows))
            continue
        classname, _, filename = key
        file = filename or (classname if runner == "vitest" else "")
        for case in rows:
            full = case.get("name")
            short = full.rsplit(" > ", 1)[-1] if runner == "vitest" else full
            entries.append((file, full, short, case))

    def find(test):
        requested, sep, title = test.partition("::")
        if not sep:
            title = test
        matches, labels = [], []
        for file, full, short, row in entries:
            label = f"{file}::{full}" if file else full
            labels.append(label)
            if title in (short, full) and (not sep or file and requested.replace("\\", "/") == file.replace("\\", "/")):
                matches.append((label, row))
        if len(matches) != 1:
            status = "ambiguous" if matches else "missing"
            names = [name for name, _ in matches] or difflib.get_close_matches(test, labels, n=3, cutoff=0)
            reason = f"Test name is {status} in the {'Jest' if runner == 'jest' else 'JUnit'} report"
            return {"test": test, "status": status, "reason": reason + (": " + "; ".join(names) if names else "")}
        row = matches[0][1]
        if runner == "jest":
            return {**row, "test": test}
        from junit_report import case_details
        return {**case_details(row, cwd, repo, None, vitest=runner == "vitest"), "test": test}
    return find


def mark_assertions(cases, cwd, repo):
    """Inspect the test frame before the temporary base directory is removed."""
    for (classname, _, filename), rows in cases.items():
        for case in rows:
            case.attrib.pop("adbl-vitest-assertion", None)
            failure = case.find("failure")
            if failure is None or failure.get("type") != "AssertionError":
                continue
            trace = (failure.text or "").strip()
            frame = re.search(r"(?m)^\s*❯\s+(.+?):(\d{1,8}):\d+\s*$", trace)
            if not trace.startswith("AssertionError: expected ") or not frame:
                continue
            source = Path(filename or classname)
            if not source.parts or source.is_absolute() or ".." in source.parts:
                continue
            path = (cwd / source).resolve()
            if not path.is_relative_to(repo) or (cwd / frame[1]).resolve() != path:
                continue
            try:
                lines = path.read_text(encoding="utf8").splitlines()
            except (OSError, UnicodeError):
                continue
            number = int(frame[2])
            if not 1 <= number <= len(lines) or not re.search(r"\bexpect\s*\(", lines[number - 1]):
                continue
            # Hook assertions have the same XML type and message as test assertions.
            title = case.get("name").rsplit(" > ", 1)[-1]
            for line in reversed(lines[:number]):
                if re.search(r"\b(?:beforeEach|afterEach|beforeAll|afterAll)\b", line):
                    break
                if re.search(r"\b(?:it|test)\s*\(", line):
                    if re.search(r"""\b(?:it|test)\s*\(\s*(['"])""" + re.escape(title) + r"\1", line):
                        case.set("adbl-vitest-assertion", "true")
                    break
