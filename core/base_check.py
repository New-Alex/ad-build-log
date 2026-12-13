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
    key = hashlib.sha256(json.dumps(key_parts, sort_keys=True).encode("ascii")).hexdigest()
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
            known = materialize_base(repo, revision, directory, tree, overlay)
            installed_dependencies(check, repo, directory)
            base_check = configured_command(check, directory / relative_cwd, report)
            exit_code, status, reason = run_logged_check(base_check, stdout, stderr, report)
            outcome = {"status": status, "reason": reason}
            if status == "completed" and not reason:
                results, count = read_test_results(base_check, directory, (stdout, stderr), report, exit_code,
                                                   include_message=not listing)
                if listing:
                    outcome["results"] = test_inventory(results, count, junit=check.get("report") == "junit")
                else:
                    outcome["results"] = junit_report.pack_cases(results) if check.get("report") == "junit" else results
                    if report:
                        outcome["files"] = known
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
        return None, source_attempt, problem or outcome["status"], outcome["status"] == "stop_unconfirmed"
    results = outcome["results"]
    known_files = None
    if check.get("report") == "junit":
        results = junit_report.unpack_cases(results)
        known_files = set(outcome["files"])
    directory = logs / f"{source_attempt}.base"
    relative_cwd = Path(check["cwd"]).resolve().relative_to(Path(task["repo"]).resolve())
    lookup = test_lookup(results, {**check, "cwd": str(directory / relative_cwd)}, directory, known_files)
    return lookup, source_attempt, None, False
