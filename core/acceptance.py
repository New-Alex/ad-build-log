"""Local Git acceptance checks backed by SQLite."""

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from process_tree import process_alive
import usage as agent_usage
import pr_check
import review_reasons
import risk
import budget
import openrouter_usage
import database_schema
from runner_diagnostics import base_diagnostic_review
import collaboration
import proof_checks as test_proof
import base_check
from check_evidence import (
    ALWAYS_PROTECTED, protected_names,
    BASE_DISABLED,
    BASE_PASSED,
    STATES,
    add_base_evidence,
    api_presence,
    base_changes,
    can_contain_tests,
    baseline_files,
    configured_command,
    current_test_results,
    diff_for_path,
    fingerprint,
    fingerprint_details,
    fingerprint_from_paths,
    git,
    git_paths,
    head_revision,
    ignored_paths,
    manifest_changes,
    marked_changes,
    named_test_paths,
    now,
    outside_repo,
    pr_of,
    read_check,
    require_text,
    run_logged_check,
    saved_run_failures,
    test_comparison,
    test_inventory,
    worktree_paths,
)


def main(argv=None, prog=None):
    from acceptance_cli import main as command
    return command(argv, prog)


class Acceptance:
    def __init__(self, database, *, initialize=True, readonly=False):
        self.database = Path(database).resolve()
        if readonly:
            self.db = sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=15)
        else:
            if os.name == "posix":
                if not self.database.exists():
                    self.database.touch(mode=0o600)
                self.database.chmod(0o600)
            self.db = sqlite3.connect(self.database, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if initialize:
            database_schema.initialize(self.db, now())
        if not readonly:
            database_schema.history_chain.install(self.db)

    def task(self, task_id):
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError(f"Task not found: {task_id}")
        return row

    def criteria(self, task_id):
        return self.db.execute("SELECT * FROM criteria WHERE task=? ORDER BY rowid", (task_id,))

    def create(self, brief, directory, *, atomic=False):
        repo = (directory / require_text(brief["repo"], "repo")).resolve(strict=True)
        root = Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel").strip())).resolve()
        if repo != root:
            raise ValueError("repo must point to a Git root")
        outside_repo(self.database, repo)
        base = git(repo, "rev-parse", "--verify", "--end-of-options",
                   require_text(brief["base"], "base") + "^{commit}").strip().decode("ascii")
        task_id = require_text(brief["id"], "id")
        task = dict(id=task_id, goal=require_text(brief["goal"], "goal"), repo=str(repo), base=base,
                    config=str((directory / require_text(brief["config"], "config")).resolve()),
                    check_id=require_text(brief["check"], "check"))
        read_check(task)
        criteria = brief["criteria"]
        if not isinstance(criteria, list) or not criteria:
            raise ValueError("At least one criterion is required")
        protected = brief.get("protected", [])
        if not isinstance(protected, list):
            raise ValueError("protected: a list of paths or patterns is required")
        protected = {*ALWAYS_PROTECTED, *(require_text(pattern, "protected") for pattern in protected)}
        with nullcontext() if atomic else self.db:
            self.db.execute(
                "INSERT INTO tasks VALUES (:id,:goal,:repo,:base,:config,:check_id)", task
            )
            self.db.executemany("INSERT INTO protections VALUES (?,?)",
                                ((task_id, pattern) for pattern in sorted(protected)))
            for criterion in criteria:
                test = criterion.get("test")
                if test is not None:
                    require_text(test, "test")
                pr = criterion.get("pr")
                if pr is not None:
                    if test is not None:
                        raise ValueError("A criterion uses either test or pr, not both")
                    pr_check.parse_spec(pr)
                pending = criterion.get("pending_test", False)
                if type(pending) is not bool or (pending and (test or pr)):
                    raise ValueError("pending_test applies only to a criterion waiting for a test")
                must_fail = criterion.get("must_fail_on_base", True)
                if type(must_fail) is not bool:
                    raise ValueError("must_fail_on_base: expected a boolean")
                self.db.execute("INSERT INTO criteria(task,id,label,test,pr,must_fail_on_base,pending_test) VALUES (?,?,?,?,?,?,?)", (
                    task_id, require_text(criterion["id"], "criterion.id"),
                    require_text(criterion["label"], "criterion.label"), test, pr, must_fail, pending,
                ))
            risk.create(self.db, task, brief)
            budget.create(self.db, task, brief)
            test_proof.save(self.db, task, brief)
            for proposal in brief.get("proposals", []):
                self.db.execute("INSERT INTO proposals(task,title,source) VALUES (?,?,?)", (
                    task_id, require_text(proposal["title"], "proposal.title"),
                    require_text(proposal["source"], "proposal.source"),
                ))
        return task_id

    def protection_patterns(self, task_id):
        return {*ALWAYS_PROTECTED, *(row["pattern"] for row in self.db.execute(
            "SELECT pattern FROM protections WHERE task=?", (task_id,)))}

    def remember_manifest(self, digest, head, check, records):
        self.db.execute("INSERT OR IGNORE INTO manifests VALUES (?,?,?,?)", (
            digest, head, json.dumps(check, ensure_ascii=True, sort_keys=True),
            json.dumps(records, ensure_ascii=False),
        ))

    def tree_blocker(self, repo):
        row = self.db.execute("""
            SELECT a.id,a.status,a.reason,o.pid FROM attempts a JOIN tasks t ON t.id=a.task
            LEFT JOIN tree_reviews r ON r.attempt=a.id
            LEFT JOIN attempt_owners o ON o.attempt=a.id
            WHERE t.repo=? AND (a.status='running' OR (a.status='stop_unconfirmed' AND r.attempt IS NULL))
            ORDER BY a.id DESC LIMIT 1
            """, (repo,)).fetchone()
        if row is not None:
            row = {**dict(row), "kind": "check"}
            if row["status"] == "running" and self.interrupted(row["pid"]):
                row["status"] = "interrupted"
                row["reason"] = "The panel process exited before saving the result. Check by hand that it stopped."
        return row

    def check_config(self, task, policy=None):
        if policy is None:
            policy = risk.effective(self.db, task)
        return test_proof.effective(self.db, task, risk.check_config(read_check(task), policy))

    @staticmethod
    def interrupted(pid):
        return pid is None or not process_alive(pid)

    def prepare(self, task_id, *, repeat=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.task(task_id)
            repo = Path(task["repo"])
            check = self.check_config(task)
            logs = self.database.with_name(self.database.name + ".logs")
            outside_repo(logs, repo)
            logs.mkdir(exist_ok=True)
            blocker = self.tree_blocker(task["repo"])
            if blocker:
                if blocker["status"] == "running":
                    raise ValueError(f"A check is already running · attempt {blocker['id']}")
                raise ValueError(f"Stop not confirmed · resolve attempt {blocker['id']} first")
            before, head, records = fingerprint_details(repo, check)
            if repeat is not None:
                from investigation import validate_repeat
                validate_repeat(self, task_id, repeat, records, check)
            self.remember_manifest(before, head, check, records)
            attempt = self.db.execute(
                """INSERT INTO attempts(task,started,status,before,argv,cwd)
                   VALUES (?,?,'running',?,?,?)""",
                (task_id, now(), before, json.dumps(check["argv"], ensure_ascii=False), check["cwd"]),
            ).lastrowid
            self.db.execute("INSERT INTO attempt_owners VALUES (?,?)", (attempt, os.getpid()))
            stdout, stderr = (logs / f"{attempt}.{channel}.log" for channel in ("stdout", "stderr"))
            report = logs / f"{attempt}.junit.xml" if check.get("report") else None
            if report is not None:
                outside_repo(report, repo)
            run_check = configured_command(check, check["cwd"], report)
            self.db.execute("UPDATE attempts SET stdout=?,stderr=?,argv=? WHERE id=?",
                            (str(stdout), str(stderr), json.dumps(run_check["argv"], ensure_ascii=False), attempt))
        return attempt, task, check, before, stdout, stderr, report

    def execute(self, prepared):
        attempt, task, check, before, stdout, stderr, report = prepared
        task_id, repo = task["id"], Path(task["repo"])
        command = configured_command(check, check["cwd"], report)
        exit_code, status, reason = run_logged_check(command, stdout, stderr, report)
        try:
            after = fingerprint(repo, self.check_config(task))
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
            after = None
            if status == "completed":
                status, reason = "fingerprint_error", str(error)
        if status == "completed" and before != after:
            status, reason = "changed", "Files, HEAD or the check set changed during the run"
        definitions = list(self.criteria(task_id))
        current_details = {}
        comparison = None
        run_failures = []
        test_proofs = {}
        policy = risk.effective(self.db, task, definitions) if status == "completed" else None
        local_checks = any(not pr_of(row) for row in definitions)
        high_paths = policy and policy["high_paths"]
        low_criteria = risk.low_criteria(policy)
        if status == "completed" and local_checks:
            names = {row["test"] for row in definitions if row["test"]}
            lookup, current, current_problem, run_failures = current_test_results(
                check, repo, (stdout, stderr), report, exit_code)
            current_details = {name: lookup(name) for name in names}
            list_attempt, listed = base_check.base_results(self, attempt, task, check, stdout.parent)
            if listed["status"] == "stop_unconfirmed":
                status, reason = "stop_unconfirmed", listed["reason"]
            else:
                base = listed.get("results")
                base_problem = listed["reason"] or (listed["status"] if base is None else None)
                comparison = test_comparison(current, current_problem, base, list_attempt, base_problem)
                comparison["run_failures"] = run_failures
            if status == "completed" and any(
                row["must_fail_on_base"] and row["test"] and current_details[row["test"]]["status"] == "ok"
                for row in definitions
            ):
                base_lookup, base_attempt, base_problem, stop_unconfirmed = base_check.check_base(
                    self, attempt, task, check, stdout.parent, names)
                if stop_unconfirmed:
                    status, reason = "stop_unconfirmed", base_problem
        if status == "completed" and low_criteria and not local_checks:
            run_failures = saved_run_failures({"id": attempt, "status": status, "stdout": stdout,
                                               "stderr": stderr, "exit_code": exit_code}, None, check, repo)
        if status == "completed" and (local_checks or high_paths or low_criteria):
            try:
                all_files, untracked, marked = worktree_paths(repo)
                ignored = ignored_paths(repo)
                protection = self.check_paths(task, definitions, ignored, untracked, marked)
                if check.get("proof"):
                    test_proofs = test_proof.inspect(repo, task["base"], check, definitions, protection[2],
                        {row["id"]: set(self.protected_paths(row, *protection[1:])) for row in definitions},
                        current_details)
                    if test_proofs:
                        all_files, untracked, marked = worktree_paths(repo)
                        ignored = ignored_paths(repo)
                after, _, _ = fingerprint_from_paths(repo, self.check_config(task), head_revision(repo), all_files, ignored)
            except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
                after = None
                status, reason = "fingerprint_error", str(error)
            if status == "completed" and before != after:
                status, reason = "changed", "Files, HEAD or the check set changed during the run"

        with self.db:
            self.db.execute("""
                UPDATE attempts SET finished=?,status=?,reason=?,after=?,exit_code=?,stdout=?,stderr=?
                WHERE id=?
                """, (now(), status, reason, after, exit_code, str(stdout), str(stderr), attempt))
            if status == "completed":
                self.db.execute("INSERT INTO review_reason_checks VALUES (?)", (attempt,))
                if comparison is not None:
                    self.db.execute("INSERT INTO test_comparisons VALUES (?,?)", (
                        attempt, json.dumps(comparison, ensure_ascii=False),
                    ))
                run_failure = (risk.run_failure_message(exit_code, run_failures)
                               if (exit_code != 0 or run_failures) and low_criteria
                               and risk.low_paths(policy, protection[0]) else None)
                for criterion in definitions:
                    test = criterion["test"]
                    if pr_of(criterion):
                        details, raw, passed = pr_check.evidence(pr_of(criterion))
                        saved = stdout.with_name(f"{attempt}.pr-{criterion['id']}.json")
                        saved.write_text(raw, encoding="utf-8")
                        details["output"] = str(saved)
                    elif criterion["pending_test"]:
                        details, passed = {"reason": "Test not written yet"}, False
                    elif test is None:
                        details = {"exit_code": exit_code}
                        passed = exit_code == 0
                    else:
                        details = current_details[test]
                        passed = details["status"] == "ok"
                        if not criterion["must_fail_on_base"]:
                            details = {**details, "base": {"status": "disabled", "reason": BASE_DISABLED}}
                        elif passed:
                            details = add_base_evidence(details, base_lookup, base_attempt, base_problem)
                            if (check.get("runner") in (None, "pytest", "unittest")
                                    and (presence := api_presence(repo, details["base"]))):
                                details["api_presence"] = presence
                            if details["base"]["status"] == "ok":
                                passed = False
                                details["reason"] = BASE_PASSED
                    if criterion["id"] in test_proofs:
                        details = {**details, "proof": test_proofs[criterion["id"]]}
                    self.db.execute("INSERT INTO evidence VALUES (?,?,?,?,?)", (
                        attempt, criterion["id"], before, int(passed),
                        json.dumps(details, ensure_ascii=False),
                    ))
                    protected = [] if pr_of(criterion) else self.protected_paths(criterion, *protection[1:])
                    reasons = review_reasons.categories(
                        passed, details, protected, {} if pr_of(criterion) else comparison or {})
                    if passed and policy:
                        reasons.update(risk.reasons(policy, criterion["id"], protection[0] if high_paths else ()))
                    if run_failure:
                        reasons["run_failures"] = run_failure
                    for category, detail in reasons.items():
                        self.db.execute("INSERT INTO review_reasons VALUES (?,?,?,?)",
                                        (attempt, criterion["id"], category, detail))
        return attempt

    def run(self, task_id):
        return self.execute(self.prepare(task_id))

    def resolve_stop(self, attempt, who, basis):
        require_text(who, "who")
        require_text(basis, "basis")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("""
                SELECT a.status,o.pid FROM attempts a LEFT JOIN attempt_owners o ON o.attempt=a.id WHERE a.id=?
                """, (attempt,)).fetchone()
            interrupted = row and row["status"] == "running" and self.interrupted(row["pid"])
            if not interrupted and (row is None or row["status"] != "stop_unconfirmed"):
                raise ValueError("Needs an interrupted attempt or an attempt with an unconfirmed stop")
            if interrupted:
                self.db.execute("""
                    UPDATE attempts SET status='interrupted',finished=?,reason=?
                    WHERE id=?
                    """, (now(), "Attempt interrupted, the owner checked the stop", attempt))
            self.db.execute("INSERT INTO tree_reviews VALUES (?,?,?,?)", (attempt, who, basis, now()))

    @staticmethod
    def protected_paths(criterion, guarded, named):
        return sorted(guarded | named.get(criterion["test"], set()))

    def check_paths(self, task, definitions, ignored, untracked, marked, diff=None):
        repo, base = Path(task["repo"]), task["base"]
        paths = (base_changes(repo, base) if diff is None else diff) | untracked
        hidden = marked - paths
        # Cards made by an older version stored only their own list: the defaults apply to them too.
        patterns = self.protection_patterns(task["id"])
        guarded = set(protected_names(paths.union(hidden, ignored), patterns))
        names = {row["test"] for row in definitions if row["test"]}
        candidates = {name for name in (paths | hidden) - guarded if names and can_contain_tests(name)}
        baselines = baseline_files(repo, base, hidden | candidates)
        files = sorted(paths | marked_changes(repo, hidden, baselines))
        guarded.intersection_update(set(files).union(ignored))
        named = named_test_paths(repo, sorted(candidates.intersection(files)), names, baselines)
        return files, guarded, named

    def snapshot(self, task_id, fresh=False):
        task = self.task(task_id)
        check = self.check_config(task)
        repo = Path(task["repo"])
        base = task["base"]
        # These Git reads do not depend on each other, and process startup dominates small repos.
        with ThreadPoolExecutor(max_workers=4) as executor:
            head_job = executor.submit(head_revision, repo)
            paths_job = executor.submit(worktree_paths, repo)
            ignored_job = executor.submit(ignored_paths, repo)
            diff_job = executor.submit(base_changes, repo, base)
        all_files, untracked, marked = paths_job.result()
        ignored = ignored_job.result()
        current, current_head, current_records = fingerprint_from_paths(repo, check, head_job.result(), all_files, ignored)
        definitions = list(self.criteria(task_id))
        files, guarded, named = self.check_paths(task, definitions, ignored, untracked, marked, diff_job.result())
        attempts = [dict(row) for row in self.db.execute(
            "SELECT * FROM attempts WHERE task=? ORDER BY id", (task_id,)
        )]
        latest = attempts[-1] if attempts else None
        comparison = None
        if latest:
            stored = self.db.execute("SELECT details FROM test_comparisons WHERE attempt=?", (latest["id"],)).fetchone()
            if stored:
                comparison = json.loads(stored["details"])
        for attempt in attempts:
            attempt["outcome"] = self.attempt_outcome(attempt)
        evidence = {} if latest is None else {row["criterion"]: dict(row) for row in
            self.db.execute("SELECT * FROM evidence WHERE attempt=?", (latest["id"],))}
        changes_cache = {}
        criteria = []
        for row in definitions:
            pr = pr_of(row)
            protected = [] if pr else self.protected_paths(row, guarded, named)
            proof = evidence.get(row["id"])
            state = "unchecked"
            reason = (latest["reason"] or latest["status"]) if latest else None
            changed_since = []
            legacy_base_review = False
            if row["pending_test"]:
                proof = None
                reason = "Test not written yet"
            elif proof is not None:
                proof["details"] = json.loads(proof["details"])
                if base := proof["details"].get("base"):
                    updated = base_diagnostic_review(base)
                    legacy_base_review = base["status"] in {"FAIL", "ERROR"} and updated["status"] == "unavailable"
                    proof["details"]["base"] = updated
                if proof["fingerprint"] != current:
                    if proof["fingerprint"] not in changes_cache:
                        old = self.db.execute("SELECT * FROM manifests WHERE fingerprint=?",
                                              (proof["fingerprint"],)).fetchone()
                        changes_cache[proof["fingerprint"]] = (
                            manifest_changes(old, current_head, check, current_records) if old else [])
                    changed_since = changes_cache[proof["fingerprint"]]
                    state = "stale"
                    reason = ("Files changed after the check: " + ", ".join(changed_since[:12])
                              + (f" and {len(changed_since) - 12} more" if len(changed_since) > 12 else "")
                              if changed_since else "Files, HEAD or the check set changed after the check")
                elif proof["passed"] and pr:
                    try:
                        notes = pr_check.changed(proof["details"], pr_check.current(pr, fresh))
                    except pr_check.PrError as error:
                        notes = None
                        state, reason = "stale", f"Could not re-read the PR: {error}"
                    if notes:
                        state, reason, changed_since = "stale", "Changed on GitHub after the check: " + "; ".join(notes), notes
                    elif notes is not None:
                        state, reason = "confirmed", None
                elif proof["passed"] and row["test"] and row["must_fail_on_base"] and "base" not in proof["details"]:
                    state, reason = "stale", "A base check is required. Run the check again."
                elif proof["passed"] and (base := proof["details"].get("base", {})).get("diagnostic", base.get("import_error")):
                    state, reason = "protected", proof["details"]["base"]["reason"]
                elif proof["passed"] and comparison and comparison["reason"]:
                    base = proof["details"].get("base", {})
                    state = "protected"
                    reason = (base["reason"] if base.get("problem") and base["problem"] == comparison["base_problem"]
                              else comparison["reason"])
                elif proof["passed"] and proof["details"].get("base", {}).get("status") == "unavailable":
                    state, reason = "protected", proof["details"]["base"]["reason"]
                elif proof["passed"] and (reasons := test_proof.reasons(proof["details"])):
                    state, reason = "protected", ". ".join(reasons.values())
                elif proof["passed"] and protected:
                    state, reason = "protected", "Check files differ from the card base"
                else:
                    state = "confirmed" if proof["passed"] else "failed"
                    reason = None if proof["passed"] else proof["details"].get(
                        "reason", None if pr else "The check output does not confirm the criterion")
            label_state = STATES[state]
            if state == "protected":
                base = proof["details"].get("base", {})
                if base.get("import_error"):
                    label_state = "base import failed, manual review needed"
                elif base.get("status") == "unavailable":
                    label_state = "base evidence needs manual review"
            criteria.append({**dict(row), "state": state, "label_state": label_state,
                             "reason": reason, "evidence": proof, "protected_files": protected,
                             "changed_since": changed_since,
                             **({"legacy_base_review": True} if legacy_base_review else {})})
        policy = risk.effective(self.db, task, definitions)
        failures = (saved_run_failures(latest, comparison, check, repo)
                    if latest and risk.low_criteria(policy) and risk.low_paths(policy, files) else [])
        policy = risk.assess(policy, files, criteria, latest, failures)
        review = collaboration.review_state(self.db, task_id, current)
        if policy and policy["ready"] and review["waiting"]:
            policy.update(ready=False, policy_blocker=review["message"])
        if policy:
            for criterion in criteria:
                ident = criterion["id"]
                criterion["risk"] = policy["criteria"][ident]
                criterion["risk_reasons"] = risk.reasons(policy, ident)
        decisions = [dict(row) for row in self.db.execute(
            "SELECT * FROM decisions WHERE task=? ORDER BY id", (task_id,)
        )]
        tree_reviews = [dict(row) for row in self.db.execute("""
            SELECT r.* FROM tree_reviews r JOIN attempts a ON a.id=r.attempt WHERE a.task=?
            ORDER BY r.attempt
            """, (task_id,))]
        closed = bool(decisions and latest and decisions[-1]["fingerprint"] == current
                      and decisions[-1]["attempt"] == latest["id"])
        for decision in decisions:
            saved_policy = self.db.execute("SELECT policy FROM decision_risk WHERE decision=?", (decision["id"],)).fetchone()
            if saved_policy:
                decision["risk"] = json.loads(saved_policy[0])
            decision["manual"] = [row["criterion"] for row in self.db.execute(
                "SELECT criterion FROM manual_reviews WHERE decision=? ORDER BY criterion",
                (decision["id"],),
            )]
        if closed:
            recorded_manual = set(decisions[-1]["manual"])
            required_manual = {row["id"] for row in criteria if risk.manual(row)}
            newly_reviewed = {
                row["id"] for row in criteria if row.get("legacy_base_review") and row["state"] == "protected"
                and not row["protected_files"] and not row.get("risk_reasons")
            }
            closed = (recorded_manual <= required_manual <= recorded_manual | newly_reviewed
                      and all(row["state"] in ("confirmed", "protected") for row in criteria))
            if closed:
                for row in criteria:
                    if row["id"] in required_manual - recorded_manual:
                        row["acceptance_note"] = "Accepted before this base evidence required manual review."
                        row["label_state"] = "accepted under previous rules"
        blocker = self.tree_blocker(task["repo"])
        runs = [dict(row) for row in self.db.execute("""
            SELECT r.id,r.executor,r.finished,r.status,r.reason,r.exe AS log,r.thread_id,r.usage,
                   COALESCE(rr.role,'executor') AS role,
                   r.final_message,t.data AS turns,f.last_event,f.pid,s.data AS live
            FROM runs r LEFT JOIN run_turns t ON t.run=r.id
            LEFT JOIN review_run_roles rr ON rr.run=r.id
            LEFT JOIN log_followers f ON f.run=r.id
            LEFT JOIN run_session_usage s ON s.run=r.id WHERE r.task=? ORDER BY r.id
        """, (task_id,))]
        charges = openrouter_usage.for_card(self.db, task_id)
        for run in runs:
            run["reported_charge"] = charges.get(run["id"])
            run["usage"] = json.loads(run["usage"]) if run["usage"] else None
            charge = run["reported_charge"]
            if charge and run["usage"] and run["status"] != "following":
                charge["discrepancy"] = {key: [value, run["usage"][key]] for key, value in charge["usage"].items()
                                         if key in run["usage"] and value != run["usage"][key]}
            run["turns"] = json.loads(run["turns"]) if run["turns"] else []
            run["live"] = json.loads(run["live"]) if run["live"] else None
            pid = run.pop("pid")
            if run["status"] == "following":
                if not pid or not process_alive(pid):
                    run.update(status="incomplete", reason="following interrupted; resume manually")
                else:
                    live = run["live"] or {}
                    measured = live.get("usage") or (None if live.get("not_reported") else run["usage"])
                    run["cost"] = (agent_usage.run_cost(task, run["executor"], measured)
                                   if len(live.get("by_model", [])) < 2 else None)
        limit = budget.evaluate(self.db, task)
        if policy and (reasons := risk.run_policy_blockers(limit, runs)):
            policy["check_policy_blocker"] = policy["policy_blocker"]
            policy["policy_blockers"] = [*filter(None, [policy["policy_blocker"]]), *reasons]
            policy.update(ready=False, policy_blocker=". ".join(policy["policy_blockers"]))
        return {"task": dict(task), "fingerprint": current, "check": check,
                "publications": [dict(r) for r in self.db.execute(
                    "SELECT * FROM publications WHERE task=? ORDER BY id", (task_id,))],
                "attempts": attempts, "criteria": criteria, "decisions": decisions, "closed": closed,
                "test_comparison": comparison, "collaboration": review,
                "files": files, "tree_blocker": blocker, "tree_reviews": tree_reviews,
                "runs": runs, "reported_charge": openrouter_usage.card_total(runs),
                "usage": agent_usage.card_usage(self.db, dict(task)),
                **({"risk": policy} if policy else {}),
                **({"budget": limit, "budget_events": budget.events(self.db, task_id)} if limit else {})}

    def attempt_outcome(self, attempt):
        """Plain-language result of one check attempt (not just 'completed')."""
        if attempt["status"] != "completed":
            return None
        rows = self.db.execute("SELECT passed, details FROM evidence WHERE attempt=? ORDER BY criterion",
                               (attempt["id"],)).fetchall()
        failed = sum(1 for row in rows if not row["passed"])
        base_reasons = {}
        for row in rows:
            base = base_diagnostic_review(json.loads(row["details"]).get("base", {}))
            if base.get("diagnostic") or base.get("import_error"):
                base_reasons[base["reason"]] = None
        tests = ""
        try:
            tail = Path(attempt["stderr"]).read_text(encoding="utf-8", errors="replace")[-4000:]
            ran = re.search(r"^Ran (\d+) tests?", tail, re.M)
            bad = re.search(r"^FAILED \((.*)\)$", tail, re.M)
            if ran:
                broken = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", bad.group(1))) if bad else 0
                tests = f"{ran.group(1)} tests, {broken} failed"
        except (OSError, TypeError):
            pass
        verdict = (f"{failed} of {len(rows)} criteria failed" if failed
                   else f"criteria tests passed ({len(rows)} of {len(rows)})")
        return " · ".join(filter(None, ["Check: " + verdict, tests, *base_reasons]))

    def review_stats(self, since=None, until=None):
        with self.db:
            self.db.execute("BEGIN")
            return review_reasons.stats(self.db, since, until)

    def stats(self, since=None, until=None):
        with self.db:
            self.db.execute("BEGIN")
            accepted = {row["task"] for row in self.db.execute("SELECT DISTINCT task FROM decisions")}
            return {**agent_usage.stats(self.db, accepted),
                    "review_reasons": review_reasons.stats(self.db, since, until)}

    def status(self, task_id):
        with self.db:
            self.db.execute("BEGIN")
            return self.snapshot(task_id)

    def close(self, task_id, who, basis, manual=(), expected=None, *, by_policy=False):
        require_text(who, "who")
        basis = risk.POLICY_BASIS if by_policy else require_text(basis, "basis")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            report = self.snapshot(task_id, fresh=True)
            if report["tree_blocker"]:
                raise ValueError("Close rejected. A check is still running or a stop is not confirmed")
            if expected is not None and expected != report["fingerprint"]:
                raise ValueError("The card has changed. Open the current results")
            policy = report.get("risk")
            if by_policy and not (policy and policy["ready"]):
                if policy and policy["policy_blocker"]:
                    raise ValueError(policy["policy_blocker"])
                paths = ", ".join((policy or {}).get("outside_low_paths", []))
                raise ValueError("Close rejected. The card is not ready to accept by low-risk policy"
                                 + (f": changed files outside low paths: {paths}" if paths else ""))
            pending = {row["id"] for row in report["criteria"] if risk.manual(row)}
            reasons = []
            for row in report["criteria"]:
                if row["id"] in pending and row["id"] in manual:
                    continue
                if row["state"] != "confirmed" or row["id"] in pending:
                    reason = row["reason"] or ", ".join(row.get("risk_reasons", {}).values())
                    reasons.append(f"{row['id']}: {row['label_state']}" + (f" ({reason})" if reason else ""))
            if reasons:
                raise ValueError("Close rejected. " + "; ".join(reasons))
            task = report["task"]
            if fingerprint(Path(task["repo"]), self.check_config(task)) != report["fingerprint"]:
                raise ValueError("Close rejected. Files changed while closing")
            if report["closed"]:
                return report["decisions"][-1]["id"]
            decision = self.db.execute("""
                INSERT INTO decisions(task,who,basis,at,fingerprint,attempt) VALUES (?,?,?,?,?,?)
                """, (task_id, who, basis, now(), report["fingerprint"],
                      report["attempts"][-1]["id"])).lastrowid
            self.db.executemany("INSERT INTO manual_reviews VALUES (?,?)",
                                ((decision, criterion) for criterion in sorted(pending)))
            risk.record(self.db, decision, policy)
            accepted_with_failures = bool(not by_policy and policy and policy["policy_blocker"]
                                          and (policy["run_failures"] or report["attempts"][-1]["exit_code"] != 0))
            review_reasons.record_decision(self.db, decision, report["criteria"], report["test_comparison"],
                                           accepted_with_failures=accepted_with_failures)
        import github_delivery
        github_delivery.publish(self, task_id)
        return decision

    def summary(self, task_id, body_override=None, *, save=True, expected=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE" if save else "BEGIN")
            report = self.snapshot(task_id)
            task, check = report["task"], report["check"]
            repo = Path(task["repo"])
            changed = report["files"]
            if expected is not None and expected != report["fingerprint"]:
                raise ValueError("Files have changed. Build a fresh summary")
            proposals = self.db.execute("SELECT * FROM proposals WHERE task=? ORDER BY number", (task_id,))
            lines = [f"# {task_id}", "", task["goal"], "", f"- Repository: {repo}",
                     f"- Base: {task['base']}", f"- Fingerprint: {report['fingerprint']}",
                     f"- Command (argv): {json.dumps(check['argv'], ensure_ascii=False)}",
                     f"- Working folder: {check['cwd']}",
                     "- " + agent_usage.describe(report["usage"]["total"]), "", "## Criteria", ""]
            if report.get("risk"):
                lines[-2:-2] = risk.summary(report["risk"]) + [""]
            if report.get("budget"):
                lines[-2:-2] = budget.summary(report["budget"], report["budget_events"]) + [""]
            attempts = {row["id"]: row for row in report["attempts"]}
            for row in report["criteria"]:
                lines.append(f"- {row['id']} · {row['label']}: {row['label_state']}")
                if row.get("acceptance_note"):
                    lines.append(f"  - {row['acceptance_note']}")
                if row["reason"]:
                    lines.append(f"  - {row['reason']}")
                if row["protected_files"]:
                    lines.append("  - Check files: " + ", ".join(row["protected_files"]))
                proof = row["evidence"]
                if proof:
                    attempt = attempts[proof["attempt"]]
                    lines.append(f"  - Attempt {attempt['id']} · {attempt['finished']} · "
                                 f"{proof['fingerprint']} · {json.dumps(proof['details'], ensure_ascii=False)}")
                    base = proof["details"].get("base")
                    if base:
                        lines.append(f"  - Base run: {base.get('reason') or base['status']}")
                    for channel in ("stdout", "stderr"):
                        uri = Path(attempt[channel]).as_uri()
                        lines.append(f"  - [{channel}]({uri})")
            comparison = report["test_comparison"]
            if comparison is not None:
                base, current = (comparison[field] if comparison[field] is not None else "unavailable"
                                 for field in ("base_count", "current_count"))
                lines.extend(["", "## Tests compared with the base", "",
                              f"- Base: {base}. Current: {current}."])
                for field, label in (("missing", "Missing"), ("newly_skipped", "Newly skipped")):
                    lines.append(f"- {label}: " + (", ".join(comparison[field]) or "None"))
                if comparison["reason"]:
                    lines.append("- " + comparison["reason"])
            lines.extend(["", "## Changed files", ""])
            lines.extend(f"- {name}" for name in sorted(changed))
            if not changed:
                lines.append("- None")
            lines.extend(["", "## Open proposals", ""])
            lines.extend([f"- {row['title']} · {row['source']}" for row in proposals] or ["- None"])
            if report["closed"]:
                decision = report["decisions"][-1]
                step = f"Card accepted. {decision['who']} · {decision['basis']} · {decision['at']}"
            elif all(row["state"] == "confirmed" for row in report["criteria"]):
                step = "Review the evidence and record the owner's decision."
            else:
                step = "Go through the reasons in the criteria and run the check command again."
            lines.extend(["", "## Next step", "", step, ""])
            body = "\n".join(lines) if body_override is None else require_text(body_override, "summary")
            if fingerprint(repo, self.check_config(task)) != report["fingerprint"]:
                raise ValueError("Files changed while building the summary. Build it again")
            if save:
                self.db.execute("INSERT INTO summaries(task,at,fingerprint,body) VALUES (?,?,?,?)",
                                (task_id, now(), report["fingerprint"], body))
                return body
            return {"body": body, "fingerprint": report["fingerprint"]}


if __name__ == "__main__":
    raise SystemExit(main())
