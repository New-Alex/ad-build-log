"""Local Git acceptance checks backed by SQLite."""

import argparse
import ast
import difflib
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from process_tree import process_alive, run_command
import usage as agent_usage


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, goal TEXT NOT NULL, repo TEXT NOT NULL,
    base TEXT NOT NULL, config TEXT NOT NULL, check_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS criteria (
    task TEXT REFERENCES tasks(id), id TEXT, label TEXT NOT NULL, test TEXT,
    PRIMARY KEY (task, id)
);
CREATE TABLE IF NOT EXISTS proposals (
    number INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
    title TEXT NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), started TEXT NOT NULL,
    finished TEXT, status TEXT NOT NULL, reason TEXT, before TEXT NOT NULL,
    after TEXT, argv TEXT NOT NULL, cwd TEXT NOT NULL, exit_code INTEGER,
    stdout TEXT, stderr TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    attempt INTEGER REFERENCES attempts(id), criterion TEXT, fingerprint TEXT NOT NULL,
    passed INTEGER NOT NULL, details TEXT NOT NULL,
    PRIMARY KEY (attempt, criterion)
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), who TEXT NOT NULL,
    basis TEXT NOT NULL, at TEXT NOT NULL, fingerprint TEXT NOT NULL,
    attempt INTEGER REFERENCES attempts(id)
);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), at TEXT NOT NULL,
    fingerprint TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS protections (
    task TEXT REFERENCES tasks(id), pattern TEXT, PRIMARY KEY (task, pattern)
);
CREATE TABLE IF NOT EXISTS manual_reviews (
    decision INTEGER REFERENCES decisions(id), criterion TEXT, PRIMARY KEY (decision, criterion)
);
CREATE TABLE IF NOT EXISTS tree_reviews (
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id), who TEXT NOT NULL,
    basis TEXT NOT NULL, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempt_owners (
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id), pid INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS manifests (
    fingerprint TEXT PRIMARY KEY, head TEXT NOT NULL, check_json TEXT NOT NULL, files TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worktrees (
    task TEXT PRIMARY KEY REFERENCES tasks(id), origin TEXT NOT NULL, path TEXT NOT NULL,
    branch TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cleanups (
    task TEXT PRIMARY KEY REFERENCES tasks(id), head TEXT NOT NULL,
    archive_ref TEXT NOT NULL, snapshot TEXT NOT NULL, finished TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), executor TEXT NOT NULL,
    started TEXT NOT NULL, finished TEXT, status TEXT NOT NULL, reason TEXT,
    argv TEXT NOT NULL, cwd TEXT NOT NULL, exe TEXT NOT NULL, version TEXT,
    thread_id TEXT, exit_code INTEGER, usage TEXT, final_message TEXT,
    stdout TEXT, stderr TEXT, prompt TEXT NOT NULL, stop_requested TEXT,
    check_attempt INTEGER, owner_pid INTEGER, reviewed_by TEXT, review_basis TEXT
);
CREATE TABLE IF NOT EXISTS run_events (
    run INTEGER REFERENCES runs(id), seq INTEGER, at TEXT NOT NULL,
    type TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY (run, seq)
);
"""

STATES = {
    "unchecked": "not checked",
    "failed": "failed",
    "confirmed": "confirmed",
    "stale": "needs a new check",
    "protected": "test changed, manual review needed",
}
TEST_LINE = re.compile(r"^(\S+) \(([^()]+)\)(?:\n[^\n]*?)? \.\.\. (ok|FAIL|ERROR)$", re.M)
TEST_FAILURE = re.compile(
    r"^(FAIL|ERROR): (\S+) \(([^()]+)\)\r?\n[-]+\r?\n(.*?)(?=^[=-]{10,}|\Z)",
    re.M | re.S,
)
TEST_FOOTER = re.compile(
    r"^Ran [1-9]\d* tests? in [^\n]+\n(?:\s*\n)*(?:OK|FAILED)(?: \([^\n]*\))?$",
    re.M,
)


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


def git(repo, *args):
    return subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(repo), *args], capture_output=True, check=True,
        stdin=subprocess.DEVNULL,
    ).stdout


def git_paths(output):
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def changed_paths(repo, base):
    paths = set(git_paths(git(repo, "diff", "--no-renames", "--name-only", "-z", base, "--")))
    paths.update(git_paths(git(repo, "ls-files", "-o", "--exclude-standard", "-z")))
    # Git can omit files marked assume-unchanged or skip-worktree.
    for item in git_paths(git(repo, "ls-files", "-v", "-z")):
        tag, filename = item.split(" ", 1)
        if (tag.islower() or tag == "S") and filename not in paths:
            path = path_in_repo(repo, filename)
            actual = path.read_bytes() if path.is_file() else None
            if actual != baseline_bytes(repo, base, filename):
                paths.add(filename)
    return sorted(paths)


def baseline_bytes(repo, base, filename):
    kind = git(repo, "ls-tree", base, "--", filename)
    if not kind:
        return None
    if kind.split(b" ", 2)[1] != b"blob":
        raise ValueError(f"Expected a file in the base revision: {filename}")
    return git(repo, "show", f"{base}:{filename}")


def path_in_repo(repo, filename):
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


def named_test_paths(repo, base, files, names):
    matches = {name: set() for name in names}
    if not names:
        return matches
    for filename in (name for name in files if name.endswith(".py")):
        path = path_in_repo(repo, filename)
        baseline = baseline_bytes(repo, base, filename) or b""
        current = path.read_bytes() if path.is_file() else b""
        for content in (baseline, current):
            try:
                tree = ast.parse(content)
            except (SyntaxError, ValueError):
                continue
            defined = {node.name for node in ast.walk(tree)
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for name in names:
                if name.rsplit(".", 1)[-1] in defined:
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


def fingerprint_details(repo, check):
    head = git(repo, "rev-parse", "HEAD").strip().decode("ascii")
    files = sorted(set(git_paths(git(repo, "ls-files", "-co", "--exclude-standard", "-z"))))
    records = []
    for name in files:
        path = repo / name
        if path.is_symlink():
            raise ValueError(f"Symbolic links are not supported: {name}")
        if not path.resolve().is_relative_to(repo):
            raise ValueError(f"Path outside the repository: {name}")
        if path.is_dir():
            raise ValueError(f"Nested repository or a folder instead of a file: {name}")
        try:
            digest = content_hash(path)
        except FileNotFoundError:
            digest = None
        records.append([name, digest])
    digest = hashlib.sha256(
        json.dumps([head, check, records], ensure_ascii=True, sort_keys=True).encode("ascii")
    ).hexdigest()
    return digest, head, records


def read_check(task):
    repo = Path(task["repo"])
    source = Path(task["config"]).resolve()
    if source.is_relative_to(repo):
        raise ValueError("The check configuration must be outside the repository")
    raw = read_json(source)["checks"][task["check_id"]]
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
    executable = executable.resolve(strict=True)
    if not executable.is_file() or (os.name == "nt" and executable.suffix.lower() != ".exe"):
        raise ValueError("Windows needs an .exe executable")
    timeout = raw["timeout"]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout: a positive number of seconds is required")
    return {"version": raw["version"], "argv": [str(executable), *argv[1:]],
            "cwd": str(cwd), "timeout": timeout}


def parse_unittest(output, cwd, repo):
    results = {}
    for name, qualified, status in TEST_LINE.findall(output):
        key = qualified if qualified.endswith(f".{name}") else f"{qualified}.{name}"
        results[key] = {"test": name, "status": status}
    for status, name, qualified, trace in TEST_FAILURE.findall(output):
        details = {"test": name, "status": status}
        frames = re.findall(r'^\s*File "([^"]+)", line (\d+)', trace, re.M)
        for filename, line in reversed(frames):
            path = (cwd / filename).resolve()
            if path.is_relative_to(repo):
                details["location"] = f"{path.relative_to(repo).as_posix()}:{line}"
                break
        mismatch = re.search(r"^AssertionError: (.+?) != (.+)$", trace, re.M)
        if mismatch:
            details["actual"], details["expected"] = mismatch.groups()
        key = qualified if qualified.endswith(f".{name}") else f"{qualified}.{name}"
        results[key] = details
    return results


class Acceptance:
    def __init__(self, database, *, initialize=True, readonly=False):
        self.database = Path(database).resolve()
        if readonly:
            self.db = sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=15)
        else:
            self.db = sqlite3.connect(self.database, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if initialize:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)

    def task(self, task_id):
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError(f"Task not found: {task_id}")
        return row

    def criteria(self, task_id):
        return self.db.execute("SELECT * FROM criteria WHERE task=? ORDER BY rowid", (task_id,))

    def create(self, brief, directory):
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
        protected = brief.get("protected", ["tests/**"])
        if not isinstance(protected, list):
            raise ValueError("protected: a list of paths or patterns is required")
        protected = {"tests/**", *(require_text(pattern, "protected") for pattern in protected)}
        with self.db:
            self.db.execute(
                "INSERT INTO tasks VALUES (:id,:goal,:repo,:base,:config,:check_id)", task
            )
            self.db.executemany("INSERT INTO protections VALUES (?,?)",
                                ((task_id, pattern) for pattern in sorted(protected)))
            for criterion in criteria:
                test = criterion.get("test")
                if test is not None:
                    require_text(test, "test")
                self.db.execute("INSERT INTO criteria VALUES (?,?,?,?)", (
                    task_id, require_text(criterion["id"], "criterion.id"),
                    require_text(criterion["label"], "criterion.label"), test,
                ))
            for proposal in brief.get("proposals", []):
                self.db.execute("INSERT INTO proposals(task,title,source) VALUES (?,?,?)", (
                    task_id, require_text(proposal["title"], "proposal.title"),
                    require_text(proposal["source"], "proposal.source"),
                ))
        return task_id

    def remember_manifest(self, digest, head, check, records):
        self.db.execute("INSERT OR IGNORE INTO manifests VALUES (?,?,?,?)", (
            digest, head, json.dumps(check, ensure_ascii=True, sort_keys=True),
            json.dumps(records, ensure_ascii=False),
        ))

    def run_blocker(self, repo):
        row = self.db.execute("""
            SELECT r.id,r.status,r.reason,r.owner_pid FROM runs r JOIN tasks t ON t.id=r.task
            WHERE t.repo=? AND (r.status='running' OR (r.status='stop_unconfirmed' AND r.reviewed_by IS NULL))
            ORDER BY r.id DESC LIMIT 1
            """, (repo,)).fetchone()
        if row is None:
            return None
        row = {**dict(row), "kind": "run"}
        if row["status"] == "running":
            if self.interrupted(row["owner_pid"]):
                row["status"] = "interrupted"
                row["reason"] = ("The panel exited while the executor was running. "
                                 "Make sure the processes have stopped, then record a decision.")
            else:
                row["reason"] = f"Executor is running · run {row['id']}"
        return row

    def tree_blocker(self, repo):
        run = self.run_blocker(repo)
        if run:
            return run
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

    @staticmethod
    def interrupted(pid):
        return pid is None or (os.name == "nt" and not process_alive(pid))

    def prepare(self, task_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.task(task_id)
            self.require_working_copy(task_id)
            repo = Path(task["repo"])
            check = read_check(task)
            logs = self.database.with_name(self.database.name + ".logs")
            outside_repo(logs, repo)
            logs.mkdir(exist_ok=True)
            blocker = self.tree_blocker(task["repo"])
            if blocker:
                if blocker["kind"] == "run" and blocker["status"] == "running":
                    raise ValueError(f"Executor is still running · run {blocker['id']}")
                if blocker["status"] == "running":
                    raise ValueError(f"A check is already running · attempt {blocker['id']}")
                unit = "executor run" if blocker["kind"] == "run" else "attempt"
                raise ValueError(f"Stop not confirmed · resolve {unit} {blocker['id']} first")
            before, head, records = fingerprint_details(repo, check)
            self.remember_manifest(before, head, check, records)
            attempt = self.db.execute(
                """INSERT INTO attempts(task,started,status,before,argv,cwd)
                   VALUES (?,?,'running',?,?,?)""",
                (task_id, now(), before, json.dumps(check["argv"], ensure_ascii=False), check["cwd"]),
            ).lastrowid
            self.db.execute("INSERT INTO attempt_owners VALUES (?,?)", (attempt, os.getpid()))
            stdout, stderr = (logs / f"{attempt}.{channel}.log" for channel in ("stdout", "stderr"))
            self.db.execute("UPDATE attempts SET stdout=?,stderr=? WHERE id=?",
                            (str(stdout), str(stderr), attempt))
        return attempt, task, check, before, stdout, stderr

    def execute(self, prepared):
        attempt, task, check, before, stdout, stderr = prepared
        task_id, repo = task["id"], Path(task["repo"])
        try:
            with stdout.open("xb") as out, stderr.open("xb") as err:
                exit_code, status, reason, stopped = run_command(check, out, err)
                if stopped is False:
                    status = "stop_unconfirmed"
        except OSError as error:
            exit_code, status, reason = None, "launch_error", str(error)
        try:
            after = fingerprint(repo, read_check(task))
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
            after = None
            if status == "completed":
                status, reason = "fingerprint_error", str(error)
        if status == "completed" and before != after:
            status, reason = "changed", "Files, HEAD or the check set changed during the run"
        with self.db:
            self.db.execute("""
                UPDATE attempts SET finished=?,status=?,reason=?,after=?,exit_code=?,stdout=?,stderr=?
                WHERE id=?
                """, (now(), status, reason, after, exit_code, str(stdout), str(stderr), attempt))
            if status == "completed":
                output = "\n".join(path.read_text(encoding="utf-8", errors="replace")
                                   for path in (stdout, stderr))
                results = (parse_unittest(output, Path(check["cwd"]), repo)
                           if exit_code in (0, 1) and TEST_FOOTER.search(output) else {})
                for criterion in self.criteria(task_id):
                    test = criterion["test"]
                    if test is None:
                        details = {"exit_code": exit_code}
                        passed = exit_code == 0
                    else:
                        matches = [results[test]] if test in results else [
                            value for value in results.values() if value["test"] == test
                        ]
                        # Ambiguous abbreviations and missing tests cannot confirm a criterion.
                        details = matches[0] if len(matches) == 1 else {
                            "test": test, "status": "missing" if not matches else "ambiguous",
                        }
                        passed = details["status"] == "ok"
                    self.db.execute("INSERT INTO evidence VALUES (?,?,?,?,?)", (
                        attempt, criterion["id"], before, int(passed),
                        json.dumps(details, ensure_ascii=False),
                    ))
        return attempt

    def run(self, task_id):
        return self.execute(self.prepare(task_id))

    def resolve_stop(self, attempt, who, basis, kind="check"):
        require_text(who, "who")
        require_text(basis, "basis")
        if kind == "run":
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute("SELECT status,owner_pid FROM runs WHERE id=?", (attempt,)).fetchone()
                interrupted = row and row["status"] == "running" and self.interrupted(row["owner_pid"])
                if not interrupted and (row is None or row["status"] != "stop_unconfirmed"):
                    raise ValueError("Needs an interrupted run or a run with an unconfirmed stop")
                self.db.execute("""
                    UPDATE runs SET status=CASE status WHEN 'running' THEN 'interrupted' ELSE status END,
                    finished=COALESCE(finished, ?), reviewed_by=?, review_basis=? WHERE id=?
                    """, (now(), who, basis, attempt))
            return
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

    def require_working_copy(self, task_id):
        if self.db.execute("SELECT 1 FROM cleanups WHERE task=?", (task_id,)).fetchone():
            raise ValueError("This card has no active worktree. See Cleanup in its history.")

    def cleanup(self, task_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.task(task_id)
            record = self.db.execute("SELECT * FROM cleanups WHERE task=?", (task_id,)).fetchone()
            if record and record["finished"]:
                return record["finished"]
            worktree = self.db.execute("SELECT * FROM worktrees WHERE task=?", (task_id,)).fetchone()
            if worktree is None:
                raise ValueError("Cleanup requires a card worktree")
            path = Path(worktree["path"])
            origin = Path(worktree["origin"])
            branch = worktree["branch"]
            key = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:10]
            expected = self.database.with_name(self.database.name + ".worktrees") / f"card-{key}"
            if path.resolve() != expected or str(path) != task["repo"] or branch != f"adbl/card-{key}":
                raise ValueError("Cleanup refused: the worktree does not match the card")
            blocker = self.tree_blocker(task["repo"])
            if blocker:
                raise ValueError("Cleanup refused: a run or check is active, or a stop needs review")
            if record is None:
                if not self.db.execute("SELECT 1 FROM decisions WHERE task=?", (task_id,)).fetchone():
                    raise ValueError("Close the card before cleanup")
                self.check_cleanup_tree(path, branch)
                report = self.snapshot(task_id)
                if not report["closed"]:
                    raise ValueError("Close the card on its current version before cleanup")
                head = git(path, "rev-parse", "HEAD").strip().decode("ascii")
                archive = f"refs/adbl/accepted/{key}/{head}"
                self.db.execute("INSERT INTO cleanups VALUES (?,?,?,?,NULL)",
                                (task_id, head, archive, json.dumps(report, ensure_ascii=False)))
        # Record the intent first so an interrupted cleanup can finish without the worktree.
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                record = self.db.execute("SELECT * FROM cleanups WHERE task=?", (task_id,)).fetchone()
                if record["finished"]:
                    return record["finished"]
                head, archive = record["head"], record["archive_ref"]
                branch_ref = f"refs/heads/{branch}"
                refs = dict(line.split() for line in git(
                    origin, "for-each-ref", "--format=%(refname) %(objectname)", archive, branch_ref
                ).decode("ascii").splitlines())
                if refs.get(archive, head) != head or refs.get(branch_ref, head) != head:
                    raise ValueError("Cleanup refused: the branch or archive ref changed")
                if path.exists():
                    self.check_cleanup_tree(path, branch)
                    report = json.loads(record["snapshot"])
                    if fingerprint(path, read_check(task)) != report["fingerprint"]:
                        raise ValueError("Cleanup refused: the worktree changed since acceptance")
                if archive not in refs:
                    git(origin, "update-ref", archive, head, "0" * len(head))
                if path.exists():
                    git(origin, "worktree", "remove", "--", str(path))
                if branch_ref in refs:
                    entries = git_paths(git(origin, "worktree", "list", "--porcelain", "-z"))
                    if f"branch {branch_ref}" in entries:
                        raise ValueError("Cleanup refused: the branch is checked out in another worktree")
                    git(origin, "update-ref", "-d", branch_ref, head)
                finished = now()
                self.db.execute("UPDATE cleanups SET finished=? WHERE task=?", (finished, task_id))
                return finished
        except (OSError, ValueError, subprocess.CalledProcessError):
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if path.exists():
                    self.db.execute("DELETE FROM cleanups WHERE task=? AND finished IS NULL",
                                    (task_id,))
            raise

    @staticmethod
    def check_cleanup_tree(path, branch):
        if git(path, "symbolic-ref", "HEAD").strip().decode("ascii") != f"refs/heads/{branch}":
            raise ValueError("Cleanup refused: the worktree is on a different branch")
        index = git_paths(git(path, "ls-files", "-v", "-z"))
        if any(record[0].islower() or record[0] == "S" for record in index):
            raise ValueError("Cleanup refused: Git is configured to skip changes to some files")
        if git(path, "status", "--porcelain", "--untracked-files=all", "--ignored"):
            raise ValueError("Cleanup refused: the worktree contains uncommitted or ignored files")

    def snapshot(self, task_id):
        task = self.task(task_id)
        archived = self.db.execute("SELECT * FROM cleanups WHERE task=?", (task_id,)).fetchone()
        if archived:
            report = json.loads(archived["snapshot"])
            report["cleanup"] = {key: archived[key] for key in ("head", "archive_ref", "finished")}
            report["usage"] = agent_usage.card_usage(self.db, dict(task))
            return report
        check = read_check(task)
        repo = Path(task["repo"])
        current, current_head, current_records = fingerprint_details(repo, check)
        files = changed_paths(repo, task["base"])
        definitions = list(self.criteria(task_id))
        patterns = [row["pattern"] for row in self.db.execute(
            "SELECT pattern FROM protections WHERE task=?", (task_id,)
        )] or ["tests/**"]
        guarded = {name for name in files if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)}
        named = named_test_paths(repo, task["base"], files,
                                 {row["test"] for row in definitions if row["test"]})
        attempts = [dict(row) for row in self.db.execute(
            "SELECT * FROM attempts WHERE task=? ORDER BY id", (task_id,)
        )]
        latest = attempts[-1] if attempts else None
        for attempt in attempts:
            attempt["outcome"] = self.attempt_outcome(attempt)
        evidence = {} if latest is None else {row["criterion"]: dict(row) for row in
            self.db.execute("SELECT * FROM evidence WHERE attempt=?", (latest["id"],))}
        changes_cache = {}
        criteria = []
        for row in definitions:
            protected = sorted(guarded | named.get(row["test"], set()))
            proof = evidence.get(row["id"])
            state = "unchecked"
            reason = (latest["reason"] or latest["status"]) if latest else None
            changed_since = []
            if proof is not None:
                proof["details"] = json.loads(proof["details"])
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
                elif proof["passed"] and protected:
                    state, reason = "protected", "Check files differ from the card base"
                else:
                    state = "confirmed" if proof["passed"] else "failed"
                    reason = None if proof["passed"] else "The check output does not confirm the criterion"
            criteria.append({**dict(row), "state": state, "label_state": STATES[state],
                             "reason": reason, "evidence": proof, "protected_files": protected,
                             "changed_since": changed_since})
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
            decision["manual"] = [row["criterion"] for row in self.db.execute(
                "SELECT criterion FROM manual_reviews WHERE decision=? ORDER BY criterion",
                (decision["id"],),
            )]
        if closed:
            closed = set(decisions[-1]["manual"]) == {
                row["id"] for row in criteria if row["state"] == "protected"
            } and all(row["state"] in ("confirmed", "protected") for row in criteria)
        blocker = self.tree_blocker(task["repo"])
        runs = [dict(row) for row in self.db.execute("""
            SELECT id,executor,started,finished,status,reason,exe,version,thread_id,exit_code,usage,
                   final_message,check_attempt,reviewed_by,review_basis
            FROM runs WHERE task=? ORDER BY id""", (task_id,))]
        for run in runs:
            run["usage"] = json.loads(run["usage"]) if run["usage"] else None
        worktree = self.db.execute("SELECT * FROM worktrees WHERE task=?", (task_id,)).fetchone()
        return {"task": dict(task), "fingerprint": current, "check": check,
                "attempts": attempts, "criteria": criteria, "decisions": decisions, "closed": closed,
                "files": files, "tree_blocker": blocker, "tree_reviews": tree_reviews,
                "runs": runs, "worktree": dict(worktree) if worktree else None, "cleanup": None,
                "usage": agent_usage.card_usage(self.db, dict(task))}

    def attempt_outcome(self, attempt):
        """Plain-language result of one check attempt (not just 'completed')."""
        if attempt["status"] != "completed":
            return None
        rows = self.db.execute("SELECT passed FROM evidence WHERE attempt=?", (attempt["id"],)).fetchall()
        failed = sum(1 for row in rows if not row["passed"])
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
        return "Check: " + verdict + (f" · {tests}" if tests else "")

    def stats(self):
        with self.db:
            self.db.execute("BEGIN")
            accepted = {row["task"] for row in self.db.execute("SELECT DISTINCT task FROM decisions")}
            return agent_usage.stats(self.db, accepted)

    def status(self, task_id):
        with self.db:
            self.db.execute("BEGIN")
            return self.snapshot(task_id)

    def close(self, task_id, who, basis, manual=(), expected=None):
        require_text(who, "who")
        require_text(basis, "basis")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            report = self.snapshot(task_id)
            if report["tree_blocker"]:
                raise ValueError("Close rejected. A check is still running or a stop is not confirmed")
            if expected is not None and expected != report["fingerprint"]:
                raise ValueError("The card has changed. Open the current results")
            pending = {row["id"] for row in report["criteria"] if row["state"] == "protected"}
            reasons = [f"{row['id']}: {row['label_state']}"
                       + (f" ({row['reason']})" if row["reason"] else "")
                       for row in report["criteria"] if row["state"] != "confirmed"
                       and not (row["id"] in pending and row["id"] in manual)]
            if reasons:
                raise ValueError("Close rejected. " + "; ".join(reasons))
            if report["cleanup"] and report["closed"]:
                return report["decisions"][-1]["id"]
            task = report["task"]
            if fingerprint(Path(task["repo"]), read_check(task)) != report["fingerprint"]:
                raise ValueError("Close rejected. Files changed while closing")
            if report["closed"]:
                return report["decisions"][-1]["id"]
            decision = self.db.execute("""
                INSERT INTO decisions(task,who,basis,at,fingerprint,attempt) VALUES (?,?,?,?,?,?)
                """, (task_id, who, basis, now(), report["fingerprint"],
                      report["attempts"][-1]["id"])).lastrowid
            self.db.executemany("INSERT INTO manual_reviews VALUES (?,?)",
                                ((decision, criterion) for criterion in sorted(pending)))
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
            attempts = {row["id"]: row for row in report["attempts"]}
            for row in report["criteria"]:
                lines.append(f"- {row['id']} · {row['label']}: {row['label_state']}")
                if row["reason"]:
                    lines.append(f"  - {row['reason']}")
                if row["protected_files"]:
                    lines.append("  - Check files: " + ", ".join(row["protected_files"]))
                proof = row["evidence"]
                if proof:
                    attempt = attempts[proof["attempt"]]
                    lines.append(f"  - Attempt {attempt['id']} · {attempt['finished']} · "
                                 f"{proof['fingerprint']} · {json.dumps(proof['details'], ensure_ascii=False)}")
                    for channel in ("stdout", "stderr"):
                        uri = Path(attempt[channel]).as_uri()
                        lines.append(f"  - [{channel}]({uri})")
            if report["cleanup"]:
                cleanup = report["cleanup"]
                lines.append(f"- Accepted commit: {cleanup['head']} ({cleanup['archive_ref']})")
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
            if not report["cleanup"] and fingerprint(repo, read_check(task)) != report["fingerprint"]:
                raise ValueError("Files changed while building the summary. Build it again")
            if save:
                self.db.execute("INSERT INTO summaries(task,at,fingerprint,body) VALUES (?,?,?,?)",
                                (task_id, now(), report["fingerprint"], body))
                return body
            return {"body": body, "fingerprint": report["fingerprint"]}


def main(argv=None, prog=None):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog=prog, description="AD Build Log acceptance core")
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create").add_argument("brief", type=Path)
    commands.add_parser("stats")
    for name in ("check", "status", "close", "summary", "cleanup"):
        command = commands.add_parser(name)
        command.add_argument("task")
        if name == "close":
            command.add_argument("--who", required=True)
            command.add_argument("--basis", required=True)
            command.add_argument("--manual", action="append", default=[])
    release = commands.add_parser("resolve-stop")
    release.add_argument("attempt", type=int)
    release.add_argument("--who", required=True)
    release.add_argument("--basis", required=True)
    args = parser.parse_args(argv)
    app = None
    try:
        if args.command == "create":
            brief = read_json(args.brief)
            directory = args.brief.resolve().parent
            outside_repo(args.db, directory / require_text(brief["repo"], "repo"))
        app = Acceptance(args.db)
        if args.command == "create":
            print(app.create(brief, directory))
        elif args.command == "check":
            attempt = app.run(args.task)
            row = app.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
            print(json.dumps(dict(row), ensure_ascii=False, indent=2))
            if row["status"] != "completed":
                return 2
            if row["exit_code"] or app.db.execute(
                "SELECT 1 FROM evidence WHERE attempt=? AND passed=0", (attempt,)
            ).fetchone():
                return 1
        elif args.command == "status":
            print(json.dumps(app.status(args.task), ensure_ascii=False, indent=2))
        elif args.command == "close":
            print(app.close(args.task, args.who, args.basis, args.manual))
        elif args.command == "stats":
            print(json.dumps(app.stats(), ensure_ascii=False, indent=2))
        elif args.command == "cleanup":
            print(f"Worktree removed at {app.cleanup(args.task)}")
        elif args.command == "resolve-stop":
            app.resolve_stop(args.attempt, args.who, args.basis)
        else:
            print(app.summary(args.task), end="")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        return 2
    finally:
        if app is not None:
            app.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
