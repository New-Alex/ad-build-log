"""Run proof probes in an isolated copy and report criterion-specific observations."""
import json
from decimal import Decimal
import math
from pathlib import Path
import subprocess
from tempfile import mkdtemp
from time import monotonic

from check_evidence import (base_changes, baseline_files, configured_command, ignored_paths,
                            outside_repo, path_in_repo, read_json, read_test_results,
                            remove_base, run_logged_check, test_lookup, worktree_link, worktree_paths, write_links)
import proof_changes
from check_dependencies import installed_dependencies


DEFAULTS = {"revert": False, "mutations": False, "repeat": 0, "threshold": 0.5, "timeout": 120}
LABELS = {
    "test_not_sensitive": "The criterion passed after every tested block was reverted",
    "weak_test": "The test missed too many valid mutations",
    "flaky": "The test produced different results across repeated runs",
    "test_weakened": "A test was skipped or a check was removed or weakened",
    "proof_incomplete": "Test proof could not finish. Run the check again or review manually",
}


def settings(value):
    if not isinstance(value, dict) or set(value) - DEFAULTS.keys():
        raise ValueError("proof: use revert, mutations, repeat, threshold or timeout")
    for key in ("revert", "mutations"):
        if key in value and type(value[key]) is not bool:
            raise ValueError(f"proof.{key}: expected a boolean")
    repeat = value.get("repeat", 0)
    if type(repeat) is not int or not 0 <= repeat <= 10:
        raise ValueError("proof.repeat: use an integer from 0 to 10")
    clean = dict(value)
    for key, low, high in (("threshold", 0, 1), ("timeout", 0, 3600)):
        if key not in value:
            continue
        number = value[key]
        if type(number) not in {int, float, Decimal} or not math.isfinite(number) or not low < number <= high:
            raise ValueError(f"proof.{key}: use a number above {low} and at most {high}")
        clean[key] = float(number)
    return clean


def save(db, task, brief):
    read_settings(task)
    if "proof" in brief:
        raw = dict(brief["proof"]) if isinstance(brief["proof"], dict) else brief["proof"]
        if isinstance(raw, dict) and raw:
            raw.setdefault("repeat", 3)
        db.execute("INSERT INTO task_proof VALUES (?,?)", (task["id"], json.dumps(settings(raw))))


def read_settings(task):
    return settings(read_json(task["config"]).get("proof", {}))


def effective(db, task, check):
    row = db.execute("SELECT settings FROM task_proof WHERE task=?", (task["id"],)).fetchone()
    if row is None:
        return check
    value = {**DEFAULTS, **read_settings(task), **json.loads(row[0])}
    return {**check, "proof": value} if value["revert"] or value["mutations"] or value["repeat"] else check


def reasons(details):
    proof = details.get("proof", {})
    return {code: LABELS[code] + (f": {proof['problem']}" if code == "proof_incomplete" and proof.get("problem") else "")
            for code in proof.get("reasons", [])}


class Incomplete(ValueError):
    pass


class Probes:
    def __init__(self, repo, check, files, links=None):
        self.links = links or {}
        self.repo, self.check, self.files = repo.resolve(), check, files
        self.relative_cwd = Path(check["cwd"]).resolve().relative_to(self.repo)
        self.known = set(files)
        self.number = 0

    def copy(self, folder):
        for name, data in self.files.items():
            self.write(folder, name, data)
        installed_dependencies(self.check, self.repo, folder)
        write_links(folder, self.links, [])

    @staticmethod
    def write(folder, name, data):
        destination = path_in_repo(folder, name)
        if data is None:
            destination.unlink(missing_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)

    def observe(self, folder, scratch, name, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise Incomplete("Not finished in time")
        self.number += 1
        stdout = scratch / f"{self.number}.stdout"
        stderr = scratch / f"{self.number}.stderr"
        report = scratch / f"{self.number}.report" if self.check.get("report") else None
        configured = configured_command(self.check, folder / self.relative_cwd, report)
        command = {**configured, "timeout": min(remaining, self.check["timeout"])}
        code, status, problem = run_logged_check(command, stdout, stderr, report)
        if status == "timeout":
            raise Incomplete("Not finished in time")
        if status != "completed":
            raise Incomplete(problem or status)
        try:
            results, _ = read_test_results(command, folder, (stdout, stderr), report, code)
        except (OSError, ValueError):
            return None
        result = test_lookup(results, command, folder, self.known)(name)
        return result["status"] if result["status"] not in {"ambiguous", "missing"} else None

    def change(self, folder, scratch, test, deadline, change):
        # Fresh files on every probe so test-generated files and language caches cannot affect it.
        try:
            folder.mkdir()
            self.copy(folder)
            self.write(folder, change.path, change.contents)
            return self.observe(folder, scratch, test, deadline)
        finally:
            if folder.exists():
                remove_base(folder)

    def criterion(self, scratch, row, pairs, test_paths, protections, state):
        settings = self.check["proof"]
        deadline = monotonic() + settings["timeout"]
        name = row["test"]
        revert = settings["revert"] and row["must_fail_on_base"]
        evidence = {"reasons": [], "reverts": [], "mutations": [], "repeats": []}
        flagged = evidence["reasons"]
        evidence["weakened"] = [warning for path in sorted(test_paths)
                                if path in pairs for warning in proof_changes.weakened(path, *pairs[path], name)]
        if evidence["weakened"]:
            flagged.append("test_weakened")
        code = [(path, *pairs[path]) for path in sorted(pairs.keys() - protections)
                if Path(path).suffix in proof_changes.SOURCE]
        folder = scratch / "tree"
        observed = evidence["repeats"]
        try:
            if state in {"ambiguous", "missing", "report_error"}:
                raise Incomplete("The selected test could not be read in the current run")
            for _ in range(settings["repeat"]):
                try:
                    folder.mkdir()
                    self.copy(folder)
                    observed.append(self.observe(folder, scratch, name, deadline))
                finally:
                    if folder.exists():
                        remove_base(folder)
            if len(set([state, *observed])) > 1 and (len(set(observed)) > 1 or
                                                      all(value is not None for value in observed)):
                flagged.append("flaky")
                return evidence
            if any(value is None for value in observed):
                raise Incomplete("The test could not be read in the temporary copy")
            if state != "ok":
                return evidence
            if not observed and (revert or settings["mutations"]):
                try:
                    folder.mkdir()
                    self.copy(folder)
                    if self.observe(folder, scratch, name, deadline) != "ok":
                        raise Incomplete("The original test did not pass in the temporary copy")
                finally:
                    if folder.exists():
                        remove_base(folder)
            if revert:
                reverts = evidence["reverts"]
                for path, before, after in code:
                    for change in proof_changes.rollbacks(path, before, after):
                        status = self.change(folder, scratch, name, deadline, change)
                        reverts.append(record(change, status))
                if reverts and all(item["outcome"] == "survived" for item in reverts):
                    flagged.append("test_not_sensitive")
                elif not any(item["outcome"] == "caught" for item in reverts):
                    raise Incomplete("No changed code block could be verified")
            if settings["mutations"]:
                from itertools import islice
                changes = (change for path, before, after in code
                           for change in proof_changes.mutations(path, before, after))
                mutants = evidence["mutations"]
                for change in islice(changes, 20):
                    mutants.append(record(change, self.change(folder, scratch, name, deadline, change)))
                total = sum(item["outcome"] != "invalid" for item in mutants)
                caught = sum(item["outcome"] == "caught" for item in mutants)
                evidence.update(caught=caught, valid_mutations=total)
                if not total:
                    raise Incomplete("No valid mutations could be verified")
                if caught / total < settings["threshold"]:
                    flagged.append("weak_test")
        except (Incomplete, OSError, ValueError) as exc:
            flagged.append("proof_incomplete")
            evidence["problem"] = str(exc)
        return evidence


def record(change, state):
    return {"path": change.path, "line": change.line, "original": change.original,
            "replacement": change.replacement,
            "outcome": "caught" if state in {"FAIL", "ERROR"} else "survived" if state == "ok" else "invalid"}


def inspect(repo, base, check, definitions, names, protected, current):
    if not check.get("proof") or not names:
        return {}
    folder = Path(mkdtemp(prefix="adbl-proof-"))
    try:
        outside_repo(folder, repo)
        files, untracked, marked = worktree_paths(repo)
        changed = base_changes(repo, base) | untracked | marked
        guarded = set().union(*protected.values())
        tracked = files.union(guarded.intersection(ignored_paths(repo)))
        snapshot, links = {}, {}
        for name in sorted(tracked):
            original = repo / name
            if original.is_symlink():
                if name in changed or name in guarded:
                    raise ValueError(f"Cannot safely probe a changed or protected symbolic link: {name}")
                links[name], _ = worktree_link(repo, name)
                continue
            path = path_in_repo(repo, name)
            if path.is_file():
                snapshot[name] = path.read_bytes()
        baselines = baseline_files(repo, base, changed)
        pairs = {name: (baselines.get(name), snapshot.get(name)) for name in changed
                 if baselines.get(name) != snapshot.get(name)}
        checks = Probes(repo, check, snapshot, links)
        return {row["id"]: checks.criterion(
            folder, row, pairs, names[row["test"]] | guarded, guarded, current[row["test"]]["status"]
        ) for row in definitions if row["test"]}
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        return {row["id"]: {"reasons": ["proof_incomplete"], "problem": str(exc)}
                for row in definitions if row["test"]}
    finally:
        remove_base(folder)
