"""Run and cache tests on the base revision without changing the working copy."""

import hashlib
import json
from pathlib import Path
import subprocess
import junit_report
from check_dependencies import installed_dependencies
from check_evidence import (base_log_paths, base_overlay, base_tree, configured_command, materialize_base,
                            outside_repo, read_test_results, remove_base, run_logged_check, test_inventory,
                            test_lookup)


def unittest_inventory_blocker(results):
    for result in results.values():
        if result.get("blocks_inventory"):
            return {key: result[key] for key in ("phase", "diagnostic", "import_error") if key in result}
    return None


def base_results(app, attempt, task, check, logs, names=None):
    repo, revision = Path(task["repo"]).resolve(), task["base"]
    relative_cwd = Path(check["cwd"]).resolve().relative_to(repo)
    listing = names is None
    suffix = "base-list" if listing else "base"
    overlay = {}
    tree = None
    if listing:
        key_parts = [suffix, task["id"], revision, check]
    else:
        try:
            tree = base_tree(repo, revision)
            overlay = base_overlay(repo, revision, tree, app.protection_patterns(task["id"]), names)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            return None, {"status": "launch_error", "reason": str(error)}
        files = [[name, None if data is None else hashlib.sha256(data).hexdigest()]
                 for name, data in overlay.items()]
        key_parts = [revision, check, files]
    key = hashlib.sha256(json.dumps(["base-test-diagnostics-v5", *key_parts], sort_keys=True).encode("ascii")).hexdigest()
    row = app.db.execute("SELECT attempt,outcome FROM base_checks WHERE cache_key=?", (key,)).fetchone()
    if row is not None:
        return row["attempt"], json.loads(row["outcome"])
    directory = logs / f"{attempt}.{suffix}"
    stdout, stderr, report = base_log_paths(logs, attempt, check.get("report"), suffix)
    outcome = {"status": "launch_error", "reason": None}
    try:
        if tree is None:
            tree = base_tree(repo, revision)
        outside_repo(directory, repo)
        directory.mkdir()
        try:
            replacements = []
            known = materialize_base(repo, revision, directory, tree, overlay, replacements=replacements)
            installed_dependencies(check, repo, directory)
            base_check = configured_command(check, directory / relative_cwd, report)
            exit_code, status, reason = run_logged_check(base_check, stdout, stderr, report)
            outcome = {"status": status, "reason": reason}
            if replacements:
                outcome["links_as_text"] = replacements
            if status == "completed" and not reason:
                try:
                    results, count = read_test_results(base_check, directory, (stdout, stderr), report, exit_code,
                                                       include_message=True, test_files=overlay)
                except junit_report.ReportError:
                    issue = (junit_report.collection_diagnostic(report)
                             if report and check.get("report") == "junit" and exit_code == 2 else None)
                    if not issue:
                        raise
                    outcome.update(reason=issue["diagnostic"], diagnostic=issue)
                else:
                    issue = (junit_report.collection_issue(results) if check.get("report") == "junit" else
                             unittest_inventory_blocker(results) if check.get("runner") in (None, "unittest") else None)
                    if issue and (listing or issue["phase"] == "collection" and check.get("report") == "junit"):
                        outcome.update(reason=issue["diagnostic"], diagnostic=issue)
                    elif listing:
                        outcome["results"] = test_inventory(results, count, junit=check.get("report") == "junit")
                    else:
                        if check.get("report") == "junit" and check.get("runner") in (None, "pytest"):
                            junit_report.label_assertion_subclasses(results, Path(base_check["cwd"]), directory, known)
                        outcome["results"] = junit_report.pack_cases(results) if check.get("report") == "junit" else results
                        if report:
                            outcome["files"] = known
                            outcome["test_files"] = list(overlay)
        finally:
            remove_base(directory)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        outcome["reason"] = f"{outcome['reason']} {error}" if outcome["reason"] else str(error)
    if outcome["status"] != "stop_unconfirmed":
        with app.db:
            app.db.execute("INSERT OR IGNORE INTO base_checks VALUES (?,?,?)",
                            (key, attempt, json.dumps(outcome, ensure_ascii=False)))
    return attempt, outcome

def check_base(app, attempt, task, check, logs, names):
    source_attempt, outcome = base_results(app, attempt, task, check, logs, names)
    problem = outcome["reason"]
    if outcome["status"] != "completed" or problem:
        return None, source_attempt, outcome.get("diagnostic") or problem or outcome["status"], outcome["status"] == "stop_unconfirmed"
    results = outcome["results"]
    known_files = None
    if check.get("report") == "junit":
        results = junit_report.unpack_cases(results)
        known_files = set(outcome["files"])
    directory = logs / f"{source_attempt}.base"
    relative_cwd = Path(check["cwd"]).resolve().relative_to(Path(task["repo"]).resolve())
    lookup = test_lookup(results, {**check, "cwd": str(directory / relative_cwd)}, directory, known_files,
                         test_files=set(outcome.get("test_files", ())))
    if not check.get("report") and check.get("runner") in (None, "unittest"):
        issue = unittest_inventory_blocker(results)
        fixtures = [(row["fixture_scope"], row) for row in results.values() if "fixture_scope" in row]
        if issue:
            selected_lookup = lookup

            def lookup(test):
                selected = selected_lookup(test)
                if selected["status"] == "missing":
                    return {**selected, **issue}
                if "diagnostic" not in selected:
                    qualified = next((name for name, row in results.items() if row is selected), "")
                    for scope, fixture in fixtures:
                        if qualified.startswith(scope + "."):
                            return {**selected, **fixture}
                return selected
    if outcome.get("links_as_text"):
        original = lookup

        def lookup(test):
            return {**original(test), "links_as_text": outcome["links_as_text"]}
    return lookup, source_attempt, None, False
