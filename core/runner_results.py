"""Normalize results from the test runners selected by project setup."""
import json
from pathlib import Path
import re


RUNNERS = {"node", "vitest", "jest", "go", "rust"}
REPORTS = {"node": "junit", "vitest": "junit", "jest": "jest"}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def plain(output):
    return ANSI.sub("", output)


def location(message, repo, cwd):
    repo, cwd = repo.resolve(), cwd.resolve()
    for found in re.finditer(r"(?m)([^\n()]+?\.(?:[cm]?[jt]sx?|go|rs)):(\d+)(?::\d+)?", message):
        name = found[1].strip()
        for prefix in ("panicked at ", "--> ", "at "):
            if prefix in name:
                name = name.rsplit(prefix, 1)[-1].strip()
        try:
            for root in (cwd, repo):
                candidate = (root / name).resolve()
                if candidate.is_relative_to(repo) and candidate.is_file():
                    return f"{candidate.relative_to(repo).as_posix()}:{found[2]}"
        except (OSError, ValueError):
            pass


def detail(name, status, message, repo, cwd):
    result = {"test": name, "status": status}
    if message := plain(message).strip():
        result["message"] = message[:4000]
        if source := location(message, repo, cwd):
            result["location"] = source
    return result


def put(results, key, value):
    if key in results:
        raise ValueError(f"Test runner reported the same test twice: {key}")
    results[key] = value


def jest(report, repo, cwd):
    if report.is_symlink() or not report.is_file():
        raise ValueError("Jest report must be a regular file")
    if report.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Jest report exceeds 16 MiB")
    data = json.loads(report.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("testResults"), list):
        raise ValueError("Invalid Jest report")
    statuses = {"passed": "ok", "failed": "FAIL", "pending": "skipped",
                "skipped": "skipped", "todo": "skipped", "disabled": "skipped"}
    results = {}
    for suite in data["testResults"]:
        if not isinstance(suite, dict) or not isinstance(suite.get("assertionResults"), list):
            raise ValueError("Invalid Jest suite")
        if suite.get("status") == "failed" and not suite["assertionResults"]:
            raise ValueError(suite.get("message") or "Jest could not start a test suite")
        filename = (cwd / suite["name"]).resolve()
        if not filename.is_relative_to(repo):
            raise ValueError("Jest suite is outside the repository")
        for case in suite["assertionResults"]:
            key = f"{filename.relative_to(repo).as_posix()}::{case['fullName']}"
            message = "\n".join(case.get("failureMessages") or [])
            put(results, key, detail(case["title"], statuses[case["status"]], message, repo, cwd))
    if data.get("numTotalTests") != len(results):
        raise ValueError("Jest report does not account for every test")
    return results


def go(output, repo, cwd):
    results, messages, packages, failed_packages = {}, {}, set(), set()
    active = set()
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        action, package, name = (event.get(key) for key in ("Action", "Package", "Test"))
        if not package:
            continue
        if not name:
            if action in {"pass", "fail", "skip"}:
                packages.add(package)
            if action == "fail":
                failed_packages.add(package)
            continue
        selector = (package, name)
        if action == "run":
            active.add(selector)
        elif action == "output":
            messages.setdefault(selector, []).append(event.get("Output", ""))
        elif action in {"pass", "fail", "skip"}:
            if selector not in active:
                raise ValueError(f"Go finished a test without a start event: {name}")
            active.remove(selector)
            status = {"pass": "ok", "fail": "FAIL", "skip": "skipped"}[action]
            message = "".join(messages.pop(selector, ()))
            put(results, f"{package}::{name}", detail(name, status, message, repo, cwd))
    if active or not packages or any(not any(
        name.startswith(f"{package}::") and value["status"] == "FAIL"
        for name, value in results.items()) for package in failed_packages
    ):
        raise ValueError("Go did not finish all test packages")
    return results


def rust(output, repo, cwd, diagnostics=""):
    results = {}
    header = re.compile(r"(?:Running (?:unittests )?(.+?) \(|Doc-tests (.+)$)", re.M)
    suites = iter((match[1] or match[2]).strip().replace("\\", "/") for match in header.finditer(plain(diagnostics)))
    suite = None
    completed = False
    for line in plain(output).splitlines():
        if re.fullmatch(r"running [0-9]+ tests?", line.strip()):
            suite = next(suites, None)
        elif line.strip().startswith("test result:"):
            completed = True
        elif match := re.fullmatch(r"test (.+?) \.\.\. (ok|FAILED|ignored)(?:,.*)?", line.strip()):
            name, state = match.groups()
            status = {"ok": "ok", "FAILED": "FAIL", "ignored": "skipped"}[state]
            trace = re.search(rf"(?ms)^---- {re.escape(name)} stdout ----\s*(.*?)(?=^---- |^failures:|\Z)", output)
            put(results, f"{suite}::{name}" if suite else name,
                detail(name, status, trace[1] if trace else "", repo, cwd))
    if not completed:
        raise ValueError("Cargo did not report a completed test run")
    return results


def read(check, repo, sources, report, exit_code):
    runner, cwd = check["runner"], check["cwd"]
    if exit_code not in (0, 1) and not (runner == "rust" and exit_code == 101):
        raise ValueError(f"{runner} exited with code {exit_code}")
    if runner == "jest":
        results = jest(report, repo, Path(cwd))
    else:
        stdout, stderr = (path.read_text(encoding="utf-8", errors="replace") for path in sources)
        if runner == "go":
            results = go(stdout, repo, Path(cwd))
        else:
            results = rust(stdout, repo, Path(cwd), stderr)
    if not results or (exit_code and not any(item["status"] == "FAIL" for item in results.values())):
        raise ValueError(f"{runner} did not report a completed test run")
    return results, len(results)
